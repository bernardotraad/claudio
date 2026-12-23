"""claudio.media.people — cross-job face & voice clustering with persistent named identities.

- Faces: YuNet detector + SFace recogniser (OpenCV ONNX, CPU)
- Voices: WeSpeaker ResNet34 via sherpa-onnx (CPU)
- Spoken slate heuristic ("Atenção, vídeo Robson, take 1" -> suggests "Robson")
- Named centroids persist inside JobStore's `people` table so names survive new clips and re-runs.
"""
from __future__ import annotations

import os
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from claudio import config
from claudio.media import clip_search, visual
from claudio.media.indexer import SR
from claudio.media.store import JobStore

VERSION = 1
SAMPLES = 6
FACE_MIN = 48
FACE_T, VOICE_T = 0.42, 0.55
MODELS = {
    "yunet.onnx": "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    "sface.onnx": "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
    "wespeaker_en_voxceleb_resnet34_LM.onnx": (
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
        "wespeaker_en_voxceleb_resnet34_LM.onnx"
    ),
}
_lock = threading.Lock()
_models: dict[str, Any] = {}

_NAME = r"([A-ZÁÉÍÓÚÂÊÔÃÕÇ][a-záéíóúâêôãõçü]+(?:\s+[A-ZÁÉÍÓÚÂÊÔÃÕÇ][a-záéíóúâêôãõçü]+)?)"
_TAKE = r"(?i:take)\s+(?i:\d+|um|one|dois|two|tr[eê]s)"
_SEP = r"[,.!]?\s+"
SLATE_PATTERNS = [
    re.compile(r"(?i:aten[cç][aã]o|v[ií]deo)" + _SEP + r"(?:(?i:v[ií]deo)\s+)?" + _NAME + _SEP + _TAKE),
    re.compile(_NAME + _SEP + _TAKE),
    re.compile(_TAKE + _SEP + _NAME),
    re.compile(r"(?i:s[oó] um (?:momento|minutinho|instante))" + _SEP + _NAME),
]
NOT_NAMES = {
    "Atenção", "Vídeo", "Video", "Take", "Então", "Câmera", "Camera", "Só", "Beleza", "Valendo",
    "Agora", "Gente", "Olhando", "Calma", "Pessoal", "Rapidinho", "Ok", "Ação", "Vai", "Pode",
    "Isso", "Tá", "Aqui", "Som", "Áudio", "Vamos", "Bora", "Deixa", "Espera", "Peraí",
    "Primeiro", "Segundo", "Último", "Outro", "Mais",
}


def _model_path(name: str) -> str:
    d = config.cache_dir() / "models"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    if not p.is_file():
        config.download_file(MODELS[name], p)
    return str(p)


def _rec():
    import cv2
    with _lock:
        if "rec" not in _models:
            _models["rec"] = cv2.FaceRecognizerSF.create(_model_path("sface.onnx"), "")
        return _models["rec"]


def _det(w: int, h: int, score: float = 0.75):
    import cv2
    return cv2.FaceDetectorYN.create(_model_path("yunet.onnx"), "", (w, h), score, 0.3, 50)


def _voice():
    import sherpa_onnx
    with _lock:
        if "voice" not in _models:
            _models["voice"] = sherpa_onnx.SpeakerEmbeddingExtractor(
                sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=_model_path("wespeaker_en_voxceleb_resnet34_LM.onnx"),
                    num_threads=max(1, (os.cpu_count() or 4) - 1),
                )
            )
        return _models["voice"]


def _unit(e: Any) -> np.ndarray:
    arr = np.asarray(e, np.float32).ravel()
    return arr / max(float(np.linalg.norm(arr)), 1e-9)


def slate_names_from_words(words: list[dict[str, Any]]) -> list[str]:
    """Extract person names announced in a spoken slate ("Atenção, vídeo Robson, take 1")."""
    txt = " ".join(w["w"] for w in words)
    out: list[str] = []
    for pat in SLATE_PATTERNS:
        for m in pat.finditer(txt):
            nm = " ".join(x for x in m.group(1).split() if x not in NOT_NAMES)
            if nm and nm.split()[0] not in NOT_NAMES and nm not in out:
                out.append(nm)
    return out


def _speech_segments(words: list[dict[str, Any]], gap: float = 0.5, max_len: float = 10.0, min_len: float = 1.2) -> list[tuple[float, float, str]]:
    segs, cur = [], []
    for w in words:
        if cur and (w["s"] - cur[-1]["e"] > gap or w["e"] - cur[0]["s"] > max_len):
            segs.append(cur)
            cur = []
        cur.append(w)
    if cur:
        segs.append(cur)
    return [(c[0]["s"], c[-1]["e"], " ".join(x["w"] for x in c)) for c in segs if c[-1]["e"] - c[0]["s"] >= min_len]


def faces_clip(store: JobStore, clip: dict[str, Any], force: bool = False) -> dict[str, Any]:
    import cv2

    info = clip["info"]
    bdir = store.blob_dir(clip["clip_id"])
    rot = int(info.user_rotation) % 360
    tag = f"faces_v{VERSION}{f'_r{rot}' if rot else ''}"
    cache_p = bdir / f"{tag}.npz"
    if cache_p.is_file() and not force:
        z = np.load(cache_p, allow_pickle=True)
        return {"faces": list(z["faces"]), "with_faces": z["with_faces"].tolist()}
    if not info.has_video or info.is_still:
        np.savez(cache_p, faces=np.array([], object), with_faces=np.array([]))
        return {"faces": [], "with_faces": []}

    ts, ims = clip_search.load_thumbs(store, clip)
    cand, with_faces = [], []
    if ims:
        det = _det(*ims[0].size, score=0.7)
        for t, im in zip(ts, ims):
            _, fs = det.detect(cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR))
            if fs is not None and len(fs):
                with_faces.append(t)
                cand.append((float(fs[:, 2].max()), t))

    best = sorted(cand, reverse=True)[: SAMPLES * 3]
    pick: list[float] = []
    for _, t in sorted(best, key=lambda x: x[1]):
        if not pick or t - pick[-1] >= max(2.0, (ts[-1] if ts else 0.0) / (SAMPLES * 2)):
            pick.append(t)
    cand_map = {tt: s for s, tt in cand}
    pick = sorted(sorted(pick, key=lambda t: -cand_map[t])[:SAMPLES])

    with ThreadPoolExecutor(3) as ex:
        big = list(ex.map(lambda t: visual.grab(info.path, t, 960, rot), pick))

    rec, faces = _rec(), []
    crops_dir = bdir / tag
    crops_dir.mkdir(parents=True, exist_ok=True)
    for t, im in zip(pick, big):
        a = cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2BGR)
        h, w = a.shape[:2]
        _, fs = _det(w, h, 0.8).detect(a)
        for k, f in enumerate(fs if fs is not None else []):
            if f[2] < FACE_MIN:
                continue
            al = rec.alignCrop(a, f)
            crop_p = crops_dir / f"{t:.1f}_{k}.jpg"
            cv2.imwrite(str(crop_p), al)
            faces.append({
                "t": round(float(t), 2),
                "box": [int(v) for v in f[:4]],
                "emb": _unit(rec.feature(al)),
                "crop": str(crop_p),
            })
    np.savez(cache_p, faces=np.array(faces, object), with_faces=np.array(with_faces))
    return {"faces": faces, "with_faces": with_faces}


def voices_clip(store: JobStore, clip: dict[str, Any], force: bool = False) -> list[dict[str, Any]]:
    bdir = store.blob_dir(clip["clip_id"])
    cache_p = bdir / f"voices_v{VERSION}.npz"
    pcm = bdir / "a16.pcm"
    words = store.get_words(clip["clip_id"])
    if cache_p.is_file() and not force:
        cached = list(np.load(cache_p, allow_pickle=True)["segs"])
        if cached or not _speech_segments(words):
            return cached
    if not words or not pcm.is_file():
        return []  # not transcribed yet: caching this would silence the clip forever
    segs: list[dict[str, Any]] = []
    if _speech_segments(words):
        x = np.fromfile(pcm, np.int16).astype(np.float32) / 32768.0
        ext = _voice()
        for s, e, txt in _speech_segments(words):
            a = x[int(s * SR) : int(e * SR)]
            if len(a) < SR:
                continue
            st = ext.create_stream()
            st.accept_waveform(SR, a)
            st.input_finished()
            if not ext.is_ready(st):
                continue
            segs.append({"s": round(s, 2), "e": round(e, 2), "text": txt, "emb": _unit(ext.compute(st))})
    np.savez(cache_p, segs=np.array(segs, object))
    return segs


def cluster_embeddings(E: np.ndarray, thr: float) -> list[int]:
    """Average-linkage agglomerative clustering on cosine similarity."""
    n = len(E)
    if not n:
        return []
    # One matrix updated in place: rebuilding a dict of pairs froze on jobs with hundreds of faces
    S = (E @ E.T).astype(np.float64)
    np.fill_diagonal(S, -np.inf)
    groups = {i: [i] for i in range(n)}
    while len(groups) > 1:
        a, b = sorted(divmod(int(S.argmax()), n))
        if S[a, b] < thr:
            break
        na, nb = len(groups[a]), len(groups[b])
        row = (S[a] * na + S[b] * nb) / (na + nb)
        S[a], S[:, a] = row, row
        S[a, a] = -np.inf
        S[b], S[:, b] = -np.inf, -np.inf
        groups[a] += groups.pop(b)
    lab = [0] * n
    for g, (_, members) in enumerate(sorted(groups.items(), key=lambda kv: -len(kv[1]))):
        for i in members:
            lab[i] = g
    return lab


def analyze_people(store: JobStore, clip_ids: list[str] | None = None) -> dict[str, Any]:
    """Cluster faces (P1…) and voices (V1…) across all indexed clips in JobStore."""
    clips = store.list_clips(indexed_only=True)
    if clip_ids:
        want = set(clip_ids)
        clips = [c for c in clips if c["clip_id"] in want]
    F: list[tuple[dict[str, Any], dict[str, Any]]] = []
    V: list[tuple[dict[str, Any], dict[str, Any]]] = []
    errors: Counter[str] = Counter()
    for c in clips:
        try:
            for x in faces_clip(store, c)["faces"]:
                F.append((c, x))
        except Exception as e:
            errors[f"rostos: {str(e)[:160]}"] += 1
        try:
            for x in voices_clip(store, c):
                V.append((c, x))
        except Exception as e:
            errors[f"vozes: {str(e)[:160]}"] += 1

    named_faces = store.list_people(kind="face")
    named_voices = store.list_people(kind="voice")
    out: dict[str, Any] = {}
    for kind, items, thr, tag, key, saved in (
        ("faces", F, FACE_T, "P", "t", named_faces),
        ("voices", V, VOICE_T, "V", "s", named_voices),
    ):
        E = np.array([x["emb"] for _, x in items], np.float32) if items else np.zeros((0, 1), np.float32)
        lab = cluster_embeddings(E, thr)
        groups: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for (c, x), g in zip(items, lab):
            groups.setdefault(g, []).append((c, x))
        rows = []
        for mem in groups.values():
            cen = _unit(np.mean([x["emb"] for _, x in mem], axis=0))
            name, best = None, thr
            for nm in saved:
                s = float(cen @ _unit(nm["centroid"]))
                if s > best:
                    name, best = nm["name"], s
            by_clip: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
            for c, x in mem:
                by_clip.setdefault(c["clip_id"], (c, []))[1].append(x)
            row: dict[str, Any] = {
                "centroid": cen,
                "name": name,
                "count": len(mem),
                "clips": [
                    {
                        "clip_id": cid,
                        "clip": c["name"],
                        "path": c["path"],
                        "nle_path": c["nle_path"],
                        "times": sorted({round(float(x[key]), 1) for x in xs}),
                    }
                    for cid, (c, xs) in by_clip.items()
                ],
                "members": mem,
            }
            if kind == "faces" and not name:
                votes = Counter(n for cid in by_clip for n in slate_names_from_words(store.get_words(cid)))
                if votes:
                    top_n, k = votes.most_common(1)[0]
                    full = [n for n in votes if n.startswith(top_n) and len(n) > len(top_n)]
                    row["suggested_name"] = (
                        max(full, key=lambda n: votes[n])
                        if full and votes[max(full, key=lambda n: votes[n])] >= k / 2
                        else top_n
                    )
                    row["slate_votes"] = dict(votes.most_common(3))
            if kind == "voices":
                row["seconds"] = round(sum(x["e"] - x["s"] for _, x in mem), 1)
                row["quotes"] = [
                    f"{c['name']} {x['s']:.1f}s: “{x['text'][:90]}”"
                    for c, x in sorted(mem, key=lambda m: -(m[1]["e"] - m[1]["s"]))[:3]
                ]
            rows.append(row)
        rows.sort(key=lambda r: -(r.get("seconds") or r["count"]))
        for i, r in enumerate(rows):
            r["id"] = f"{tag}{i + 1}"
        out[kind] = rows
    if errors:
        out["errors"] = [f"{msg} ({k} clipe(s))" for msg, k in errors.most_common(5)]
    return out


def summarize_people(res: dict[str, Any]) -> dict[str, Any]:
    def _strip(r: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in r.items() if k not in ("centroid", "members")}
    return {
        "faces": [_strip(r) for r in res["faces"]],
        "voices": [_strip(r) for r in res["voices"]],
        **({"errors": res["errors"]} if res.get("errors") else {}),
    }


def name_people(store: JobStore, mapping: dict[str, str], res: dict[str, Any] | None = None) -> dict[str, str]:
    """Persist names (`{"P1": "Caio", "V2": "Caio"}`) into JobStore.people by centroid."""
    res = res or analyze_people(store)
    done: dict[str, str] = {}
    for kind_key, db_kind, thr in (("faces", "face", FACE_T), ("voices", "voice", VOICE_T)):
        # A correction must replace the old name: with both saved, the first one kept winning
        for old in store.list_people(kind=db_kind) if res[kind_key] else []:
            cen = _unit(old["centroid"])
            row = max(res[kind_key], key=lambda r: float(r["centroid"] @ cen))
            new = mapping.get(row["id"])
            if new and new != old["name"] and float(row["centroid"] @ cen) >= thr:
                store.delete_person(old["person_id"])
        for r in res[kind_key]:
            nm = mapping.get(r["id"])
            if not nm:
                continue
            pid = f"{db_kind}:{nm.lower().replace(' ', '_')}:{r['id']}"
            store.save_person(pid, db_kind, nm, r["centroid"].tolist())
            done[r["id"]] = nm
    return done


def people_board(res: dict[str, Any], per: int = 8) -> Image.Image | None:
    rows = [r for r in res["faces"] if r["count"] >= 1][:12]
    if not rows:
        return None
    S = 96
    img = Image.new("RGB", (150 + S * per, S * len(rows)), (22, 21, 20))
    dr = ImageDraw.Draw(img)
    for y, r in enumerate(rows):
        dr.text((8, y * S + 30), f"{r['id']}  {r['name'] or (r.get('suggested_name', '?') + ' ?')}", fill=(240, 230, 210))
        dr.text((8, y * S + 50), f"{r['count']} rostos · {len(r['clips'])} clipes", fill=(160, 150, 140))
        mem = r["members"]
        step = max(1, len(mem) // per)
        for k, (_, x) in enumerate(mem[::step][:per]):
            try:
                im = Image.open(x["crop"]).convert("RGB").resize((S - 4, S - 4))
                img.paste(im, (150 + k * S, y * S + 2))
            except Exception:
                pass
    return img
