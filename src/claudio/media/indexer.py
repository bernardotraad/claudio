"""claudio.media.indexer — unified single-pipeline media indexer + verified card offload (xxHash64)."""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import numpy as np

from claudio import config
from claudio.media import stt as stt_mod
from claudio.media.fingerprint import content_id, full_xxhash64
from claudio.media.probe import MediaInfo, detect_color_profile, find_local_proxy, list_media_files, probe_media
from claudio.media.store import JobStore

SR = 16000
HOP = 0.02
QFPS = 6
THUMB_STEP = 2.0
THUMB_W = 256


def _analyze_audio(source_path: str, blob_dir: Path, info: MediaInfo, force: bool = False) -> tuple[dict[str, Any] | None, np.ndarray | None]:
    if not info.audio_streams:
        return None, None
    pcm = blob_dir / "a16.pcm"
    wav = blob_dir / "a16.wav"
    if force or not pcm.is_file():
        # Decode to a side file: an interrupted run must never leave a truncated a16.pcm to be reused
        tmp = blob_dir / "a16.pcm.part"
        config.run_cmd([
            "ffmpeg", "-y", "-loglevel", "error", "-i", source_path,
            "-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "s16le", str(tmp),
        ])
        os.replace(tmp, pcm)
        wav.unlink(missing_ok=True)
    x = np.fromfile(pcm, np.int16).astype(np.float32) / 32768.0
    hop = int(SR * HOP)
    n = len(x) // hop
    if n < 1:
        return None, None
    fr = x[: n * hop].reshape(n, hop)
    rms = np.sqrt((fr ** 2).mean(1) + 1e-12)
    db = (20.0 * np.log10(rms + 1e-9)).astype(np.float32)
    peak = np.abs(fr).max(1)
    np.save(blob_dir / "rms_db.npy", db)
    floor = float(np.percentile(db, 10))
    thr = max(floor + 10.0, -50.0)
    loud = db > thr
    sil, i = [], 0
    while i < n:
        if not loud[i]:
            j = i
            while j < n and not loud[j]:
                j += 1
            if (j - i) * HOP >= 0.4:
                sil.append([round(i * HOP, 2), round(j * HOP, 2)])
            i = j
        else:
            i += 1
    # Lightweight wav for STT tools
    if not wav.is_file():
        import wave
        tmp_wav = blob_dir / "a16.wav.part"
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SR)
            wf.writeframes(pcm.read_bytes())
        os.replace(tmp_wav, wav)
    return {
        "noise_floor_db": round(floor, 1),
        "silence_threshold_db": round(thr, 1),
        "peak_db": round(float(20.0 * np.log10(peak.max() + 1e-9)), 1),
        "clipped_ms": int((peak > 0.995).sum() * HOP * 1000),
        "silences": sil,
        "speech_ratio": round(float(loud.mean()), 3),
    }, db


def _phase_shift(a: np.ndarray, b: np.ndarray) -> tuple[int, int, float]:
    win = np.outer(np.hanning(a.shape[0]), np.hanning(a.shape[1]))
    A, B = np.fft.fft2(a * win), np.fft.fft2(b * win)
    R = A * np.conj(B)
    r = np.fft.ifft2(R / (np.abs(R) + 1e-9)).real
    y, x = np.unravel_index(np.argmax(r), r.shape)
    if y > a.shape[0] // 2:
        y -= a.shape[0]
    if x > a.shape[1] // 2:
        x -= a.shape[1]
    return int(x), int(y), float(r.max())


def _analyze_picture(source_path: str, blob_dir: Path, info: MediaInfo) -> dict[str, Any] | None:
    if not info.has_video or info.is_still or info.width <= 0:
        return None
    qw = 480
    qh = max(2, int(round(qw * info.height / info.width / 2)) * 2)
    tw = THUMB_W
    th = max(2, int(round(tw * info.height / info.width / 2)) * 2)
    qraw = blob_dir / "q.gray"
    craw = blob_dir / "thumbs.rgb"
    if config.IS_MAC:
        hw_attempts: list[list[str]] = [["-hwaccel", "videotoolbox"], []]
    elif str(config.env("GPU", "1")) != "0":
        # Try NVDEC on NVIDIA GPUs, falling back to CPU software decode for 10-bit 4:2:2 (Canon R6 / Sony)
        hw_attempts = [["-hwaccel", "cuda"], []]
    else:
        hw_attempts = [[]]

    last_err: Exception | None = None
    for hw in hw_attempts:
        try:
            config.run_cmd([
                "ffmpeg", "-y", "-loglevel", "error", *hw, "-i", source_path,
                "-filter_complex",
                f"[0:v:0]split=2[a][b];[a]fps={QFPS},scale={qw}:{qh}:flags=area,format=gray[q];"
                f"[b]fps=1/{THUMB_STEP}:round=near,scale={tw}:{th}:flags=area,format=rgb24[c]",
                "-map", "[q]", "-f", "rawvideo", str(qraw),
                "-map", "[c]", "-f", "rawvideo", str(craw),
            ])
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            qraw.unlink(missing_ok=True)
            craw.unlink(missing_ok=True)
    if last_err is not None:
        raise last_err
    q = np.fromfile(qraw, np.uint8)
    q = q[: (len(q) // (qw * qh)) * qw * qh].reshape(-1, qh, qw).astype(np.float32)
    qraw.unlink(missing_ok=True)
    rows, cuts = [], []
    prev = None
    prev_full = None
    cy0, cy1 = qh // 5, max(qh // 5 + 4, qh - qh // 5)
    cx0, cx1 = qw // 5, max(qw // 5 + 4, qw - qw // 5)
    for i, f in enumerate(q):
        lap = -4 * f[1:-1, 1:-1] + f[:-2, 1:-1] + f[2:, 1:-1] + f[1:-1, :-2] + f[1:-1, 2:]
        cf = f[cy0:cy1, cx0:cx1]
        clap = -4 * cf[1:-1, 1:-1] + cf[:-2, 1:-1] + cf[2:, 1:-1] + cf[1:-1, :-2] + cf[1:-1, 2:]
        small = f[::2, ::2]
        dx, dy, conf = _phase_shift(prev, small) if prev is not None else (0, 0, 1.0)
        if prev_full is not None:
            mad = float(np.abs(f - prev_full).mean())
            if mad > 28.0:
                cuts.append(round(i / QFPS, 3))
        prev = small
        prev_full = f
        rows.append((
            i / QFPS, float(lap.var()), float(f.mean()),
            float((f > 250).mean()), float((f < 6).mean()),
            dx * 2, dy * 2, conf, float(clap.var()),
        ))
    m = np.array(rows, np.float32) if rows else np.zeros((0, 9), np.float32)
    np.save(blob_dir / "q.npy", m)
    return {
        "cuts_sec": cuts,
        "samples": len(m),
        "qfps": QFPS,
        "thumb_size": [tw, th],
        "luma_mean": round(float(m[:, 2].mean()), 1) if len(m) else 0.0,
    }


def _transcribe(
    cid: str, store: JobStore, bdir: Path, audio_meta: dict[str, Any],
    language: str | None, vocabulary: str | None, engine: str | None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Transcribe the cached wav into the store -> (speech_meta, engine, error)."""
    try:
        res = stt_mod.transcribe(bdir / "a16.wav", language=language, vocabulary=vocabulary, engine=engine)
        words = res["words"]
        rms = bdir / "rms_db.npy"
        if rms.is_file():
            words = stt_mod.align_words_to_voice(words, np.load(rms), HOP, audio_meta["silence_threshold_db"])
        store.replace_words(cid, words)
        meta = {"language": res["language"], "n_words": len(words), "text_preview": res["text"][:300]}
        return meta, res["engine"], res.get("stt_error")
    except Exception as e:
        return None, None, str(e)[:200]


def _needs_stt(rec: dict[str, Any]) -> bool:
    """Indexed clip whose audio never got a transcript: STT failed, or it was indexed with skip_stt."""
    speech = rec["speech"]
    # An error next to a real transcript means a fallback engine did the job: nothing to redo
    return bool(rec["audio"]) and (speech is None or bool(rec["stt_error"] and not speech.get("n_words")))


def index_clip(
    path: str | Path,
    store: JobStore,
    *,
    language: str | None = None,
    vocabulary: str | None = None,
    force: bool = False,
    skip_stt: bool = False,
    stt_engine: str | None = None,
    progress: Callable[[str, float], None] = lambda *_: None,
) -> dict[str, Any]:
    """Index a single media clip into JobStore (idempotent by content_id).

    Auto-detects spoken language when `language` is None/'auto'. Always inserts the `clips`
    parent row BEFORE `replace_words()` so SQLite foreign keys never fail on 1st indexing.
    """
    lp = config.local_path(str(path))
    cid = content_id(lp)
    existing = store.get_clip(cid)
    if existing and existing["indexed_at"] and not force:
        if existing["path"] != lp and not os.path.isfile(existing["path"]):
            # Same content at a new place (moved/renamed job): follow the file instead of keeping a dead path
            store.relocate_clip(cid, lp)
            existing = store.get_clip(cid) or existing
        if skip_stt or not _needs_stt(existing):
            return existing
        progress("speech", 0.75)
        bdir = store.blob_dir(cid)
        if not (bdir / "a16.wav").is_file():
            src = store.get_proxy(lp) or find_local_proxy(lp) or lp
            _analyze_audio(src, bdir, existing["info"])
        speech, eng, err = _transcribe(cid, store, bdir, existing["audio"], language, vocabulary, stt_engine)
        store.upsert_clip(existing["info"], audio=existing["audio"], picture=existing["picture"],
                          speech=speech, stt_engine=eng, stt_error=err, indexed=True)
        progress("done", 1.0)
        return store.get_clip(cid) or {}

    progress("probe", 0.05)
    info = probe_media(lp, cid=cid)
    proxy = store.get_proxy(lp) or find_local_proxy(lp)
    source = proxy if (proxy and os.path.isfile(proxy)) else lp
    bdir = store.blob_dir(cid)

    progress("audio", 0.15)
    audio_meta, _ = _analyze_audio(source, bdir, info, force=force)

    progress("picture", 0.45)
    pic_meta = _analyze_picture(source, bdir, info)

    if info.has_video and not info.is_still:
        from claudio.media.visual import grab_many
        try:
            sample = [im for _, im in grab_many(source, info.duration * 0.1, info.duration * 0.9, 4, 320)]
            info = info.model_copy(update={"color": detect_color_profile(info, sample)})
        except Exception:
            pass

    # Persist the parent `clips` row BEFORE `replace_words()` so `words.clip_id -> clips(clip_id)` FK always succeeds!
    store.upsert_clip(info, audio=audio_meta, picture=pic_meta, indexed=False)

    speech_meta = None
    eng = None
    stt_err = None
    if not skip_stt and audio_meta and (bdir / "a16.wav").is_file():
        progress("speech", 0.75)
        speech_meta, eng, stt_err = _transcribe(cid, store, bdir, audio_meta, language, vocabulary, stt_engine)

    store.upsert_clip(
        info,
        audio=audio_meta,
        picture=pic_meta,
        speech=speech_meta,
        stt_engine=eng,
        stt_error=stt_err,
        indexed=True,
    )
    progress("done", 1.0)
    return store.get_clip(cid) or {}


def index_folder(
    folder: str | Path,
    store: JobStore,
    *,
    language: str | None = None,
    vocabulary: str | None = None,
    force: bool = False,
    skip_stt: bool = False,
    sidecars: bool = False,
    progress: Callable[[str, float, str], None] = lambda *_: None,
) -> dict[str, Any]:
    """Index every media clip in `folder` using the unified SQLite job tracker."""
    STAGE_PT = {
        "probe": "lendo metadados e proxy",
        "audio": "analisando áudio e picos",
        "picture": "analisando foco, estabilidade e cortes",
        "speech": "transcrevendo fala (Scribe / Whisper)",
        "done": "salvo no índice",
    }
    files = list_media_files(folder)
    total = len(files)
    job_id = f"idx-{uuid.uuid4().hex[:8]}"
    store.upsert_job(job_id, "index", "running", 0.0, "starting", f"0/{total} clipes", {"folder": str(folder)})
    progress("index", 0.0, f"Encontrados {total} arquivo(s) em {os.path.basename(str(folder)) or str(folder)}")
    done = 0
    cached = 0
    with_speech = 0
    errors: list[str] = []
    try:
        for i, f in enumerate(files):
            nm = os.path.basename(f)
            base_frac = i / max(total, 1)
            prefix = f"{i + 1}/{total} · {nm}"
            store.upsert_job(job_id, "index", "running", base_frac, nm, prefix)
            progress("index", base_frac, f"{prefix} — iniciando")

            def _sub(stage: str, sfrac: float, _i: int = i, _pref: str = prefix) -> None:
                desc = STAGE_PT.get(stage, stage)
                overall = (_i + min(0.99, max(0.0, sfrac))) / max(total, 1)
                progress("index", overall, f"{_pref} — {desc}")

            try:
                prev = store.get_clip(content_id(config.local_path(str(f)))) or {}
                existed = (not force) and bool(prev.get("indexed_at")) and (skip_stt or not _needs_stt(prev))
                rec = index_clip(
                    f, store, language=language, vocabulary=vocabulary,
                    force=force, skip_stt=skip_stt, progress=_sub,
                )
                if existed:
                    cached += 1
                    progress("index", (i + 1) / max(total, 1), f"{prefix} — já indexado (cache)")
                if rec.get("stt_error") and _needs_stt(rec):
                    errors.append(f"{nm}: transcrição falhou ({rec['stt_error']}); rode de novo para tentar só a fala")
                if rec.get("speech") and (rec["speech"].get("n_words") or 0) > 0:
                    with_speech += 1
                done += 1
            except Exception as e:
                errors.append(f"{nm}: {e}")
        result: dict[str, Any] = {
            "indexed": done,
            "total": total,
            "newly_indexed": done - cached,
            "cached": cached,
            "with_speech": with_speech,
            "broll_only": max(0, done - with_speech),
            "errors": errors,
            "db": str(store.db_path),
        }
        if sidecars:
            from claudio.media import sidecars as sidecars_mod
            result["sidecars"] = sidecars_mod.write_sidecars(store)
        store.upsert_job(job_id, "index", "done", 1.0, "done", f"{done}/{total} clipes", result=result)
        return result
    except Exception as e:
        store.upsert_job(job_id, "index", "error", done / max(len(files), 1), "error", str(e), error=str(e))
        raise


def ingest_card(
    card: str | Path,
    job_root: str | Path,
    *,
    camera: str | None = None,
    dry_run: bool = False,
    progress: Callable[[float, str], None] = lambda *_: None,
) -> dict[str, Any]:
    """Verified xxHash64 offload from camera card into profile folders. Never overwrites, never touches card."""
    src_root = Path(config.local_path(str(card)))
    if not src_root.is_dir():
        raise FileNotFoundError(src_root)
    cam_name = camera or src_root.name or "CAM"
    dest_vid = config.profile_folder("brutos", job_root) / cam_name
    dest_aud = config.profile_folder("audio", job_root)
    dest_pho = config.profile_folder("fotos", job_root)

    plan: list[tuple[Path, Path]] = []
    for dp, _, fn in os.walk(src_root):
        for f in sorted(fn):
            if f.startswith("._") or f.startswith("."):
                continue
            p = Path(dp) / f
            ext = p.suffix.lower()
            if ext in config.VIDEO_EXT or ext == ".xml":
                plan.append((p, dest_vid / f))
            elif ext in config.AUDIO_EXT:
                plan.append((p, dest_aud / f))
            elif ext in config.STILL_EXT or ext in (".cr3", ".arw", ".dng", ".raw"):
                plan.append((p, dest_pho / f))

    if dry_run:
        return {"dry_run": True, "files": len(plan), "sample": [{"src": str(a), "dst": str(b)} for a, b in plan[:20]]}

    copied, skipped, verified = [], [], 0
    for idx, (src, dst) in enumerate(plan):
        progress(idx / max(len(plan), 1), src.name)
        src_hash = full_xxhash64(src)
        target = dst
        n, already = 2, False
        while target.exists():
            # Compare with every copy of that name, not just the first: a card offloaded twice adds nothing
            if full_xxhash64(target) == src_hash:
                already = True
                break
            target = dst.parent / f"CARD_{n}" / dst.name
            n += 1
        if already:
            skipped.append(str(target))
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".part")
        shutil.copy2(src, tmp)
        dst_hash = full_xxhash64(tmp)
        if dst_hash != src_hash:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Falha de verificação xxHash64 em {src.name}")
        os.replace(tmp, target)
        copied.append(str(target))
        verified += 1
    progress(1.0, "concluído")
    return {"copied": len(copied), "skipped_identical": len(skipped), "verified": verified, "files": copied}
