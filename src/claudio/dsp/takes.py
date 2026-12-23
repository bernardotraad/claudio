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
from pathlib import Path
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
    Marker,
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


# ───────────────────────────── B-roll Sub-Window Curation ─────────────────────────────

_VLM_REJECT_TAGS = {"desfocado", "tremido", "preparacao_camera", "descartar"}
_SHOT_SCALES = ("aberto", "medio", "close", "detalhe")


def _classify_motion(dx: np.ndarray, dy: np.ndarray, jerk: np.ndarray) -> str:
    mot = float(np.median(np.hypot(dx, dy)))
    if mot < 1.4 and float(np.percentile(jerk, 85)) < 3.0:
        return "static"
    mx, my = float(np.median(dx)), float(np.median(dy))
    ax, ay = abs(mx), abs(my)
    if ax > 1.5 * max(ay, 0.5) and ax >= 1.4:
        return "pan_r" if mx > 0 else "pan_l"
    if ay > 1.5 * max(ax, 0.5) and ay >= 1.4:
        return "tilt_d" if my > 0 else "tilt_u"
    return "handheld" if float(np.percentile(jerk, 85)) > 4.5 else "move"


def _match_vlm_log(a: float, b: float, vlm_logs: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not vlm_logs:
        return None
    best, best_ov = None, 0.0
    for lg in vlm_logs:
        ov = min(b, float(lg["e"])) - max(a, float(lg["s"]))
        if ov > best_ov:
            best_ov, best = ov, lg
    return best if best_ov > 0.25 else None


def broll_windows(
    q_matrix: np.ndarray,
    cuts_sec: list[float],
    min_len: float = 1.5,
    *,
    vlm_logs: list[dict[str, Any]] | None = None,
    edge_trim_s: float = 0.35,
    abs_sharp_min: float = 12.0,
    max_jerk: float = 6.5,
) -> dict[str, Any]:
    """Curate CLEAN inner b-roll sub-windows by trimming shaky/unfocused heads & tails.

    Fixes v1's whole-clip median blind spot:
      1. Evaluates every sample against BOTH absolute sharpness (catches 100%-blurry clips) and
         subject-weighted relative sharpness (prefers center focus over sharp background).
      2. Measures motion jerk (acceleration spikes) so smooth pans pass while camera lifts,
         footsteps, and whip-pan exits are trimmed off cleanly.
      3. Fuses local VLM curation logs (gemma4:12b) when present: auto-rejects stretches marked
         `desfocado`/`tremido`/`preparacao_camera` or `rating <= 2`, and promotes `rating >= 4` hero shots.
    """
    if len(q_matrix) < 3:
        return {"windows": [], "rejected": []}
    ts = q_matrix[:, 0]
    sharp_global = q_matrix[:, 1]
    sharp_center = q_matrix[:, 8] if q_matrix.shape[1] >= 9 else sharp_global
    sharp = 0.65 * sharp_center + 0.35 * sharp_global
    luma = q_matrix[:, 2]
    blown = q_matrix[:, 3]
    crushed = q_matrix[:, 4]
    dx = q_matrix[:, 5]
    dy = q_matrix[:, 6]

    p90 = float(np.percentile(sharp, 90)) + 1e-6
    rel_sharp = sharp / p90
    # Frame-to-frame motion acceleration (jerk): smooth pan has low jerk; shake/lift has high jerk
    ddx = np.diff(dx, prepend=dx[0])
    ddy = np.diff(dy, prepend=dy[0])
    jerk = np.hypot(ddx, ddy)
    dt = float(np.median(np.diff(ts))) if len(ts) > 1 else 0.25

    # Per-sample cleanliness mask
    sample_sharp_ok = (sharp >= abs_sharp_min) & (rel_sharp >= 0.42)
    sample_steady_ok = jerk <= max_jerk
    sample_exp_ok = (blown <= 0.30) & ~((crushed > 0.40) & (luma < 32.0))
    sample_ok = sample_sharp_ok & sample_steady_ok & sample_exp_ok

    bounds = [float(ts[0])] + sorted(c for c in cuts_sec if ts[0] < c < ts[-1]) + [float(ts[-1])]
    windows: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for scene_a, scene_b in zip(bounds, bounds[1:]):
        if scene_b - scene_a < min_len:
            continue
        idxs = np.where((ts >= scene_a) & (ts <= scene_b))[0]
        if len(idxs) < 3:
            continue

        # Extract contiguous clean inner runs inside this shot (trimming bad head/tail automatically)
        ok_local = sample_ok[idxs]
        # Bridge single-frame hiccups (<= 1 sample) inside an otherwise clean run
        bridged = ok_local.copy()
        for k in range(1, len(bridged) - 1):
            if not bridged[k] and bridged[k - 1] and bridged[k + 1]:
                bridged[k] = True

        runs: list[tuple[int, int]] = []
        i = 0
        while i < len(bridged):
            if bridged[i]:
                j = i
                while j < len(bridged) and bridged[j]:
                    j += 1
                runs.append((i, j - 1))
                i = j
            else:
                i += 1

        had_clean_run = False
        for r0, r1 in runs:
            raw_a, raw_b = float(ts[idxs[r0]]), float(ts[idxs[r1]])
            # Trim safety margin at non-cut transitions where motion/AF settles
            trim_l = edge_trim_s if r0 > 0 else min(0.15, edge_trim_s)
            trim_r = edge_trim_s if r1 < len(idxs) - 1 else min(0.15, edge_trim_s)
            a, b = raw_a + trim_l, raw_b - trim_r
            if b - a < min_len:
                continue
            had_clean_run = True
            sub = (ts >= a) & (ts <= b)
            if sub.sum() < 2:
                continue
            sh_rel = float(np.median(rel_sharp[sub]))
            sh_abs = float(np.median(sharp[sub]))
            jk_p85 = float(np.percentile(jerk[sub], 85))
            bl = float(np.mean(blown[sub]))
            cam = _classify_motion(dx[sub], dy[sub], jerk[sub])

            vlm = _match_vlm_log(a, b, vlm_logs)
            vlm_tags = set(vlm.get("tags") or []) if vlm else set()
            vlm_rating = vlm.get("rating") if vlm else None
            shot_scale = next((sc for sc in _SHOT_SCALES if sc in vlm_tags), None)

            reasons: list[str] = []
            if vlm_tags & _VLM_REJECT_TAGS:
                reasons.append("vlm:" + ",".join(sorted(vlm_tags & _VLM_REJECT_TAGS)))
            if vlm_rating is not None and int(vlm_rating) <= 2:
                reasons.append(f"vlm_nota_{vlm_rating}")

            dsp_score = max(0.0, sh_rel * 0.55 + (1.0 - min(jk_p85 / max_jerk, 1.0)) * 0.45 - bl * 0.4)
            vlm_bonus = ((int(vlm_rating) - 3) * 0.15) if vlm_rating is not None else 0.0
            entry: dict[str, Any] = {
                "s": round(a, 2),
                "e": round(b, 2),
                "len": round(b - a, 2),
                "camera": cam,
                "sharpness": round(sh_rel, 2),
                "sharp_abs": round(sh_abs, 1),
                "jerk": round(jk_p85, 2),
                "score": round(max(0.0, dsp_score + vlm_bonus), 3),
                "trimmed_edges": bool(r0 > 0 or r1 < len(idxs) - 1),
            }
            if shot_scale:
                entry["shot_scale"] = shot_scale
            if vlm_rating is not None:
                entry["vlm_rating"] = int(vlm_rating)
                entry["hero"] = int(vlm_rating) >= 4
            if vlm and vlm.get("text"):
                entry["description"] = vlm["text"]

            if reasons:
                rejected.append({**entry, "reasons": reasons})
            else:
                windows.append(entry)

        if not had_clean_run:
            # Explain why the whole scene was rejected
            reasons = []
            if float(np.median(sharp[idxs])) < abs_sharp_min or float(np.median(rel_sharp[idxs])) < 0.42:
                reasons.append("soft")
            if float(np.percentile(jerk[idxs], 85)) > max_jerk:
                reasons.append("shaky")
            if float(np.mean(blown[idxs])) > 0.30:
                reasons.append("blown")
            if float(np.mean(crushed[idxs])) > 0.40 and float(np.mean(luma[idxs])) < 32.0:
                reasons.append("dark")
            rejected.append({
                "s": round(scene_a, 2),
                "e": round(scene_b, 2),
                "len": round(scene_b - scene_a, 2),
                "camera": _classify_motion(dx[idxs], dy[idxs], jerk[idxs]),
                "sharpness": round(float(np.median(rel_sharp[idxs])), 2),
                "sharp_abs": round(float(np.median(sharp[idxs])), 1),
                "jerk": round(float(np.percentile(jerk[idxs], 85)), 2),
                "reasons": reasons or [f"sem sub-trecho limpo >= {min_len}s (dt={dt:.2f}s)"],
            })

    windows.sort(key=lambda w: (-int(bool(w.get("hero"))), -w["score"]))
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
    markers: list[Marker] = []
    warns: list[str] = []
    t = 0
    amb_db = float(edit.get("ambient_db", -16.0))
    default_rot_h = bool(edit.get("rotate_horizontal", H > W))
    prev_audio_end: dict[int, int] = {}
    alt_items: list[tuple[int, int, dict[str, Any]]] = []

    def _shot_rot_opts(spec: dict[str, Any]) -> tuple[float, bool]:
        if "rotation_deg" in spec and spec["rotation_deg"] is not None:
            return float(spec["rotation_deg"]), False
        if "rotate_horizontal" in spec and spec["rotate_horizontal"] is not None:
            return 0.0, bool(spec["rotate_horizontal"])
        # If caller explicitly reframes horizontally (subject_x != 0.5), crop upright instead of rotating 90°
        sx = spec.get("subject_x", spec.get("reframe_x"))
        if sx is not None and abs(float(sx) - 0.5) > 1e-3:
            return 0.0, False
        return 0.0, default_rot_h

    for i, sh in enumerate(shots_spec, 1):
        info = get_info(sh["path"])
        s_in = float(sh.get("in", 0.0))
        s_out = float(sh.get("out", info.duration))
        speed = float(sh.get("speed", 1.0) or 1.0) if not info.is_still else 1.0
        if speed <= 0:
            raise ValueError(f"shot {i}: speed deve ser maior que 0 (recebi {speed})")
        if info.is_still:
            # A still has no duration of its own: it lasts what the edit asks (len, out-in, or the pace)
            s_in, still_s = 0.0, float(sh.get("len") or (float(sh["out"]) - float(sh.get("in", 0.0)) if "out" in sh else 0.0))
            avail = int(round(still_s * F)) if still_s > 0 else int(round(float(sh.get("beats", PACE_BEATS.get(pace, 2.0))) * beat_f))
            avail = max(1, avail)
            s_out = avail / F
        else:
            avail = max(1, int(math.floor((s_out - s_in) / speed * F + 0.02)))
        audio_role = sh.get("audio", "dialogue")
        keep = bool(sh.get("keep", audio_role == "dialogue"))

        if keep:
            length = avail
            if grid:
                nxt = [g for g in grid if g >= t + length]
                room = int((info.duration - s_out) / speed * F) if not info.is_still else int(beat_f)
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

        max_avail = max(1, int((info.duration - s_in) / speed * F + 0.02)) if not info.is_still else length
        length = max(1, min(length, max_avail))
        used_s = length / F * speed
        extra = (s_out - s_in) - used_s
        anchor = sh.get("anchor", "center")
        src_in = s_in if (keep or anchor == "start" or extra <= 0) else (s_out - used_s if anchor == "end" else s_in + extra / 2.0)
        src_out = src_in + used_s

        rf = Reframe(
            subject_x=float(sh.get("subject_x", sh.get("reframe_x", 0.5))),
            subject_y=float(sh.get("subject_y", sh.get("reframe_y", 0.5))),
            zoom=float(sh.get("zoom", 1.0)),
        )
        # J-cut (audio starts earlier) and L-cut (audio extends past picture cut)
        lead_s = max(0.0, float(sh.get("audio_lead_s", sh.get("j_cut_s", 0.0)) or 0.0))
        tail_s = max(0.0, float(sh.get("audio_tail_s", sh.get("l_cut_s", 0.0)) or 0.0))
        lead_s = min(lead_s, src_in, t / F)
        tail_s = min(tail_s, max(0.0, info.duration - src_out))
        is_split = lead_s > 1e-3 or tail_s > 1e-3
        grp = f"shot-{i}" if (audio_role != "mute" and info.audio_channels > 0 and not is_split and speed == 1.0) else None

        shot_meta = {k: sh[k] for k in ("shot_scale", "camera_motion", "camera", "vlm_rating", "act") if k in sh}
        if "camera" in shot_meta and "camera_motion" not in shot_meta:
            shot_meta["camera_motion"] = shot_meta["camera"]

        shot_rot, shot_rot_h = _shot_rot_opts(sh)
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
                rotation_deg=shot_rot,
                fit_mode=sh.get("fit_mode", "cover"),
                reframe=rf,
                speed=speed,
                linked_group=grp,
                meta=shot_meta,
            ),
            info, W, H,
            rotate_horizontal=shot_rot_h,
        )
        clips.append(vc)

        for alt in (sh.get("alternates") or []):
            alt_items.append((t, t + length, alt))

        if speed != 1.0 and audio_role != "mute" and info.audio_channels > 0:
            warns.append(f"shot {i}: áudio original removido (velocidade {speed * 100:g}%)")
        elif audio_role != "mute" and info.audio_channels > 0:
            try:
                st_kind = analyze_channel_layout(info.path, src_in, src_out)["kind"]
            except Exception:
                st_kind = "stereo"
            layout = "stereo" if st_kind in ("stereo", "silent") and info.audio_channels >= 2 else "dual_mono"
            base_track = 1 if layout == "stereo" else 2
            a_in_f = max(0, t - int(round(lead_s * F)))
            a_out_f = t + length + int(round(tail_s * F))
            a_src_in = max(0.0, src_in - (t - a_in_f) / F)
            a_src_out = min(info.duration, src_out + (a_out_f - (t + length)) / F)
            # Route split J/L-cut audio onto a free audio lane when it overlaps the previous clip
            a_track = base_track
            while prev_audio_end.get(a_track, -1) > a_in_f:
                a_track += 1
            gain_db = float(sh["gain_db"]) if sh.get("gain_db") is not None else (0.0 if audio_role == "dialogue" else amb_db)
            if prev_audio_end.get(a_track) == a_in_f:
                transitions.append(Transition(kind="crossfade_3db", track_kind="audio", track_index=a_track, at_frame=a_in_f, duration_frames=2))
            prev_audio_end[a_track] = a_out_f
            clips.append(TimelineClip(
                id=f"a{a_track}-{i}",
                name=sh.get("label") or info.name,
                path=info.path,
                nle_path=info.nle_path,
                clip_id=info.clip_id,
                kind="audio",
                track_index=a_track,
                tl_in_f=a_in_f,
                tl_out_f=a_out_f,
                src_in_s=round(a_src_in, 4),
                src_out_s=round(a_src_out, 4),
                src_fps=info.fps,
                src_duration_s=info.duration,
                audio_channels=info.audio_channels,
                audio_rate=info.audio_rate or 48000,
                audio=AudioSettings(role=audio_role, gain_db=gain_db, layout=layout),  # type: ignore[arg-type]
                linked_group=grp,
                meta={"j_cut_s": round(lead_s, 3), "l_cut_s": round(tail_s, 3)} if is_split else {},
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
            avail = (b - pos) if info.is_still else max(1, int(math.floor((cout - cin) * F + 0.02)))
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
            ov_rot, ov_rot_h = _shot_rot_opts(c)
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
                    rotation_deg=ov_rot,
                    fit_mode=c.get("fit_mode", "cover"),
                    reframe=rf,
                ),
                info, W, H,
                rotate_horizontal=ov_rot_h,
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

    # Alternates track: disabled alternate takes/angles placed above all video tracks + markers for 1-click A/B
    if alt_items:
        alt_base = max((c.track_index for c in clips if c.kind in ("video", "still")), default=1) + 1
        alt_lanes: list[int] = []
        for a_idx, (at_in, at_out, alt) in enumerate(alt_items, 1):
            ainfo = get_info(alt["path"])
            acin = float(alt.get("in", 0.0))
            acout = float(alt.get("out", ainfo.duration))
            alen = (at_out - at_in) if ainfo.is_still else min(at_out - at_in, max(1, int(math.floor((acout - acin) * F + 0.02))))
            lane = next((li for li, end_f in enumerate(alt_lanes) if end_f <= at_in), None)
            if lane is None:
                lane = len(alt_lanes)
                alt_lanes.append(0)
            alt_lanes[lane] = at_in + alen
            alt_rot, alt_rot_h = _shot_rot_opts(alt)
            ac = populate_clip_from_media(
                TimelineClip(
                    id=f"alt-{a_idx}",
                    name=alt.get("label") or f"ALT: {ainfo.name}",
                    path=ainfo.path,
                    kind="still" if ainfo.is_still else "video",
                    track_index=alt_base + lane,
                    tl_in_f=at_in,
                    tl_out_f=at_in + alen,
                    src_in_s=round(acin, 4),
                    src_out_s=round(acin + alen / F, 4),
                    rotation_deg=alt_rot,
                    fit_mode=alt.get("fit_mode", "cover"),
                    reframe=Reframe(
                        subject_x=float(alt.get("subject_x", 0.5)),
                        subject_y=float(alt.get("subject_y", 0.5)),
                        zoom=float(alt.get("zoom", 1.0)),
                    ),
                    enabled=False,
                    label_color="Mango",
                    meta={"alternate": True, "why": str(alt.get("why") or "opção alternativa")},
                ),
                ainfo, W, H,
                rotate_horizontal=alt_rot_h,
            )
            clips.append(ac)
            markers.append(Marker(
                at_s=round(at_in / F, 3),
                name=f"Alternativa em V{alt_base + lane}",
                comment=f"{ainfo.name}: {alt.get('why') or 'habilite para comparar'}",
                color="cyan",
            ))

    ir = TimelineIR(
        name=str(edit.get("name") or "Cláudio — montagem"),
        fps=f"{fps_fr.numerator}/{fps_fr.denominator}",
        width=W,
        height=H,
        clips=clips,
        transitions=transitions,
        markers=markers,
        metadata={"aspect": aspect, "pace": pace, "bpm": m["bpm"] if m else None},
    )
    return ir, warns


# ───────────────────────────── Snap Cut & Make Selects ─────────────────────────────

def snap_cut(
    path: str | Path,
    at_s: float,
    *,
    store: JobStore | None = None,
    music_path: str | Path | None = None,
    mode: str = "auto",
    window_s: float = 0.4,
) -> dict[str, Any]:
    """Snap a proposed cut timestamp to the nearest beat (when music_path given) or speech pause/word edge."""
    at = max(0.0, float(at_s))
    win = max(0.05, float(window_s))

    if music_path and mode in ("auto", "beat", "downbeat"):
        mm = music_map(music_path)
        pts = mm["downbeats"] if mode == "downbeat" else mm["beats"]
        cands = [float(b) for b in pts if abs(float(b) - at) <= win]
        if cands:
            best = min(cands, key=lambda b: abs(b - at))
            return {
                "requested_s": round(at, 4),
                "snapped_s": round(best, 4),
                "delta_s": round(best - at, 4),
                "reason": "downbeat" if mode == "downbeat" else "beat",
                "bpm": mm["bpm"],
            }

    if store:
        rec = store.get_clip_by_path(config.local_path(str(path)))
        if rec:
            words = store.get_words(rec["clip_id"])
            if words:
                # Candidate cut edges: midpoints of gaps between words + just before first / after last word
                edges: list[tuple[float, str]] = []
                edges.append((max(0.0, words[0]["s"] - 0.04), "speech_start"))
                for a, b in zip(words, words[1:]):
                    gap = b["s"] - a["e"]
                    if gap >= 0.04:
                        edges.append(((a["e"] + b["s"]) / 2.0, "pause_mid"))
                    else:
                        edges.append((a["e"], "word_edge"))
                edges.append((words[-1]["e"] + 0.04, "speech_end"))
                nearby = [e for e in edges if abs(e[0] - at) <= win]
                if nearby:
                    # Prefer pause midpoints over tight word edges when both are close
                    best_t, why = min(nearby, key=lambda e: (0 if e[1] == "pause_mid" else 1, abs(e[0] - at)))
                    return {
                        "requested_s": round(at, 4),
                        "snapped_s": round(best_t, 4),
                        "delta_s": round(best_t - at, 4),
                        "reason": why,
                    }

    return {"requested_s": round(at, 4), "snapped_s": round(at, 4), "delta_s": 0.0, "reason": "unchanged"}


def make_selects_ir(
    store: JobStore,
    *,
    name: str = "Cláudio — Selects",
    aspect: str = "9:16",
    fps: str | None = None,
    min_broll_len: float = 1.5,
    max_windows_per_clip: int = 3,
    include_speech: bool = True,
    include_broll: bool = True,
    paths: list[str] | None = None,
    adjust: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[TimelineIR, list[str]]:
    """Build a contiguous Selects TimelineIR combining winning speech takes + clean/hero b-roll windows with markers."""
    from claudio.media import describe as desc_mod

    clips = store.list_clips(indexed_only=True)
    if paths:
        want = {config.local_path(p).lower() for p in paths}
        clips = [c for c in clips if config.local_path(c["path"]).lower() in want]

    shots: list[dict[str, Any]] = []
    extra_markers: list[tuple[int, str, str, str]] = []  # (shot_index, name, comment, color)

    for rec in sorted(clips, key=lambda r: r["name"].lower()):
        info = rec["info"]
        if not info.has_video or info.is_still:
            continue
        cid = rec["clip_id"]
        words = store.get_words(cid)
        if include_speech and len(words) >= 4:
            rep = takes_report(words)
            for grp in rep.get("groups") or []:
                win_take = grp.get("winner")
                if not win_take or win_take["e"] <= win_take["s"]:
                    continue
                extra_markers.append((len(shots), f"Fala · {info.name}", win_take.get("text", "")[:120], "green"))
                shots.append({
                    "path": info.path,
                    "in": max(0.0, float(win_take["s"]) - 0.06),
                    "out": min(info.duration, float(win_take["e"]) + 0.08),
                    "keep": True,
                    "audio": "dialogue",
                    "label": info.name,
                })
        elif include_broll:
            qp = store.blob_dir(cid) / "q.npy"
            if not qp.is_file():
                continue
            cuts = (rec.get("picture") or {}).get("cuts_sec") or []
            vlm_logs = [lg for lg in store.get_logs(cid) if lg.get("source") == desc_mod.VLM_SOURCE]
            bw = broll_windows(np.load(qp), cuts, min_len=min_broll_len, vlm_logs=vlm_logs or None)
            for w in (bw.get("windows") or [])[:max_windows_per_clip]:
                desc = w.get("description") or f"{w.get('camera', 'broll')} · score {w.get('score', '')}"
                color = "cyan" if w.get("hero") else "blue"
                prefix = "HERO" if w.get("hero") else "Select"
                extra_markers.append((len(shots), f"{prefix} · {info.name}", str(desc)[:120], color))
                shots.append({
                    "path": info.path,
                    "in": float(w["s"]),
                    "out": float(w["e"]),
                    "keep": True,
                    "audio": "mute",
                    "label": info.name,
                })

    if not shots:
        raise ValueError("Nenhum take limpo ou b-roll utilizável encontrado para gerar selects.")

    edit_spec: dict[str, Any] = {"name": name, "aspect": aspect, "shots": shots}
    if fps:
        edit_spec["fps"] = fps
    if adjust:
        edit_spec = adjust(edit_spec)
    ir, warns = fit_edit_to_ir(edit_spec, store=store)

    # Attach marker at the exact timeline start of each selected clip
    v1 = sorted([c for c in ir.video_clips() if c.track_index == 1], key=lambda c: c.tl_in_f)
    F = ir.fps_float
    markers = list(ir.markers)
    for shot_idx, m_name, m_comment, m_color in extra_markers:
        if 0 <= shot_idx < len(v1):
            markers.append(Marker(at_s=round(v1[shot_idx].tl_in_f / F, 3), name=m_name, comment=m_comment, color=m_color))  # type: ignore[arg-type]
    return ir.model_copy(update={"markers": markers}), warns
