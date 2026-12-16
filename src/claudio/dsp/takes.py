"""claudio.dsp.takes — dialogue take ranking, b-roll windowing, face-aware reframe, and beat-fitted edit builder.

Key improvements over v1:
  - face_aware_reframe() checks OpenCV face detection FIRST (falling back to Laplacian sharpness),
    preventing crops from chasing high-contrast backgrounds instead of the speaker's face.
  - fit_edit() emits a canonical TimelineIR (not a loose untyped dict) ready for UXP or FCP7 XML.
"""
from __future__ import annotations

import difflib
import math
import re
from fractions import Fraction
from typing import Any

import numpy as np
from PIL import Image

from claudio import config
from claudio.dsp.music import music_map
from claudio.dsp.stereo import analyze_channel_layout
from claudio.media.probe import MediaInfo, probe_media
from claudio.media.store import JobStore, normalize_pt
from claudio.timeline.ir import (
    ASPECTS,
    DEFAULT_RESOLUTIONS,
    AudioSettings,
    Reframe,
    TimelineClip,
    TimelineIR,
    Transition,
    populate_clip_from_media,
)

CRITICISM_RE = re.compile(
    r"\b(errei|gaguejei|desculpa|desculpe|perd[ãa]o|vou de novo|vamos de novo|de novo|corta|pera[íi]|horr[íi]vel|ficou ruim)\b",
    re.I,
)
PACE_BEATS = {"calm": 4.0, "medium": 2.0, "fast": 1.0, "hype": 0.5}


# ───────────────────────────── Dialogue Takes ─────────────────────────────

def takes_report(words: list[dict[str, Any]], pause_gap: float = 0.7, prefer: str = "last") -> dict[str, Any]:
    """Group repeated attempts of the same line and rank them (criticized takes penalized; last full take wins)."""
    if not words:
        return {"groups": [], "total_utterances": 0}

    utts: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    for i, w in enumerate(words):
        cur.append(w)
        is_end = i == len(words) - 1 or (words[i + 1]["s"] - w["e"] >= pause_gap)
        if is_end and cur:
            text = " ".join(x["w"] for x in cur)
            utts.append({
                "s": round(cur[0]["s"], 3),
                "e": round(cur[-1]["e"], 3),
                "text": text,
                "norm": normalize_pt(text),
                "n_words": len(cur),
                "avg_prob": round(float(np.mean([x.get("p", 1.0) for x in cur])), 3),
                "criticized": bool(CRITICISM_RE.search(text)),
            })
            cur = []

    groups: list[list[dict[str, Any]]] = []
    for u in utts:
        if u["n_words"] < 2:
            continue
        placed = False
        for g in groups:
            ref = g[0]["norm"]
            sim = difflib.SequenceMatcher(None, ref[:80], u["norm"][:80]).ratio()
            prefix_match = ref.split()[:3] == u["norm"].split()[:3] and len(ref.split()) >= 3
            if sim >= 0.52 or prefix_match:
                g.append(u)
                placed = True
                break
        if not placed:
            groups.append([u])

    out_groups = []
    for gi, g in enumerate(groups, 1):
        max_w = max(u["n_words"] for u in g)
        ranked = []
        for idx, u in enumerate(g):
            completeness = u["n_words"] / max(max_w, 1)
            pos_bonus = (idx / max(len(g) - 1, 1)) * 0.25 if prefer == "last" else 0.0
            pen = -1.0 if u["criticized"] else 0.0
            score = round(completeness * 0.6 + u["avg_prob"] * 0.25 + pos_bonus + pen, 3)
            ranked.append({**u, "take": idx + 1, "score": score})
        ranked.sort(key=lambda x: -x["score"])
        out_groups.append({
            "group": gi,
            "attempts": len(ranked),
            "winner": ranked[0],
            "alternates": ranked[1:],
        })
    return {"groups": out_groups, "total_utterances": len(utts)}


# ───────────────────────────── B-roll Windows ─────────────────────────────

def broll_windows(q_matrix: np.ndarray, cuts_sec: list[float], min_len: float = 1.5) -> dict[str, Any]:
    """Score usable steady/sharp/well-exposed b-roll windows from picture quality array q.npy."""
    if len(q_matrix) < 2:
        return {"windows": [], "rejected": []}
    ts = q_matrix[:, 0]
    sharp = q_matrix[:, 1]
    luma = q_matrix[:, 2]
    blown = q_matrix[:, 3]
    crushed = q_matrix[:, 4]
    dx = q_matrix[:, 5]
    dy = q_matrix[:, 6]
    p90 = float(np.percentile(sharp, 90)) + 1e-6
    rel_sharp = sharp / p90
    motion = np.hypot(dx, dy)

    bounds = [float(ts[0])] + sorted(c for c in cuts_sec if ts[0] < c < ts[-1]) + [float(ts[-1])]
    windows, rejected = [], []
    for a, b in zip(bounds, bounds[1:]):
        if b - a < min_len:
            continue
        m = (ts >= a) & (ts <= b)
        if m.sum() < 2:
            continue
        sh = float(np.median(rel_sharp[m]))
        mot_med = float(np.median(motion[m]))
        shake = float(np.std(motion[m]))
        bl = float(np.mean(blown[m]))
        cr = float(np.mean(crushed[m]))
        cam = "static" if mot_med < 1.5 else ("pan" if np.mean(np.abs(dx[m])) > 1.5 * np.mean(np.abs(dy[m])) else "move")
        reasons = []
        if sh < 0.35:
            reasons.append("soft")
        if shake > 6.5:
            reasons.append("shaky")
        if bl > 0.25:
            reasons.append("blown")
        if cr > 0.35 and float(np.mean(luma[m])) < 35:
            reasons.append("dark")
        entry = {
            "s": round(a, 2), "e": round(b, 2), "len": round(b - a, 2),
            "camera": cam, "sharpness": round(sh, 2), "shake": round(shake, 2),
            "score": round(max(0.0, sh * 0.6 + (1.0 - min(shake / 8.0, 1.0)) * 0.4 - bl * 0.5), 3),
        }
        if reasons:
            rejected.append({**entry, "reasons": reasons})
        else:
            windows.append(entry)
    windows.sort(key=lambda w: -w["score"])
    return {"windows": windows, "rejected": rejected}


# ───────────────────────────── Face-Aware Reframe ─────────────────────────────

def face_aware_reframe(frames: list[Image.Image]) -> Reframe:
    """Compute intuitive subject center (subject_x, subject_y) prioritizing faces, then sharpness."""
    if not frames:
        return Reframe(subject_x=0.5, subject_y=0.5)

    # 1. Try OpenCV Haar/YuNet face detection if opencv is installed
    try:
        import cv2  # type: ignore

        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        clf = cv2.CascadeClassifier(cascade_path)
        fxs, fys = [], []
        for im in frames:
            gray = cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2GRAY)
            faces = clf.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=4, minSize=(24, 24))
            if len(faces):
                # Largest face wins
                x, y, w, h = max(faces, key=lambda r: r[2] * r[3])
                fxs.append((x + w / 2.0) / gray.shape[1])
                fys.append((y + h / 2.0) / gray.shape[0])
        if fxs:
            return Reframe(subject_x=round(float(np.median(fxs)), 3), subject_y=round(float(np.median(fys)), 3))
    except Exception:
        pass

    # 2. Fallback: sharpness center-of-mass (shallow DOF)
    xs, ys = [], []
    for im in frames:
        g = np.asarray(im.convert("L"), np.float32)
        if g.shape[0] < 4 or g.shape[1] < 4:
            continue
        lap = np.abs(-4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:])
        lap = np.where(lap > np.percentile(lap, 90), lap, 0.0)
        tot = float(lap.sum())
        if tot <= 0:
            continue
        yy, xx = np.mgrid[0 : lap.shape[0], 0 : lap.shape[1]]
        xs.append(float((xx * lap).sum() / tot / lap.shape[1]))
        ys.append(float((yy * lap).sum() / tot / lap.shape[0]))
    return Reframe(
        subject_x=round(float(np.median(xs)), 3) if xs else 0.5,
        subject_y=round(float(np.median(ys)), 3) if ys else 0.5,
    )


# ───────────────────────────── Fit Edit Spec → TimelineIR ─────────────────────────────

def _build_grid(edit: dict[str, Any], m: dict[str, Any] | None, fps: float) -> list[int] | None:
    if not m or edit.get("cut_on", "beat") == "none":
        return None
    mu = edit["music"]
    ms = float(mu["start"])
    me = float(mu.get("end") or (m["start"] + m["duration"]))
    src = m["beats"]
    if edit.get("cut_on") in ("downbeat", "bar") and src:
        k0 = int(np.argmin([abs(b - ms) for b in src]))
        src = src[k0 % 4 :: 4]
    pts = [b - ms for b in src if ms - 1e-3 <= b <= me + 1e-3]
    if edit.get("cut_on") == "half":
        pts = sorted(pts + [(a + b) / 2.0 for a, b in zip(pts, pts[1:])])
    return sorted({int(round(p * fps)) for p in pts} | {0})


def fit_edit_to_ir(edit: dict[str, Any], store: JobStore | None = None) -> tuple[TimelineIR, list[str]]:
    """Turn a high-level edit spec into a validated canonical TimelineIR (V1 spine, V2+ overlays/stills, A1/music)."""
    aspect = edit.get("aspect", "9:16")
    if aspect not in ASPECTS:
        raise ValueError(f"aspect inválido: {aspect} (use {list(ASPECTS)})")
    W, H = tuple(edit.get("resolution") or DEFAULT_RESOLUTIONS[aspect])

    def get_info(path: str) -> MediaInfo:
        lp = config.local_path(path)
        if store:
            rec = store.get_clip_by_path(lp)
            if rec:
                return rec["info"]
        return probe_media(lp)

    shots_spec = edit.get("shots") or []
    if not shots_spec:
        raise ValueError("edit.shots está vazio")

    first_info = get_info(shots_spec[0]["path"])
    fps_s = str(edit.get("fps") or first_info.fps or "24000/1001")
    fps_fr = Fraction(fps_s)
    F = float(fps_fr)

    m = None
    mu = edit.get("music")
    if mu and mu.get("path"):
        m = music_map(mu["path"])
        if "start" not in mu:
            mu = {**mu, "start": (m["downbeats"] or [0.0])[0]}
    grid = _build_grid({**edit, "music": mu}, m, F) if mu else None
    beat_f = (m["beat_sec"] * F) if m else F
    pace = edit.get("pace", "medium")

    clips: list[TimelineClip] = []
    transitions: list[Transition] = []
    warns: list[str] = []
    t = 0
    amb_db = float(edit.get("ambient_db", -16.0))
    prev_audio_end: dict[int, int] = {}

    for i, sh in enumerate(shots_spec, 1):
        info = get_info(sh["path"])
        s_in = float(sh.get("in", 0.0))
        s_out = float(sh.get("out", info.duration))
        avail = max(1, int(math.floor((s_out - s_in) * F + 0.02)))
        audio_role = sh.get("audio", "dialogue")
        keep = bool(sh.get("keep", audio_role == "dialogue"))

        if keep:
            length = avail
            if grid:
                nxt = [g for g in grid if g >= t + length]
                room = int((info.duration - s_out) * F)
                if nxt and nxt[0] - (t + length) <= min(beat_f, room):
                    length = nxt[0] - t
        else:
            if "len" in sh:
                desired = round(float(sh["len"]) * F)
            else:
                beats = float(sh.get("beats", PACE_BEATS.get(pace, 2.0)))
                desired = beats * beat_f
            min_len = int(0.4 * F)
            if grid:
                fits = [g for g in grid if min_len <= g - t <= avail]
                length = (min(fits, key=lambda g: abs(g - t - desired)) - t) if fits else min(avail, max(1, int(round(desired))))
            else:
                length = min(avail, max(1, int(round(desired))))

        max_avail = max(1, int(info.duration * F) - int(s_in * F)) if not info.is_still else length
        length = max(1, min(length, max_avail))
        extra = (s_out - s_in) - length / F
        anchor = sh.get("anchor", "center")
        src_in = s_in if (keep or anchor == "start" or extra <= 0) else (s_out - length / F if anchor == "end" else s_in + extra / 2.0)
        src_out = src_in + length / F

        rf = Reframe(
            subject_x=float(sh.get("subject_x", sh.get("reframe_x", 0.5))),
            subject_y=float(sh.get("subject_y", sh.get("reframe_y", 0.5))),
            zoom=float(sh.get("zoom", 1.0)),
        )
        grp = f"shot-{i}" if (audio_role != "mute" and info.audio_channels > 0) else None
        vc = populate_clip_from_media(
            TimelineClip(
                id=f"v1-{i}",
                name=sh.get("label") or info.name,
                path=info.path,
                kind="still" if info.is_still else "video",
                track_index=1,
                tl_in_f=t,
                tl_out_f=t + length,
                src_in_s=round(src_in, 4),
                src_out_s=round(src_out, 4),
                fit_mode=sh.get("fit_mode", "cover"),
                reframe=rf,
                speed=float(sh.get("speed", 1.0)),
                linked_group=grp,
            ),
            info, W, H,
        )
        clips.append(vc)

        if audio_role != "mute" and info.audio_channels > 0:
            try:
                st_kind = analyze_channel_layout(info.path, src_in, src_out)["kind"]
            except Exception:
                st_kind = "stereo"
            layout = "stereo" if st_kind in ("stereo", "silent") and info.audio_channels >= 2 else "dual_mono"
            a_track = 1 if layout == "stereo" else 2
            gain_db = float(sh["gain_db"]) if sh.get("gain_db") is not None else (0.0 if audio_role == "dialogue" else amb_db)
            if prev_audio_end.get(a_track) == t:
                transitions.append(Transition(kind="crossfade_3db", track_kind="audio", track_index=a_track, at_frame=t, duration_frames=2))
            prev_audio_end[a_track] = t + length
            clips.append(TimelineClip(
                id=f"a{a_track}-{i}",
                name=sh.get("label") or info.name,
                path=info.path,
                nle_path=info.nle_path,
                clip_id=info.clip_id,
                kind="audio",
                track_index=a_track,
                tl_in_f=t,
                tl_out_f=t + length,
                src_in_s=round(src_in, 4),
                src_out_s=round(src_out, 4),
                src_fps=info.fps,
                src_duration_s=info.duration,
                audio_channels=info.audio_channels,
                audio_rate=info.audio_rate or 48000,
                audio=AudioSettings(role=audio_role, gain_db=gain_db, layout=layout),  # type: ignore[arg-type]
                linked_group=grp,
            ))
        t += length

    # V2+ B-roll overlays (with full rotation + reframe resolution!)
    for r_i, run in enumerate(edit.get("overlays", []), 1):
        a = int(round(float(run["from"]) * F))
        b = min(t, int(round(float(run["to"]) * F)))
        layer = int(run.get("layer", 2))
        pos = a
        r_clips = run.get("clips") or []
        for c_i, c in enumerate(r_clips, 1):
            if pos >= b - int(0.25 * F):
                break
            info = get_info(c["path"])
            cin, cout = float(c.get("in", 0.0)), float(c.get("out", info.duration))
            avail = max(1, int(math.floor((cout - cin) * F + 0.02)))
            left = len(r_clips) - c_i + 1
            desired = (b - pos) if c_i == len(r_clips) else int(round((b - pos) / left))
            end = min(pos + desired, pos + avail, b)
            if end - pos < int(0.25 * F):
                warns.append(f"overlay {r_i}.{c_i} curto demais")
                continue
            rf = Reframe(
                subject_x=float(c.get("subject_x", c.get("reframe_x", 0.5))),
                subject_y=float(c.get("subject_y", c.get("reframe_y", 0.5))),
                zoom=float(c.get("zoom", 1.0)),
            )
            ov = populate_clip_from_media(
                TimelineClip(
                    id=f"ov-{r_i}-{c_i}",
                    name=c.get("label") or info.name,
                    path=info.path,
                    kind="still" if info.is_still else "video",
                    track_index=layer,
                    tl_in_f=pos,
                    tl_out_f=end,
                    src_in_s=round(cin, 4),
                    src_out_s=round(cin + (end - pos) / F, 4),
                    fit_mode=c.get("fit_mode", "cover"),
                    reframe=rf,
                ),
                info, W, H,
            )
            clips.append(ov)
            pos = end

    # Stills (logos, photos) — always scaled cleanly via fit_mode!
    for k, st in enumerate(edit.get("stills", []), 1):
        info = get_info(st["path"])
        a = int(round(float(st.get("from", 0.0)) * F))
        b = min(t, int(round(float(st.get("to", t / F)) * F)))
        if b <= a:
            continue
        sc = populate_clip_from_media(
            TimelineClip(
                id=f"still-{k}",
                name=st.get("label") or info.name,
                path=info.path,
                kind="still",
                track_index=int(st.get("layer", 5)),
                tl_in_f=a,
                tl_out_f=b,
                fit_mode=st.get("fit_mode", "contain"),
                reframe=Reframe(
                    subject_x=float(st.get("subject_x", 0.5)),
                    subject_y=float(st.get("subject_y", 0.5)),
                    zoom=float(st.get("zoom", 1.0)),
                ),
            ),
            info, W, H,
        )
        clips.append(sc)

    # Music bed on next free audio track
    if mu and mu.get("path") and t > 0:
        minfo = get_info(mu["path"])
        m_track = max((c.track_index for c in clips if c.kind == "audio"), default=0) + 1
        ms = float(mu.get("start", 0.0))
        clips.append(TimelineClip(
            id="music-1",
            name=minfo.name,
            path=minfo.path,
            nle_path=minfo.nle_path,
            clip_id=minfo.clip_id,
            kind="audio",
            track_index=m_track,
            tl_in_f=0,
            tl_out_f=t,
            src_in_s=round(ms, 4),
            src_out_s=round(ms + t / F, 4),
            src_duration_s=minfo.duration,
            audio_channels=minfo.audio_channels or 2,
            audio_rate=minfo.audio_rate or 48000,
            audio=AudioSettings(role="music", gain_db=float(mu.get("gain_db", -14.0)), layout="stereo"),
            label_color="Caribbean",
        ))

    ir = TimelineIR(
        name=str(edit.get("name") or "Cláudio — montagem"),
        fps=f"{fps_fr.numerator}/{fps_fr.denominator}",
        width=W,
        height=H,
        clips=clips,
        transitions=transitions,
        metadata={"aspect": aspect, "bpm": m["bpm"] if m else None},
    )
    return ir, warns
