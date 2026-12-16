"""claudio.dsp.stereo — detect one-sided lav/mic channels, convert to dual mono, and optionally level speech.

Operates cleanly on TimelineIR (no XML mutation).
"""
from __future__ import annotations

import subprocess
from typing import Any

import numpy as np

from claudio import config
from claudio.timeline.ir import TimelineIR

SILENT_DB = -60.0
GAP_DB = 20.0
SR = 16000
MAX_GAIN_DB = 12.0
DIALOGUE_LUFS = -18.0


def _rms_db(x: np.ndarray) -> float:
    return float(20.0 * np.log10(np.sqrt(np.mean(np.square(x))) + 1e-9)) if len(x) else -120.0


def decode_stereo_range(path: str, s: float, e: float, sr: int = SR) -> tuple[np.ndarray, float, float]:
    lp = config.local_path(path)
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-ss", f"{max(s, 0.0):.3f}", "-t", f"{max(e - s, 0.1):.3f}",
            "-i", lp, "-vn", "-map", "0:a:0", "-ac", "2", "-ar", str(sr), "-f", "s16le", "-",
        ],
        capture_output=True,
    ).stdout
    if not raw:
        return np.zeros((0, 2), np.float32), -120.0, -120.0
    x = np.frombuffer(raw, np.int16)[: (len(raw) // 4) * 2].reshape(-1, 2).astype(np.float32) / 32768.0
    return x, _rms_db(x[:, 0]), _rms_db(x[:, 1])


def analyze_channel_layout(path: str, s: float, e: float) -> dict[str, Any]:
    """Classify a clip's L/R audio: 'stereo', 'one_side', 'two_mics', or 'silent'."""
    x, l_db, r_db = decode_stereo_range(path, s, min(e, s + 25.0))
    live_side: int | None = None
    corr: float | None = None
    if l_db <= SILENT_DB and r_db <= SILENT_DB:
        kind = "silent"
    elif l_db <= SILENT_DB or (r_db - l_db) >= GAP_DB:
        kind, live_side = "one_side", 2
    elif r_db <= SILENT_DB or (l_db - r_db) >= GAP_DB:
        kind, live_side = "one_side", 1
    else:
        corr = float(np.corrcoef(x[:, 0], x[:, 1])[0, 1]) if len(x) > SR else 1.0
        kind = "stereo" if corr >= 0.5 else "two_mics"
    active = x[:, live_side - 1] if live_side else x.mean(axis=1) if len(x) else np.zeros(0, np.float32)
    return {
        "kind": kind,
        "live_side": live_side,
        "left_db": round(l_db, 1),
        "right_db": round(r_db, 1),
        "corr": round(corr, 3) if corr is not None else None,
        "active_db": round(_rms_db(active), 1),
    }


def apply_stereo_fix(ir: TimelineIR, normalize: bool = False) -> tuple[TimelineIR, dict[str, Any]]:
    """Return a new TimelineIR with one-sided audio converted to dual-mono (and optional speech normalization)."""
    F = ir.fps_float
    fixed_clips = []
    made_dual_mono: list[dict[str, Any]] = []
    two_mics_kept: list[str] = []
    normalized: list[dict[str, Any]] = []
    skipped: list[str] = []

    for c in ir.clips:
        if c.kind != "audio" or not c.enabled or not c.path:
            fixed_clips.append(c)
            continue
        try:
            st = analyze_channel_layout(c.path, c.src_in_s, c.src_out_s)
        except Exception as e:
            skipped.append(f"{c.name}: {e}")
            fixed_clips.append(c)
            continue

        aud = c.audio
        if st["kind"] == "one_side":
            aud = aud.model_copy(update={"layout": "dual_mono", "channel_override": st["live_side"]})
            made_dual_mono.append({
                "clip": c.name,
                "tl_s": round(c.tl_in_f / F, 2),
                "side": "L" if st["live_side"] == 1 else "R",
            })
        elif st["kind"] == "two_mics":
            aud = aud.model_copy(update={"layout": "dual_mono"})
            two_mics_kept.append(c.name)

        if normalize and not aud.keyframes and st["kind"] != "silent" and aud.role == "dialogue":
            delta = max(-12.0, min(MAX_GAIN_DB, DIALOGUE_LUFS - st["active_db"]))
            if abs(delta) >= 0.5:
                aud = aud.model_copy(update={"gain_db": round(aud.gain_db + delta, 2)})
                normalized.append({
                    "clip": c.name,
                    "delta_db": round(delta, 1),
                    "capped": abs(delta - MAX_GAIN_DB) < 0.05,
                })

        fixed_clips.append(c.model_copy(update={"audio": aud}))

    new_ir = ir.model_copy(update={"name": f"{ir.name} (estéreo)", "clips": fixed_clips})
    return new_ir, {
        "sequence": new_ir.name,
        "made_dual_mono": made_dual_mono,
        "two_live_channels_kept": two_mics_kept,
        "normalized": normalized,
        "skipped": skipped,
        "target_lufs": DIALOGUE_LUFS,
    }
