"""claudio.dsp.sfx — deterministic whoosh (b-roll entries) + pop (caption keywords) sound design on TimelineIR."""
from __future__ import annotations

import os
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Any

import numpy as np

from claudio import config
from claudio.dsp.captions import mark_emphasis
from claudio.timeline.ir import AudioSettings, TimelineClip, TimelineIR

SR = 48000
LEVEL_DB = {"whoosh": -20.0, "pop": -24.0}
PEAK_AT = {"whoosh": 0.72, "pop": 0.0}


def _write_wav(path: Path, x: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".wav.part")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(x, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
    os.replace(tmp, path)


def builtin_sfx(kind: str) -> Path:
    d = config.cache_root() / "sfx"
    p = d / f"{kind}.wav"
    if p.is_file():
        return p
    rng = np.random.default_rng(7)
    if kind == "whoosh":
        n = int(0.55 * SR)
        t = np.arange(n) / SR
        noise = rng.standard_normal(n)
        f = 300.0 + 3200.0 * (t / t[-1]) ** 2
        y = np.zeros(n)
        lp = bp = 0.0
        for i in range(n):
            g = 2.0 * np.sin(np.pi * f[i] / SR)
            lp += g * bp
            hp = noise[i] - lp - 0.6 * bp
            bp += g * hp
            y[i] = bp
        peak_t = PEAK_AT["whoosh"] * t[-1]
        env = np.where(t < peak_t, (t / peak_t) ** 2, np.exp(-(t - peak_t) * 18.0))
        x = y * env
    else:
        n = int(0.09 * SR)
        t = np.arange(n) / SR
        f = 900.0 * np.exp(-t * 18.0) + 380.0
        x = np.sin(2.0 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 45.0) * np.minimum(1.0, t / 0.002)
    x = x / (np.abs(x).max() + 1e-9) * 0.89
    _write_wav(p, x.astype(np.float32))
    return p


def sfx_library(sfx_dir: str | Path | None = None) -> dict[str, list[Path]]:
    lib: dict[str, list[Path]] = {"whoosh": [], "pop": []}
    if sfx_dir:
        d = Path(config.local_path(str(sfx_dir)))
        if d.is_dir():
            for f in sorted(d.iterdir()):
                if f.suffix.lower() in (".wav", ".aif", ".aiff", ".mp3"):
                    for k in lib:
                        if f.name.lower().startswith(k):
                            lib[k].append(f)
    for k in lib:
        if not lib[k]:
            lib[k] = [builtin_sfx(k)]
    return lib


def broll_entries(ir: TimelineIR, bridge: float = 0.5) -> list[float]:
    F = ir.fps_float
    dur = ir.duration_s
    its = sorted(
        (
            c for c in ir.video_clips()
            if c.track_index >= 2 and c.enabled and c.kind == "video"
            and not (c.tl_in_f / F < 0.1 and (c.tl_out_f - c.tl_in_f) / F > 0.8 * max(dur, 0.1))
        ),
        key=lambda c: c.tl_in_f,
    )
    out: list[float] = []
    covered_to: float | None = None
    for c in its:
        s, e = c.tl_in_f / F, c.tl_out_f / F
        if (covered_to is None or s - covered_to > bridge) and s > 0.3:
            out.append(round(s, 3))
        covered_to = max(covered_to or 0.0, e)
    return out


def _space(ts: list[float], gap: float) -> list[float]:
    out: list[float] = []
    for t in sorted(ts):
        if not out or t - out[-1] >= gap:
            out.append(t)
    return out


def _decode_sfx_mono(path: Path, sr: int = SR) -> tuple[np.ndarray, int]:
    """Decode any SFX file (.wav/.mp3/.aif/.m4a) to float32 mono using loudest channel to avoid phase loss."""
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as w:
                nch = w.getnchannels()
                sw = w.getsampwidth()
                rate = w.getframerate()
                frames = w.readframes(w.getnframes())
            if sw == 2 and frames:
                arr = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
                if nch > 1:
                    ch = arr[: (len(arr) // nch) * nch].reshape(-1, nch)
                    loudest = int(np.argmax(np.mean(ch ** 2, axis=0)))
                    arr = ch[:, loudest]
                return arr, rate
        except Exception:
            pass

    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True, check=False,
    ).stdout
    if not raw or len(raw) < 8:
        return np.zeros(0, dtype=np.float32), sr
    arr = np.frombuffer(raw, dtype=np.float32)
    ch = arr[: (len(arr) // 2) * 2].reshape(-1, 2)
    loudest = int(np.argmax(np.mean(ch ** 2, axis=0)))
    return ch[:, loudest], sr


def measure_sfx_attack(path: str | Path) -> dict[str, float]:
    """Measure real SFX duration, sharp transient onset (attack_s), and energy climax (peak_s).

    Adapted from Cinetic Studio's rhythm.py onset finder (MIT):
    - Aligns 'pop'/'hit' clips by `attack_s` (eliminating leading silence in custom SFX files).
    - Aligns 'whoosh'/'riser' clips by `peak_s` so the lead-in naturally precedes the cut.
    """
    p = Path(config.local_path(str(path)))
    x, sr = _decode_sfx_mono(p)
    if len(x) < max(64, sr // 100):
        dur = _wav_duration(p) if p.suffix.lower() == ".wav" else 0.5
        return {"duration_s": round(dur, 4), "attack_s": 0.0, "peak_s": round(dur * 0.5, 4), "peak_db": -60.0}

    dur = len(x) / float(sr)
    hop = max(1, sr // 1000)  # 1 ms resolution
    n_win = len(x) // hop
    blocks = x[: n_win * hop].reshape(n_win, hop)
    rms = np.sqrt(np.mean(blocks ** 2, axis=1) + 1e-12)
    # 5 ms smoothing kernel for stable energy envelope
    k = min(5, max(1, len(rms)))
    sm = np.convolve(rms, np.ones(k, dtype=np.float32) / k, mode="same")

    peak_idx = int(np.argmax(sm))
    peak_val = float(sm[peak_idx])
    peak_db = round(float(20.0 * np.log10(float(np.max(np.abs(x))) + 1e-9)), 1)

    # Positive slope finds the steepest transient onset
    prev = np.r_[sm[0], sm[:-1]]
    rise = np.maximum(sm - prev, 0.0)
    rise_idx = int(np.argmax(rise))
    # Walk backward from steepest rise to the -30 dB gate to catch the exact transient start
    gate = max(peak_val * 0.032, 1e-4)  # ~ -30 dB below peak
    j = rise_idx
    while j > 0 and sm[j - 1] >= gate:
        j -= 1
    # Refine inside the 1 ms window
    sub = blocks[j]
    sub_hits = np.flatnonzero(np.abs(sub) >= gate)
    sample_idx = j * hop + (int(sub_hits[0]) if len(sub_hits) else 0)
    attack_s = sample_idx / float(sr)
    peak_s = (peak_idx * hop) / float(sr)

    return {
        "duration_s": round(dur, 4),
        "attack_s": round(attack_s, 4),
        "peak_s": round(peak_s, 4),
        "peak_db": peak_db,
    }


def _wav_duration(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def apply_sfx(
    ir: TimelineIR,
    *,
    words: list[dict[str, Any]] | None = None,
    whoosh: bool = True,
    pops: bool = True,
    sfx_dir: str | Path | None = None,
    dest_dir: str | Path | None = None,
    extra_keywords: tuple[str, ...] = (),
    min_gap: float = 0.6,
) -> tuple[TimelineIR, dict[str, Any]]:
    lib = sfx_library(sfx_dir)
    if dest_dir:
        d = Path(config.local_path(str(dest_dir)))
        d.mkdir(parents=True, exist_ok=True)
        for k, ps in lib.items():
            copied = []
            for p in ps:
                dst = d / p.name
                if not dst.exists() or dst.stat().st_size != p.stat().st_size:
                    shutil.copyfile(p, dst)
                copied.append(dst)
            lib[k] = copied

    events: list[tuple[float, str, Path]] = []
    if whoosh:
        for k, t in enumerate(_space(broll_entries(ir), min_gap)):
            events.append((t, "whoosh", lib["whoosh"][k % len(lib["whoosh"])]))
    if pops and words:
        busy = [t for t, *_ in events]
        kw_ts = [round(w["s"], 3) for w in mark_emphasis(words, extra_keywords) if w.get("em")]
        hits = [t for t in _space(kw_ts, 1.2) if all(abs(t - b) > 0.35 for b in busy)]
        for k, t in enumerate(hits):
            events.append((t, "pop", lib["pop"][k % len(lib["pop"])]))

    if not events:
        return ir, {"placed": 0, "whooshes": 0, "pops": 0, "note": "nada para sonorizar"}

    F = ir.fps_float
    next_a = max((c.track_index for c in ir.audio_clips()), default=0) + 1
    sfx_clips: list[TimelineClip] = []
    last_end = -1
    attack_cache: dict[str, dict[str, float]] = {}

    for k, (t, kind, path) in enumerate(sorted(events)):
        key = str(path)
        if key not in attack_cache:
            attack_cache[key] = measure_sfx_attack(path)
        m = attack_cache[key]
        dur = m["duration_s"]
        # Whoosh aligns its energy climax (`peak_s`) to the cut; pop aligns its sharp transient (`attack_s`).
        anchor_s = m["peak_s"] if kind == "whoosh" else m["attack_s"]
        n_f = max(1, int(round(dur * F)))
        st_f = max(0, int(round((t - anchor_s) * F)))
        if st_f < last_end:
            continue
        last_end = st_f + n_f
        sfx_clips.append(TimelineClip(
            id=f"sfx-{k + 1}",
            name=kind,
            path=str(path),
            nle_path=config.nle_path(path),
            kind="audio",
            track_index=next_a,
            tl_in_f=st_f,
            tl_out_f=st_f + n_f,
            src_in_s=0.0,
            src_out_s=round(dur, 4),
            src_duration_s=round(dur, 4),
            audio_channels=1,
            audio_rate=SR,
            audio=AudioSettings(role="sfx", gain_db=LEVEL_DB[kind], layout="mono"),
            label_color="Caribbean",
        ))

    new_ir = ir.model_copy(update={"name": f"{ir.name} (com SFX)", "clips": [*ir.clips, *sfx_clips]})
    return new_ir, {
        "sequence": new_ir.name,
        "placed": len(sfx_clips),
        "whooshes": sum(1 for c in sfx_clips if c.name == "whoosh"),
        "pops": sum(1 for c in sfx_clips if c.name == "pop"),
        "sfx_track": f"A{next_a}",
        "levels_db": LEVEL_DB,
        "measured_attacks": {Path(p).name: v for p, v in attack_cache.items()},
    }
