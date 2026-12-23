"""claudio.media.job_tools — v1 job helpers on top of JobStore: digest, overview, slates, picture quality,
log relabel, "where is this person", soundtrack brief and soundtrack download."""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from claudio import config
from claudio.dsp.takes import _classify_motion
from claudio.media.probe import probe_media
from claudio.media.store import JobStore

STOP = set(
    "para como mais isso esse essa esta este está estava estou você vocês gente então porque quando onde muito muita também "
    "aqui assim tudo todo toda todos todas tinha fazer pode vamos agora depois ainda sobre pela pelo pelos pelas mesmo cada "
    "coisa coisas foram sido seja minha meus dele dela deles delas nosso nossa quem qual tipo acho sabe entre until that this "
    "with have from they what your were been there their".split()
)
AUTO_BEGIN, AUTO_END = "<!-- claudio:auto:start -->", "<!-- claudio:auto:end -->"


def _norm(w: str) -> str:
    return re.sub(r"[^a-z0-9%]", "", unicodedata.normalize("NFKD", w.lower()).encode("ascii", "ignore").decode())


# ───────────────────────────── visão geral do trabalho ─────────────────────────────

def project_digest(store: JobStore, max_chars: int = 18000) -> dict[str, Any]:
    """Everything the index knows about the job, condensed to be read at once."""
    words: Counter[str] = Counter()
    cams: Counter[str] = Counter()
    colors: Counter[str] = Counter()
    total = speech_s = 0.0
    rows = []
    for rec in store.list_clips():
        info = rec["info"]
        total += info.duration
        if info.has_video and not info.is_still:
            cams[(info.color.camera if info.color else None) or "?"] += 1
            colors[(info.color.profile if info.color else None) or "não medido"] += 1
        ws = store.get_words(rec["clip_id"])
        speech_s += sum(w["e"] - w["s"] for w in ws)
        text = " ".join(w["w"] for w in ws)
        words.update(w for w in re.findall(r"\w+", text.lower()) if len(w) > 3 and w not in STOP)
        rows.append({
            "clip": rec["name"], "dur": round(info.duration, 1), "tc": info.start_tc, "fps": info.fps_float,
            "speech": len(ws) >= 8, "said": text[:220], "seen": [lg["text"] for lg in store.get_logs(rec["clip_id"])][:3],
        })
    head = {
        "job": config.nle_path(store.job_root), "clips": len(rows), "total_min": round(total / 60, 1),
        "speech_min": round(speech_s / 60, 1), "cameras": dict(cams), "color": dict(colors),
        "frequent_words": [w for w, _ in words.most_common(40)],
    }
    body: list[dict[str, Any]] = []
    used = len(json.dumps(head, ensure_ascii=False))
    for r in rows:
        used += len(json.dumps(r, ensure_ascii=False))
        if used > max_chars:
            body.append({"more_clips": len(rows) - len(body)})
            break
        body.append(r)
    return {**head, "per_clip": body}


def write_overview(store: JobStore, markdown: str) -> Path:
    """`<job>/_VISAO_GERAL.md`; anything the editor wrote outside the markers is kept."""
    p = store.job_root / "_VISAO_GERAL.md"
    old = p.read_text(encoding="utf-8") if p.is_file() else ""
    block = f"{AUTO_BEGIN}\n{markdown.strip()}\n{AUTO_END}"
    if AUTO_BEGIN in old and AUTO_END in old:
        new = old[: old.index(AUTO_BEGIN)] + block + old[old.index(AUTO_END) + len(AUTO_END):]
    else:
        new = block + ("\n\n" + old if old.strip() else "\n\n## Notas\n_(livre: o Cláudio não apaga o que estiver fora dos marcadores)_\n")
    tmp = p.with_suffix(".md.tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, p)
    return p


# ───────────────────────────── imagem ─────────────────────────────

def range_quality(store: JobStore, clip_id: str, s: float, e: float) -> dict[str, Any]:
    """Measured picture quality of a stretch: sharpness relative to the clip's best, exposure and camera motion."""
    p = store.blob_dir(clip_id) / "q.npy"
    m = np.load(p) if p.is_file() else np.zeros((0, 9), np.float32)
    if not len(m):
        return {}
    sel = m[(m[:, 0] >= s) & (m[:, 0] <= e)]
    if not len(sel):
        sel = m[int(np.argmin(np.abs(m[:, 0] - s)))][None]
    dx, dy = sel[:, 5], sel[:, 6]
    jerk = np.hypot(np.diff(dx, prepend=dx[:1]), np.diff(dy, prepend=dy[:1]))
    return {
        "sharpness": round(float(np.median(sel[:, 1]) / max(float(np.percentile(m[:, 1], 90)), 1e-6)), 2),
        "luma": round(float(sel[:, 2].mean()), 1),
        "clipped_highlights_pct": round(float(sel[:, 3].mean() * 100), 1),
        "crushed_blacks_pct": round(float(sel[:, 4].mean() * 100), 1),
        "motion": _classify_motion(dx, dy, jerk),
        "jerk_p85": round(float(np.percentile(jerk, 85)), 2),
    }


# ───────────────────────────── claquete falada ─────────────────────────────

_NUM = {w: n for n, ws in enumerate(
    ("", "um uma one", "dois duas two", "tres three", "quatro four", "cinco five", "seis six", "sete seven", "oito eight",
     "nove nine", "dez ten", "onze", "doze", "treze", "quatorze catorze", "quinze")) for w in ws.split()}
_SCENE, _TAKE, _PART = {"cena", "sena", "scene", "seena"}, {"take", "tomada", "teik", "teic", "tek"}, {"parte", "part"}
_ACTION, _CUT = {"acao", "action", "gravando", "rolando"}, {"corta", "corte", "cut", "cortou"}
_ABORT = ("perai", "peraai", "espera", "denovo", "maisuma", "errei", "desculpa", "calma", "volta", "naonao",
          "wait", "holdon", "again", "sorry", "onemore", "mybad")
_SHOTS = ("contraplano", "primeiro plano", "plano geral", "plano medio", "plano detalhe", "close", "detalhe", "geral", "aberto", "fechado")


def _num(tok: str) -> int | None:
    t = _norm(tok)
    return int(t) if t.isdigit() else _NUM.get(t)


def slate(words: list[dict[str, Any]], duration: float) -> dict[str, Any]:
    """Clapper call-out in the transcript. The action runs from the last "ação" to the first "corta" after it."""
    toks = [_norm(w["w"]) for w in words]
    out: dict[str, Any] = {"scene": None, "take": None, "part": None, "shot": None}
    at, slate_end = 0.0, None
    for i, t in enumerate(toks):
        if t not in _SCENE or i + 1 >= len(toks) or _num(words[i + 1]["w"]) is None:
            continue
        out["scene"], at, last = _num(words[i + 1]["w"]), words[i]["s"], i + 1
        for j in range(i + 2, min(i + 12, len(toks) - 1)):
            for key, vocab in (("take", _TAKE), ("part", _PART)):
                if toks[j] in vocab and out[key] is None and _num(words[j + 1]["w"]) is not None:
                    out[key], last = _num(words[j + 1]["w"]), j + 1
        tail = "".join(toks[i: i + 14])
        out["shot"] = next((s for s in _SHOTS if s.replace(" ", "") in tail), None)
        slate_end = words[last]["e"]
        break
    acts = [w for w, t in zip(words, toks) if t in _ACTION and w["s"] >= at]
    start = acts[-1]["e"] if acts else slate_end
    cut = next((w for w, t in zip(words, toks) if t in _CUT and start is not None and w["s"] > start), None)
    out["action"] = [round(start or 0.0, 2), round(cut["s"] if cut else duration, 2)]
    out["called_action"], out["called_cut"] = bool(acts), cut is not None
    return out


def scenes_report(store: JobStore, paths: list[str] | None = None, prefer: str = "last") -> dict[str, Any]:
    """Group clips by spoken slate and rank the takes of each scene by lines, picture and position."""
    want = {config.local_path(p) for p in paths} if paths else None
    groups: dict[str, list[dict[str, Any]]] = {}
    loose = []
    for rec in store.list_clips(indexed_only=True):
        if not rec["info"].has_video or rec["info"].is_still or (want is not None and rec["path"] not in want):
            continue
        ws = store.get_words(rec["clip_id"])
        sl = slate(ws, rec["info"].duration)
        a, b = sl["action"]
        pw = [w for w in ws if w["s"] >= a and w["e"] <= b and _norm(w["w"]) not in _ACTION | _CUT]
        flat = "".join(_norm(w["w"]) for w in pw)
        item = {
            "clip": rec["name"], "path": rec["nle_path"], "take": sl["take"], "action": sl["action"],
            "aborted": len(pw) < 25 and any(p in flat for p in _ABORT), "cut_called": sl["called_cut"],
            "lines": " ".join(w["w"] for w in pw), "words": len(pw),
            "asr_conf": round(float(np.mean([w.get("p", 1.0) for w in pw])), 3) if pw else None,
            "picture": range_quality(store, rec["clip_id"], a, b),
        }
        if sl["scene"] is None:
            loose.append({**item, "kind": "fala_sem_claquete" if len(pw) > 8 else "sem_fala"})
            continue
        key = f"cena {sl['scene']}" + (f" parte {sl['part']}" if sl["part"] else "") + (f" ({sl['shot']})" if sl["shot"] else "")
        groups.setdefault(key, []).append(item)

    def sim(x: list[str], y: list[str]) -> float:
        return difflib.SequenceMatcher(None, x, y, autojunk=False).ratio()

    out = []
    for key, items in groups.items():
        items.sort(key=lambda x: (x["take"] or 0, x["clip"]))
        toks = [[_norm(w) for w in it["lines"].split() if _norm(w)] for it in items]
        ok = [t for t, it in zip(toks, items) if t and not it["aborted"]]
        ref = max(ok, key=lambda x: sum(sim(x, y) for y in ok)) if ok else []
        spoken = len(ref) >= 6
        for k, (it, t) in enumerate(zip(items, toks)):
            cov = sim(ref, t) if spoken else None
            it["coverage_vs_consensus"] = round(cov, 2) if cov is not None else None
            it["score"] = round(
                (2 * cov + (it["asr_conf"] or 0) if cov is not None else 0) - 2.0 * it["aborted"]
                + 0.6 * min(it["picture"].get("sharpness", 1.0), 1.0) + 0.3 * it["cut_called"]
                + (0.5 * k / max(len(items) - 1, 1) if prefer == "last" else 0), 2)
        pairs = [sim(x, y) for i, x in enumerate(ok) for y in ok[i + 1:]]
        mode = "sem fala (julgue a imagem)" if not spoken else "improviso (julgue a atuação)" if pairs and np.mean(pairs) < 0.3 else "diálogo"
        out.append({"scene": key, "takes": len(items), "mode": mode, "best": max(items, key=lambda x: x["score"])["clip"], "candidates": items})
    return {"scenes": sorted(out, key=lambda g: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", g["scene"])]), "no_slate": loose}


# ───────────────────────────── log e pessoas ─────────────────────────────

def relabel_logs(store: JobStore, mapping: dict[str, str]) -> dict[str, Any]:
    """Swap phrases in every log of the job ({"violonista de jaqueta vermelha": "Rayo"}), longest first."""
    pats = [(re.compile(re.escape(a), re.I), b) for a, b in sorted(mapping.items(), key=lambda kv: -len(kv[0])) if a]
    by_clip: Counter[str] = Counter()

    def swap(t: str) -> str:
        for pat, b in pats:
            t = pat.sub(lambda _m, b=b: b, t)
        return t

    for rec in store.list_clips():
        for lg in store.get_logs(rec["clip_id"]):
            text, tags = swap(lg["text"]), [swap(t) for t in lg.get("tags") or []]
            if text != lg["text"] or tags != list(lg.get("tags") or []):
                store.update_log(lg["id"], text, tags)
                by_clip[rec["name"]] += 1
    return {"clips_changed": len(by_clip), "lines_changed": sum(by_clip.values()), "by_clip": dict(by_clip)}


def find_person(store: JobStore, who: str) -> dict[str, Any]:
    """Where a person appears (face) and what they say (voice), by saved name or by id (P2 / V1)."""
    from claudio.media import people

    res = people.analyze_people(store)
    w = who.strip().lower()
    out: dict[str, Any] = {"who": who, "faces": [], "voices": []}
    for kind in ("faces", "voices"):
        for r in res[kind]:
            if w not in (r["id"].lower(), (r["name"] or "").lower()):
                continue
            row = {"id": r["id"], "name": r["name"], "clips": r["clips"]}
            if kind == "voices":
                row["lines"] = [{"clip": c["name"], "path": c["nle_path"], "s": x["s"], "e": x["e"], "text": x["text"]}
                                for c, x in sorted(r["members"], key=lambda m: (m[0]["name"], m[1]["s"]))]
            out[kind].append(row)
    if not out["faces"] and not out["voices"]:
        out["hint"] = "não achei: rode media_search(kind='people') e name_people, ou passe um id como P1 / V2"
    return out


# ───────────────────────────── trilha ─────────────────────────────

def soundtrack_brief(ir: Any, store: JobStore | None = None) -> dict[str, Any]:
    """What a soundtrack for this cut must be: exact length, share of speech, cut pace and search terms."""
    from claudio.dsp.cleanup import _is_bed, speech_pieces

    dur = ir.duration_s
    talk = sum(w["e"] - w["s"] for *_x, ws in speech_pieces(ir, store) for w in ws) if store else 0.0
    cov = talk / dur if dur else 0.0
    cuts = len({c.tl_in_f for c in ir.video_clips() if c.enabled})
    cpm = cuts / dur * 60 if dur else 0.0
    kind = "fala" if cov > 0.35 else "misto" if cov > 0.1 else "sem fala"
    if kind == "fala":
        bpm, energy = [80, 110], "baixa a média: uma cama atrás da fala, sem melodia que dispute com a voz"
    elif cpm > 30:
        bpm, energy = [115, 140], "alta: o corte é rápido, a música puxa"
    else:
        bpm, energy = [95, 125], "média"
    return {
        "sequence": ir.name, "duration": round(dur, 2), "size": f"{ir.width}x{ir.height}", "kind": kind,
        "speech_ratio": round(cov, 2) if store else None, "cuts_per_min": round(cpm, 1),
        "music_already": [c.name for c in ir.audio_clips() if _is_bed(c)],
        "search": {"instrumental": kind != "sem fala", "bpm": bpm, "energy": energy, "min_duration": round(dur, 1)},
    }


def fetch_music(source: str, job_root: str | Path, title: str | None = None) -> dict[str, Any]:
    """Put the chosen track (download link or local file) in the job's music folder. Never overwrites another file."""
    d = config.profile_folder("trilhas", job_root)
    d.mkdir(parents=True, exist_ok=True)

    def safe(n: str) -> str:
        return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", n).strip(" ._")[:120] or "trilha"

    part = d / ".claudio_download.part"
    if re.match(r"^https?://", source, re.I):
        url = urllib.parse.urlparse(source)
        req = urllib.request.Request(source, headers={"User-Agent": "claudio/2"})
        with urllib.request.urlopen(req, timeout=60) as r:
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype.startswith("text/") or ctype == "application/json":
                raise ValueError(f"o link não devolveu áudio ({ctype}); gere um link de download novo")
            ext = os.path.splitext(urllib.parse.urlparse(r.geturl()).path)[1].lower()
            if ext not in config.AUDIO_EXT:
                ext = {"audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/flac": ".flac"}.get(ctype, ".mp3")
            with open(part, "wb") as fh:
                shutil.copyfileobj(r, fh, 1 << 20)
        stem = title or os.path.splitext(os.path.basename(urllib.parse.unquote(url.path)))[0]
    else:
        src = Path(config.local_path(source))
        if not src.is_file():
            raise FileNotFoundError(src)
        if src.parent.resolve() == d.resolve() and not title:
            return {"path": config.nle_path(src), "duration": round(probe_media(src).duration, 2)}
        ext, stem = src.suffix.lower(), title or src.stem
        shutil.copyfile(src, part)
    # Validate as audio before it takes a real name in the job
    chk = part.with_suffix(ext)
    os.replace(part, chk)
    try:
        info = probe_media(chk)
        if not info.audio_streams:
            raise ValueError("o arquivo não tem áudio")
    except Exception as exc:
        chk.unlink(missing_ok=True)
        raise ValueError(f"não é um áudio legível: {exc}") from exc
    from claudio.media.fingerprint import full_xxhash64
    dst, n = d / f"{safe(stem)}{ext}", 2
    while dst.exists() and full_xxhash64(dst) != full_xxhash64(chk):
        dst, n = d / f"{safe(stem)} {n}{ext}", n + 1
    os.replace(chk, dst)
    return {"path": config.nle_path(dst), "duration": round(info.duration, 2)}
