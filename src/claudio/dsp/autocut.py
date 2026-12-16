"""claudio.dsp.autocut — deterministic multicam cutting by active microphone on TimelineIR.

Input: a synced TimelineIR (from premiere_sync_multicam or exported from Premiere)
  - cameras: {"V1": ["Ana"], "V2": ["Robson"], "V3": []} (empty or >1 names = wide / two-shot)
  - mics:    {"Ana": "A3", "Robson": "A5"}
Output: a NEW TimelineIR with the switched cut on a new top video track, the original camera tracks
kept below disabled (so alternates are one click away), and all audio tracks untouched.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import numpy as np

from claudio import config
from claudio.timeline.ir import TimelineClip, TimelineIR

HOP = 0.1  # activity resolution (seconds)


def _channel_db(path: str, channel: int = 1) -> np.ndarray:
    lp = config.local_path(path)
    key = hashlib.blake2b(f"{lp}:{channel}".encode(), digest_size=8).hexdigest()
    cdir = config.cache_dir() / "autocut"
    cdir.mkdir(parents=True, exist_ok=True)
    cache = cdir / f"{key}.npy"
    if cache.is_file():
        return np.load(cache)
    raw = config.run_cmd([
        "ffmpeg", "-v", "error", "-i", lp, "-vn", "-map", "0:a:0",
        "-af", f"pan=mono|c0=c{max(channel - 1, 0)}", "-ar", "8000", "-f", "s16le", "-",
    ]).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    hop = int(8000 * HOP)
    n = len(x) // hop
    if n:
        db = (10.0 * np.log10((x[: n * hop].reshape(n, hop) ** 2).mean(1) + 1e-10)).astype(np.float32)
    else:
        db = np.zeros(0, np.float32)
    np.save(cache, db)
    return db


def _runs(x: np.ndarray, value: bool, shorter_than: int) -> np.ndarray:
    x = x.copy()
    n = len(x)
    i = 0
    while i < n:
        j = i
        while j < n and x[j] == x[i]:
            j += 1
        inner = (i > 0 and j < n) if not value else True
        if bool(x[i]) == value and (j - i) < shorter_than and inner:
            x[i:j] = not value
        i = j
    return x


def activity_from_ir(ir: TimelineIR, mics: dict[str, str]) -> dict[str, np.ndarray]:
    """Compute per-speaker dB array on the timeline clock from the specified audio tracks (A1..An)."""
    dur = ir.duration_s
    T = int(np.ceil(dur / HOP)) + 1
    F = ir.fps_float
    out: dict[str, np.ndarray] = {}
    for spk, tr_label in mics.items():
        tr_idx = int(tr_label.upper().lstrip("A"))
        arr = np.full(T, -100.0, np.float32)
        for c in ir.audio_clips():
            if not c.enabled or c.track_index != tr_idx or not c.path:
                continue
            ch = c.audio.channel_override or 1
            db = _channel_db(c.path, ch)
            tl_in = c.tl_in_f / F
            tl_out = c.tl_out_f / F
            s0 = int(round(tl_in / HOP))
            n = int(round((tl_out - tl_in) / HOP))
            k0 = int(round(c.src_in_s / HOP))
            seg = db[k0 : k0 + n]
            gain_db = float(c.audio.gain_db or 0.0)
            end = min(T, s0 + len(seg))
            if end > s0 and len(seg):
                arr[s0:end] = np.maximum(arr[s0:end], seg[: end - s0] + gain_db)
        out[spk] = arr
    return out


def who_speaks(
    act: dict[str, np.ndarray],
    *,
    margin_db: float = 6.0,
    over_floor_db: float = 14.0,
    hang: float = 0.6,
    min_turn: float = 0.5,
) -> tuple[list[str], np.ndarray]:
    names = list(act)
    A = np.stack([act[n] for n in names])
    floor = np.percentile(A, 15, axis=1, keepdims=True)
    loud = A > floor + over_floor_db
    best = A.max(0, keepdims=True)
    talk = loud & (A >= best - margin_db)
    h, m = max(1, int(hang / HOP)), max(1, int(min_turn / HOP))
    for k in range(len(names)):
        talk[k] = _runs(_runs(talk[k], False, h), True, m)
    return names, talk


def plan_shots(
    names: list[str],
    talk: np.ndarray,
    cameras: dict[str, list[str]],
    dur: float,
    *,
    min_hold: float = 2.0,
    idle_wide: float = 2.5,
    max_hold: float = 12.0,
    cutaway: float = 2.5,
    lead: float = 0.15,
) -> list[tuple[float, float, str, str]]:
    """Return [(start_s, end_s, cam_track_label, reason)] respecting min_hold, crosstalk wide, and monologue cutaways."""
    single: dict[str, str] = {}
    wide = [c for c, ppl in cameras.items() if not ppl or len(ppl) > 1]
    for c, ppl in cameras.items():
        if len(ppl) == 1:
            single.setdefault(ppl[0], c)

    def cam_for(p: str) -> str:
        return single.get(p) or next((c for c in wide if p in cameras[c]), None) or (wide[0] if wide else next(iter(cameras)))

    T = talk.shape[1]
    want: list[tuple[str, str | None]] = []
    for t in range(T):
        on = [names[k] for k in range(len(names)) if talk[k, t]]
        if len(on) > 1:
            want.append(("wide", None))
        elif on:
            want.append(("person", on[0]))
        else:
            want.append(("idle", None))

    first = next((cam_for(w[1]) for w in want if w[0] == "person" and w[1]), wide[0] if wide else next(iter(cameras)))
    shots: list[tuple[float, float, str, str]] = []
    cur, why, since, idle, run_p, run_t = first, "início", 0, 0, None, 0
    hold = int(min_hold / HOP)

    for t in range(T):
        kind, p = want[t]
        idle = idle + 1 if kind == "idle" else 0
        if kind == "person":
            run_t = run_t + 1 if p == run_p else 1
            run_p = p
        target, reason = cur, None
        if kind == "person" and p and cam_for(p) != cur and (cur not in wide or run_t >= 2):
            target, reason = cam_for(p), f"fala: {p}"
        elif kind == "wide" and wide and cur not in wide:
            target, reason = wide[0], "falam juntos"
        elif kind == "idle" and idle * HOP >= idle_wide and wide and cur not in wide:
            target, reason = wide[0], "pausa"
        elif kind == "person" and p and run_t * HOP >= max_hold and t - since >= hold:
            alt = wide[0] if wide else next((single[n] for n in names if n != p and n in single), None)
            if alt and alt != cur:
                target, reason, run_t = alt, f"respiro no monólogo de {p}", 0

        if target != cur and t - since >= hold:
            at = max(since + hold, t - int(lead / HOP)) if (reason and reason.startswith("fala")) else t
            shots.append((since * HOP, at * HOP, cur, why))
            cur, why, since = target, reason or "", at
            if reason and reason.startswith("respiro") and p:
                back = min(T, at + int(cutaway / HOP))
                shots.append((at * HOP, back * HOP, cur, why))
                cur, why, since = cam_for(p), f"fala: {p}", back

    shots.append((since * HOP, dur, cur, why))
    out: list[tuple[float, float, str, str]] = []
    for a, b, c, w in shots:
        a, b = round(min(a, dur), 3), round(min(b, dur), 3)
        if b - a <= 1e-3:
            continue
        if out and out[-1][2] == c:
            out[-1] = (out[-1][0], b, c, out[-1][3])
        else:
            out.append((a, b, c, w))
    return out


def apply_autocut(
    ir: TimelineIR,
    cameras: dict[str, list[str]],
    mics: dict[str, str],
    *,
    activity_override: dict[str, np.ndarray] | None = None,
    min_hold: float = 2.0,
    max_hold: float = 12.0,
    margin_db: float = 6.0,
    name: str | None = None,
) -> tuple[TimelineIR, dict[str, Any]]:
    """Build a new TimelineIR with the active-speaker cut on a new top video track."""
    vtracks = {f"V{c.track_index}" for c in ir.video_clips()}
    atracks = {f"A{c.track_index}" for c in ir.audio_clips()}
    cams_norm = {k.upper(): list(v or []) for k, v in cameras.items()}
    mics_norm = {k: v.upper() for k, v in mics.items()}

    missing = [c for c in cams_norm if c not in vtracks] + (
        [] if activity_override is not None else [t for t in mics_norm.values() if t not in atracks]
    )
    if missing:
        raise ValueError(
            f"Trilhas ausentes na sequência: {', '.join(missing)} "
            f"(vídeo={sorted(vtracks)}, áudio={sorted(atracks)})"
        )

    dur = ir.duration_s
    F = ir.fps_float
    act = activity_override if activity_override is not None else activity_from_ir(ir, mics_norm)
    names, talk = who_speaks(act, margin_db=margin_db)
    shots = plan_shots(names, talk, cams_norm, dur, min_hold=min_hold, max_hold=max_hold)

    top_track = max((c.track_index for c in ir.video_clips()), default=0) + 1
    new_clips: list[TimelineClip] = []
    # Keep original video tracks disabled below so alternate angles remain one click away
    for c in ir.clips:
        if c.kind in ("video", "still"):
            new_clips.append(c.model_copy(update={"enabled": False}))
        else:
            new_clips.append(c)

    # Slice clips from the chosen camera track onto the new top video track
    cut_idx = 0
    for a, b, cam_label, why in shots:
        cam_tr = int(cam_label.lstrip("V"))
        af = int(round(a * F))
        bf = int(round(b * F))
        for src_clip in sorted((c for c in ir.video_clips() if c.track_index == cam_tr), key=lambda x: x.tl_in_f):
            wa = max(af, src_clip.tl_in_f)
            wb = min(bf, src_clip.tl_out_f)
            if wb - wa <= 0:
                continue
            cut_idx += 1
            dt_in = (wa - src_clip.tl_in_f) / F * src_clip.speed
            dt_dur = (wb - wa) / F * src_clip.speed
            new_clips.append(
                src_clip.model_copy(
                    update={
                        "id": f"autocut_{cut_idx}",
                        "track_index": top_track,
                        "tl_in_f": wa,
                        "tl_out_f": wb,
                        "src_in_s": round(src_clip.src_in_s + dt_in, 4),
                        "src_out_s": round(src_clip.src_in_s + dt_in + dt_dur, 4),
                        "linked_group": None,  # picture-only cut; synced audio remains intact below
                        "enabled": True,
                        "meta": {**src_clip.meta, "autocut_from": cam_label, "autocut_why": why},
                    }
                )
            )

    new_ir = ir.model_copy(
        update={
            "name": name or f"{ir.name} (corte automático)",
            "clips": new_clips,
        }
    )
    talk_s = {n: round(float(talk[k].sum() * HOP), 1) for k, n in enumerate(names)}
    per_cam: dict[str, float] = {}
    for a, b, c, _ in shots:
        per_cam[c] = round(per_cam.get(c, 0.0) + b - a, 1)
    report = {
        "shots": len(shots),
        "cut_track": f"V{top_track}",
        "seconds_per_camera": per_cam,
        "seconds_talking": talk_s,
        "cut_list": [{"from": round(a, 2), "to": round(b, 2), "camera": c, "why": w} for a, b, c, w in shots[:400]],
    }
    return new_ir, report
