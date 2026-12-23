"""claudio.knowledge.learn — learn a client's real editing patterns from delivered videos (zero AI).

Measures finished videos using local Whisper (never paid STT), ffprobe, EBU R128 loudness,
scene cut intervals, burned-in caption band swap estimation, and big-face screen share.
Aggregates p10 / median / p90, selects the closest built-in recipe, writes a draft client
recipe into `~/.config/claudio/receitas/<client>.md`, and updates `client_profile`.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

import numpy as np

from claudio import config
from claudio.config import PROXY_DIRS
from claudio.knowledge import clients, recipes
from claudio.media import clip_search, indexer
from claudio.media.store import JobStore

VIDEO_EXT = (".mp4", ".mov", ".mxf", ".m4v")
CAPTION_SAMPLE_S = 600  # enough to read the caption pattern; a whole podcast would fill the RAM


def _loudness(path: str) -> tuple[float | None, float | None]:
    r = subprocess.run(
        ["ffmpeg", "-nostats", "-i", path, "-vn", "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, check=False,
    )
    i = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    p = re.findall(r"Peak:\s+(-?[\d.]+) dBFS", r.stderr)
    return (float(i[-1]) if i else None), (float(p[-1]) if p else None)


def _gray_frames(path: str, fps: int = 10, w: int = 90, h: int = 160) -> np.ndarray:
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-t", str(CAPTION_SAMPLE_S), "-i", path, "-vf", f"fps={fps},scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=False,
    )
    a = np.frombuffer(r.stdout, np.uint8)
    return a.reshape(-1, h, w).astype(np.float32) if a.size >= h * w else np.zeros((0, h, w), np.float32)


def estimate_burned_captions(path: str, duration: float, fps: int = 10, bands: int = 16) -> dict[str, Any] | None:
    """Estimate burned-in caption presence, vertical band, and swap cadence without OCR."""
    duration = min(duration, CAPTION_SAMPLE_S)
    f = _gray_frames(path, fps)
    if len(f) < 3 or duration <= 0:
        return None
    d = np.abs(np.diff(f, axis=0))
    bh = f.shape[1] // bands
    per = np.stack([d[:, b * bh : (b + 1) * bh].mean(axis=(1, 2)) for b in range(bands)], 1)
    ratio = per / (np.median(per, axis=1, keepdims=True) + 1.0)
    alone = ratio > 4
    band = int(np.argmax(alone.sum(axis=0)))
    t = (np.where(alone[:, band] & (per[:, band] > 6))[0] + 1) / fps
    if len(t):
        t = t[np.insert(np.diff(t) > 0.15, 0, True)]
    gaps = np.diff(t)
    blocks = gaps[(gaps > 0.2) & (gaps < 4.0)]
    if len(t) < max(5, duration / 6) or not len(blocks) or float(np.median(blocks)) > 3.0:
        return None
    covered = float(blocks.sum()) + float(np.median(blocks))
    return {
        "faixa_y": round(band / bands + 0.5 / bands, 2),
        "trocas": int(len(t)),
        "bloco_s": round(float(np.median(blocks)), 2),
        "primeira_s": round(float(t[0]), 2),
        "cobertura_pct": round(min(100.0, 100.0 * covered / duration)),
    }


def _face_share(store: JobStore, clip: dict[str, Any]) -> int | None:
    try:
        import cv2
        from claudio.media import people as people_mod
    except Exception:
        return None
    _, ims = clip_search.load_thumbs(store, clip)
    if not ims:
        return None
    try:
        det = people_mod._det(*ims[0].size, score=0.7)
    except Exception:
        return None
    big = 0
    for im in ims:
        _, fs = det.detect(cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR))
        if fs is not None and len(fs) and float(fs[:, 2].max()) >= 0.12 * im.size[0]:
            big += 1
    return round(100 * big / len(ims))


def study_motion_and_scale(path: str, duration: float, fps: int = 4, width: int = 240) -> dict[str, Any]:
    """Study visual motion energy, scale punch-ins (jump zooms), and quiet closing hold (inspired by Cinetic study.py)."""
    if duration <= 0.5:
        return {"movimento_mediano": None, "punch_ins_por_min": None, "fechamento_parado_s": None}

    # Probe exact output dimensions BEFORE decoding so FFmpeg and numpy reshape match 100%
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    try:
        sw, sh = [int(x) for x in p.splitlines()[0].split(",")[:2]]
        tw = max(32, (width // 2) * 2)
        th = max(32, (int(round(tw * sh / max(sw, 1))) // 2) * 2)
    except Exception:
        return {"movimento_mediano": None, "punch_ins_por_min": None, "fechamento_parado_s": None}

    r = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", path,
            "-vf", f"fps={fps},scale={tw}:{th}:flags=area,format=gray",
            "-f", "rawvideo", "-",
        ],
        capture_output=True, check=False,
    )
    if not r.stdout:
        return {"movimento_mediano": None, "punch_ins_por_min": None, "fechamento_parado_s": None}

    fsize = tw * th
    n = len(r.stdout) // fsize if fsize > 0 else 0
    if n < 3:
        return {"movimento_mediano": None, "punch_ins_por_min": None, "fechamento_parado_s": None}

    frames = np.frombuffer(r.stdout[: n * fsize], dtype=np.uint8).reshape(n, th, tw)
    activity = np.array([(np.abs(b.astype(np.int16) - a) > 16).mean() for a, b in zip(frames, frames[1:])])
    mov_med = round(float(np.median(activity)), 4)

    # Quiet closing hold (stationary lockup/end-card tail)
    quiet_tail_frames = 0
    for a in reversed(activity):
        if a < 0.035:
            quiet_tail_frames += 1
        else:
            break
    quiet_tail_s = round(quiet_tail_frames / float(fps), 2)

    # Punch-in / jump-zoom detection via sparse optical flow + partial affine scale fit
    punch_ins = 0
    try:
        import cv2

        cooldown = 0
        for i in range(n - 1):
            if cooldown > 0:
                cooldown -= 1
                continue
            # Only test pairs with a noticeable visual step (potential cut / jump-zoom)
            if activity[i] < 0.06:
                continue
            pts0 = cv2.goodFeaturesToTrack(frames[i], maxCorners=80, qualityLevel=0.05, minDistance=12)
            if pts0 is None or len(pts0) < 12:
                continue
            pts1, st, _ = cv2.calcOpticalFlowPyrLK(frames[i], frames[i + 1], pts0, None, winSize=(31, 31), maxLevel=4)
            if pts1 is None or st is None:
                continue
            ok = st.reshape(-1) == 1
            if int(ok.sum()) < 10:
                continue
            M, inliers = cv2.estimateAffinePartial2D(pts0[ok], pts1[ok], method=cv2.RANSAC, ransacReprojThreshold=3.0)
            if M is None or inliers is None:
                continue
            inlier_ratio = float(inliers.mean())
            scale = float(np.hypot(M[0, 0], M[0, 1]))
            rot_deg = abs(float(np.degrees(np.arctan2(M[1, 0], M[0, 0]))))
            # Clean punch-in/out on same framing: 7%-45% scale jump, nearly zero rotation, strong geometric consensus
            if inlier_ratio >= 0.55 and rot_deg < 3.5 and (1.07 <= scale <= 1.45 or 0.69 <= scale <= 0.93):
                punch_ins += 1
                cooldown = fps  # avoid double-counting same jump across adjacent samples
    except Exception:
        punch_ins = 0

    punch_per_min = round(punch_ins * 60.0 / max(duration, 1.0), 1)
    return {
        "movimento_mediano": mov_med,
        "punch_ins_por_min": punch_per_min,
        "fechamento_parado_s": quiet_tail_s,
    }


def measure_video(path: str | Path, store: JobStore | None = None, *, skip_stt: bool = False) -> dict[str, Any]:
    """Measure one delivered video using local Whisper (never paid STT)."""
    if store is None:
        tmp_dir = tempfile.mkdtemp(prefix="claudio_learn_")
        try:
            return measure_video(path, JobStore(tmp_dir), skip_stt=skip_stt)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    lp = config.local_path(str(path))
    st = store
    rec = indexer.index_clip(lp, st, language="pt", skip_stt=skip_stt, stt_engine="whisper")
    info = rec["info"]
    pic = rec.get("picture") or {}
    aud = rec.get("audio") or {}
    dur = float(info.duration)
    cuts = [c for c in (pic.get("cuts_sec") or []) if 0.1 < c < dur - 0.1]
    shots = np.diff([0.0] + cuts + [dur]) if dur > 0 else np.array([0.0])
    words = [w for w in st.get_words(rec["clip_id"]) if str(w.get("w", "")).strip()]
    # Transcribed fine and nobody speaks: the level above the noise floor is music, not speech
    silent = not skip_stt and not words and rec.get("speech") is not None and not rec.get("stt_error")
    w, h = info.oriented_size
    lufs, peak = _loudness(lp)
    motion_study = study_motion_and_scale(lp, dur)
    return {
        "video": info.name,
        "path": info.nle_path,
        "w": w,
        "h": h,
        "fps": info.fps,
        "duracao_s": round(dur, 2),
        "planos": len(shots),
        "corte_a_cada_s": round(float(np.median(shots)), 2),
        "fala_pct": 0 if silent else round(100 * float(aud.get("speech_ratio") or 0)),
        "primeira_fala_s": round(words[0]["s"], 2) if words else None,
        "vinheta_final_s": round(dur - words[-1]["e"], 2) if words else None,
        "musica_de_fundo": (aud.get("noise_floor_db") or -99) > -42 and dur > 5,
        "lufs": lufs,
        "true_peak_db": peak,
        "legenda": estimate_burned_captions(lp, dur),
        "rosto_pct": _face_share(st, rec),
        **motion_study,
    }


def videos_in(folder: str | Path, limit: int = 12) -> list[str]:
    lp = config.local_path(str(folder))
    vs = [
        p
        for p in glob.glob(os.path.join(lp, "**", "*"), recursive=True)
        if p.lower().endswith(VIDEO_EXT)
        and not os.path.basename(p).startswith(".")
        and not any(part.lower() in PROXY_DIRS or part.startswith("_") for part in p[len(lp) :].split(os.sep))
    ]
    return sorted(vs, key=os.path.getmtime, reverse=True)[:limit]


def _stats(vals: list[float | int | None]) -> dict[str, float] | None:
    v = sorted(float(x) for x in vals if x is not None)
    if not v:
        return None
    q = lambda p: v[min(len(v) - 1, int(round(p * (len(v) - 1))))]
    return {"p10": round(q(0.1), 2), "mediana": round(statistics.median(v), 2), "p90": round(q(0.9), 2)}


def aggregate(ms: list[dict[str, Any]]) -> dict[str, Any]:
    caps = [m["legenda"] for m in ms if m.get("legenda")]
    vert = sum(m["h"] > m["w"] for m in ms)
    fmt = max({(m["w"], m["h"]) for m in ms}, key=lambda s: sum((m["w"], m["h"]) == s for m in ms))
    return {
        "videos": len(ms),
        "formato": f"{fmt[0]}x{fmt[1]} ({round(100 * sum((m['w'], m['h']) == fmt for m in ms) / len(ms))}%)",
        "vertical": vert * 2 > len(ms),
        "aspect": "9:16" if vert * 2 > len(ms) else "16:9",
        **{
            k: _stats([m.get(k) for m in ms])
            for k in (
                "duracao_s", "corte_a_cada_s", "fala_pct", "primeira_fala_s", "vinheta_final_s",
                "rosto_pct", "lufs", "true_peak_db", "movimento_mediano", "punch_ins_por_min", "fechamento_parado_s",
            )
        },
        "musica_de_fundo_pct": round(100 * sum(bool(m.get("musica_de_fundo")) for m in ms) / len(ms)),
        "legenda": (
            {
                "com_legenda_pct": round(100 * len(caps) / len(ms)),
                "bloco_s": _stats([c["bloco_s"] for c in caps]),
                "primeira_s": _stats([c["primeira_s"] for c in caps]),
                "cobertura_pct": _stats([c["cobertura_pct"] for c in caps]),
                "faixa_y": _stats([c["faixa_y"] for c in caps]),
                "obs": "estimativa sem OCR",
            }
            if caps
            else None
        ),
    }


def base_for(agg: dict[str, Any]) -> str:
    talk = (agg.get("fala_pct") or {}).get("mediana", 0) >= 35
    long_v = (agg.get("duracao_s") or {}).get("mediana", 0) > 600
    if talk:
        return "podcast" if long_v and not agg["vertical"] else ("depoimento" if agg["vertical"] else "depoimento-horizontal")
    return "beat-edit"


def draft_recipe(client: str, agg: dict[str, Any], base: str, sources: str) -> tuple[str, str]:
    loaded = recipes.load(base)
    meta = loaded["meta"]
    body = recipes.body_of(base)
    slug = recipes._key(client)
    shot = (agg.get("corte_a_cada_s") or {}).get("mediana", 4.0)
    pad = {
        **(meta.get("padroes") or {}),
        "aspect": agg["aspect"],
        "duracao": round((agg.get("duracao_s") or {}).get("mediana", 0)),
        "pace": "fast" if shot < 3 else "medium" if shot < 6 else "calm",
    }
    if agg.get("legenda") and agg["legenda"]["com_legenda_pct"] >= 50:
        pad["legendas"] = f"queimada, blocos de ~{(agg['legenda']['bloco_s'] or {}).get('mediana', '?')}s"
    if (agg.get("punch_ins_por_min") or {}).get("mediana", 0) >= 1.5:
        pad["punch_ins"] = f"sim (~{round(agg['punch_ins_por_min']['mediana'])}/min)"
    pad["musica"] = "trilha sob a fala" if agg["musica_de_fundo_pct"] >= 50 else "sem trilha"
    ver: dict[str, Any] = {"plataforma": "reels" if agg["vertical"] else "youtube"}
    first = agg.get("primeira_fala_s")
    if first and (agg.get("fala_pct") or {}).get("mediana", 0) >= 35:
        ver["gancho_s"] = round(max(0.5, first["p90"] + 0.3), 1)

    js = lambda o: json.dumps(o, ensure_ascii=False)
    br = lambda x: f"{x:.1f}".replace(".", ",").replace(",0", "") if isinstance(x, (int, float)) else str(x)
    rng = lambda k, u="": (f"{br(agg[k]['p10'])}–{br(agg[k]['p90'])}{u} (mediana {br(agg[k]['mediana'])}{u})" if agg.get(k) else "—")
    cap = agg.get("legenda")
    today = dt.date.today().isoformat()
    head = (
        f"---\nnome: {slug}\ntitulo: {client} — {meta.get('titulo', base)}\n"
        f"quando: trabalhos do cliente {client} (aprendida de {agg['videos']} vídeos prontos em {today}; base: {base})\n"
        f"padroes: {js(pad)}\nverificar: {js(ver)}\nentregas: {js(meta.get('entregas') or [])}\n"
        f"ferramentas: {js(meta.get('ferramentas') or [])}\n---\n"
    )
    cap_txt = (
        f"em {cap['com_legenda_pct']} % dos vídeos; blocos de {br((cap['bloco_s'] or {}).get('mediana', '?'))} s; "
        f"a {round(100 * (cap['faixa_y'] or {}).get('mediana', 0))} % da altura; desde {br((cap['primeira_s'] or {}).get('mediana', '?'))} s"
        if cap
        else "não detectada"
    )
    measured = (
        f"## Medido nos vídeos prontos\n\n"
        f"{agg['videos']} vídeos de `{sources}`, medidos sem IA em {today}.\n\n"
        f"| Métrica | Valor |\n|---|---|\n"
        f"| formato | {agg['formato']} |\n"
        f"| duração | {rng('duracao_s', ' s')} |\n"
        f"| corte a cada | {rng('corte_a_cada_s', ' s')} |\n"
        f"| fala | {rng('fala_pct', ' %')} do tempo |\n"
        f"| primeira fala (gancho) | {rng('primeira_fala_s', ' s')} |\n"
        f"| vinheta / cartela final | {rng('vinheta_final_s', ' s')} |\n"
        f"| rosto na tela | {rng('rosto_pct', ' %')} do tempo |\n"
        f"| energia visual (movimento) | {rng('movimento_mediano')} |\n"
        f"| punch-ins / jump-zooms | {rng('punch_ins_por_min', ' /min')} |\n"
        f"| fechamento parado (lockup) | {rng('fechamento_parado_s', ' s')} |\n"
        f"| trilha sob a fala | em {agg['musica_de_fundo_pct']} % dos vídeos |\n"
        f"| legenda queimada (estimativa) | {cap_txt} |\n"
        f"| loudness | {rng('lufs', ' LUFS')}; pico {rng('true_peak_db', ' dB')} |\n\n"
        f"*(Seções abaixo vindas da receita base `{base}`: ajuste ao cliente com `recipe(action='save')`.)*\n\n"
    )
    return slug, head + "\n" + measured + body


def learn_from_videos(
    client: str,
    *,
    folder: str | None = None,
    paths: list[str] | None = None,
    base: str | None = None,
    write_recipe: bool = True,
    save_profile: bool = True,
    overwrite: bool = False,
    limit: int = 12,
    skip_stt: bool = False,
    progress: Callable[[str], None] = lambda *_: None,
) -> dict[str, Any]:
    vids = [config.local_path(p) for p in paths] if paths else (videos_in(folder, limit) if folder else [])
    if not vids:
        return {"error": f"nenhum vídeo encontrado em {folder or paths}"}
    if base:
        try:
            recipes.load(base)  # checked before the long part, not after measuring everything
        except KeyError as e:
            return {"error": str(e.args[0])}
    tmp_root = Path(tempfile.mkdtemp(prefix="claudio_learn_job_"))
    ms: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        store = JobStore(tmp_root)
        for k, v in enumerate(vids):
            progress(f"{k + 1}/{len(vids)} {os.path.basename(v)}")
            try:
                ms.append(measure_video(v, store=store, skip_stt=skip_stt))
            except Exception as e:
                errors.append(f"{os.path.basename(v)}: {str(e)[:120]}")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    if not ms:
        return {"error": "nenhum vídeo medido", "errors": errors}
    agg = aggregate(ms)
    chosen_base = base or base_for(agg)
    src = config.nle_path(folder) if folder else f"{len(vids)} arquivos"
    slug, text = draft_recipe(client, agg, chosen_base, src)
    out: dict[str, Any] = {
        "cliente": client,
        "base": chosen_base,
        "medido": agg,
        "videos": [m["video"] for m in ms],
        "errors": errors,
    }
    if write_recipe:
        d = recipes.user_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{slug}.md"
        if p.exists() and not overwrite:
            stem = f"{slug}-rascunho-{dt.date.today().isoformat()}"
            p = d / f"{stem}.md"
            text = text.replace(f"nome: {slug}\n", f"nome: {stem}\n", 1)
        p.write_text(text, encoding="utf-8")
        out["receita"] = config.nle_path(p)
        out["receita_nome"] = p.stem
    if save_profile:
        prof = clients.load_client(client) or {}
        upd: dict[str, Any] = {
            "house_style": {"medido_videos": {**agg, "fonte": src, "quando": dt.date.today().isoformat()}}
        }
        if write_recipe and not prof.get("receita"):
            upd["receita"] = out["receita_nome"]
        saved = clients.save_client(client, upd)
        out["perfil"] = saved.get("_file")
    return out
