"""claudio.timeline.uxp_bridge — bidirectional TimelineIR <-> native Premiere Pro UXP DOM bridge (zero XML)."""
from __future__ import annotations

import re
from fractions import Fraction
from pathlib import PurePosixPath
from typing import Any

from claudio import config
from claudio.timeline.ir import AudioSettings, Marker, TimelineClip, TimelineIR, Transform


def _fps_str(fps: float) -> str:
    if abs(fps - 23.976) < 0.02:
        return "24000/1001"
    if abs(fps - 29.97) < 0.02:
        return "30000/1001"
    if abs(fps - 59.94) < 0.03:
        return "60000/1001"
    if abs(fps - round(fps)) < 0.01:
        return str(int(round(fps)))
    f = Fraction(fps).limit_denominator(1001)
    return f"{f.numerator}/{f.denominator}"


def ir_to_uxp_plan(
    ir: TimelineIR,
    *,
    target: str = "auto",
    clear_existing: bool = False,
) -> dict[str, Any]:
    """Convert a validated TimelineIR into a native Premiere UXP `buildSequence` payload (no XML import)."""
    F = ir.fps_float
    # Detect exact linked video+audio pairs (same path, same timeline span, same source span, flat 0 dB gain)
    # so Premiere places them in one linked overwrite instead of two unlinked clips.
    aud_by_sig: dict[tuple[str, int, int, int], TimelineClip] = {}
    for a in ir.audio_clips():
        if a.audio.keyframes or abs(a.audio.gain_db) > 0.05 or not a.enabled:
            continue
        sig = (config.local_path(a.path).lower(), a.tl_in_f, a.tl_out_f, int(round(a.src_in_s * 100)))
        if sig not in aud_by_sig:
            aud_by_sig[sig] = a

    consumed_audio_ids: set[str] = set()
    plan_clips: list[dict[str, Any]] = []

    # Video & still clips ordered by track then timeline start
    v_clips = sorted(ir.video_clips(), key=lambda c: (c.track_index, c.tl_in_f))
    for c in v_clips:
        sig = (config.local_path(c.path).lower(), c.tl_in_f, c.tl_out_f, int(round(c.src_in_s * 100)))
        linked_a = aud_by_sig.get(sig) if c.kind == "video" and c.enabled else None
        with_audio = False
        audio_track_idx = c.track_index
        if linked_a and linked_a.id not in consumed_audio_ids:
            consumed_audio_ids.add(linked_a.id)
            with_audio = True
            audio_track_idx = linked_a.track_index

        tr = c.transform or Transform()
        pos_x = None
        pos_y = None
        if abs(tr.center_x) > 1e-4:
            scale_x = (c.src_width / max(ir.width, 1)) if c.src_width > 0 else 1.0
            pos_x = max(0.0, min(1.0, 0.5 + tr.center_x * scale_x))
        if abs(tr.center_y) > 1e-4:
            scale_y = (c.src_height / max(ir.height, 1)) if c.src_height > 0 else 1.0
            pos_y = max(0.0, min(1.0, 0.5 + tr.center_y * scale_y))

        entry: dict[str, Any] = {
            "kind": c.kind,
            "name": c.name,
            "path": config.nle_path(c.path),
            "track_index": c.track_index,
            "tl_in_s": round(c.tl_in_f / F, 4),
            "tl_out_s": round(c.tl_out_f / F, 4),
            "src_in_s": round(c.src_in_s, 4),
            "src_out_s": round(c.src_out_s, 4),
            "enabled": c.enabled,
            "with_audio": with_audio,
            "audio_track_index": audio_track_idx,
            "scale_pct": round(tr.scale_pct, 2),
            "rotation_deg": round(tr.rotation_deg, 2),
            "opacity_pct": round(tr.opacity_pct, 2),
        }
        if pos_x is not None:
            entry["position_x"] = round(pos_x, 4)
        if pos_y is not None:
            entry["position_y"] = round(pos_y, 4)
        plan_clips.append(entry)

    # Standalone audio clips (music, SFX, narration, J/L-cut split audio, adjusted gain/ducking)
    a_clips = sorted(
        (c for c in ir.audio_clips() if c.id not in consumed_audio_ids),
        key=lambda c: (c.track_index, c.tl_in_f),
    )
    for a in a_clips:
        entry = {
            "kind": "audio",
            "name": a.name,
            "path": config.nle_path(a.path),
            "track_index": a.track_index,
            "tl_in_s": round(a.tl_in_f / F, 4),
            "tl_out_s": round(a.tl_out_f / F, 4),
            "src_in_s": round(a.src_in_s, 4),
            "src_out_s": round(a.src_out_s, 4),
            "enabled": a.enabled,
            "gain_db": round(a.audio.gain_db, 2),
        }
        if a.audio.keyframes:
            entry["volume_keyframes"] = [
                {"time_s": round(kf.time_s, 4), "db": round(kf.db, 2)} for kf in a.audio.keyframes
            ]
        plan_clips.append(entry)

    markers = [
        {"at_s": round(float(m.at_s), 4), "name": m.name, "comment": m.comment}
        for m in ir.markers
    ]

    return {
        "name": ir.name,
        "target": target,
        "clear_existing": clear_existing,
        "clips": plan_clips,
        "markers": markers,
    }


_STANDARD_RATES: tuple[tuple[str, float], ...] = (
    ("24000/1001", 24000 / 1001),
    ("24", 24.0),
    ("25", 25.0),
    ("30000/1001", 30000 / 1001),
    ("30", 30.0),
    ("50", 50.0),
    ("60000/1001", 60000 / 1001),
    ("60", 60.0),
)


def _infer_fps_from_clips(clips: list[dict[str, Any]]) -> str | None:
    """Infer exact standard sequence FPS from cut timestamps when Premiere omits timebase."""
    pts: list[float] = []
    for c in clips:
        for k in ("tl_in_s", "tl_out_s"):
            v = c.get(k)
            if v is not None and float(v) > 0.01:
                pts.append(float(v))
    if len(pts) < 2:
        return None
    best_rate: str | None = None
    best_score = (-1.0, 1e9)
    for label, rate in _STANDARD_RATES:
        errs = [abs(t * rate - round(t * rate)) for t in pts]
        on_grid = sum(1 for e in errs if e < 0.015) / len(errs)
        mean_err = sum(errs) / len(errs)
        # Prefer highest fraction of exact frame hits, breaking ties by lowest mean error (and preferring lower base rate over 2x harmonic when tied)
        if on_grid > best_score[0] + 0.02 or (abs(on_grid - best_score[0]) <= 0.02 and mean_err < best_score[1] - 0.001):
            best_score = (on_grid, mean_err)
            best_rate = label
    return best_rate if best_score[0] >= 0.9 else None


def uxp_timeline_to_ir(data: dict[str, Any]) -> TimelineIR:
    """Convert a live Premiere `bridge.readTimeline()` snapshot directly into a TimelineIR (zero XML)."""
    raw_fps = data.get("fps")
    raw_clips = data.get("clips") or []
    meta: dict[str, Any] = {}
    if raw_fps is not None and float(raw_fps) > 0:
        fps = _fps_str(float(raw_fps))
    else:
        inferred = _infer_fps_from_clips(raw_clips)
        if inferred:
            fps = inferred
            meta["fps_inferred"] = True
        else:
            fps = "24000/1001"
            meta["fps_inferred"] = True
            meta["fps_warning"] = "Premiere não informou o FPS da sequência e não houve cortes suficientes para inferir; assumido 23.976 fps."
    F = float(Fraction(fps))
    clips: list[TimelineClip] = []

    for idx, c in enumerate(raw_clips):
        kind = "audio" if c.get("kind") == "audio" else "video"
        raw_path = str(c.get("path") or "")
        clip_meta: dict[str, Any] = {}
        is_adj = bool(c.get("is_adjustment_layer"))
        if is_adj:
            clip_meta["adjustment_layer"] = True
        if c.get("is_nested"):
            clip_meta["nested"] = True
        # Synthetic items (adjustment layers, titles, nests) report an internal id such as "1112293707", not a file
        if is_adj or not re.search(r"[\\/]", raw_path):
            raw_path = ""
        if kind == "video" and (is_adj or PurePosixPath(raw_path.lower()).suffix in config.STILL_EXT):
            kind = "still"
        local_p = config.local_path(raw_path) if raw_path else ""
        tl_in_f = max(0, int(round(float(c.get("tl_in_s") or 0.0) * F)))
        tl_out_f = max(tl_in_f + 1, int(round(float(c.get("tl_out_s") or 0.0) * F)))
        src_in_s = max(0.0, float(c.get("src_in_s") or 0.0))
        src_out_s = max(src_in_s, float(c.get("src_out_s") or (src_in_s + (tl_out_f - tl_in_f) / F)))

        clips.append(TimelineClip(
            id=f"uxp-{kind[0]}-{idx + 1}",
            name=str(c.get("name") or f"clip-{idx + 1}"),
            path=local_p,
            nle_path=raw_path or local_p,
            kind=kind,
            track_index=max(1, int(c.get("track_index") or 1)),
            tl_in_f=tl_in_f,
            tl_out_f=tl_out_f,
            src_in_s=round(src_in_s, 4),
            src_out_s=round(src_out_s, 4),
            enabled=bool(c.get("enabled", True)),
            speed=float(c.get("speed") or 1.0),
            transform=Transform(),
            audio=AudioSettings(),
            meta=clip_meta,
        ))

    markers = [
        Marker(
            at_s=round(float(m.get("start_s") or 0.0), 4),
            name=str(m.get("name") or ""),
            comment=str(m.get("comment") or ""),
        )
        for m in (data.get("markers") or [])
    ]

    return TimelineIR(
        name=str(data.get("sequence") or "Sequência"),
        width=int(data.get("width") or 1920),
        height=int(data.get("height") or 1080),
        fps=fps,
        clips=clips,
        markers=markers,
        metadata=meta,
    )
