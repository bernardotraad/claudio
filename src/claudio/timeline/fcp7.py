"""claudio.timeline.fcp7 — THE ONLY FCP7 XML (xmeml v4) serializer and parser in Cláudio v2.

Structurally fixes every v1 FCP7 XML bug:
  1. Built via ElementTree (zero raw f-string XML injection / unescaped characters).
  2. Mixed FPS handled explicitly: <file> declares the clip's native fps & native frames,
     while <clipitem> uses the sequence rate with frame-exact scaled in/out/duration
     (and Premiere timeremap math when speed != 1.0: in/out/duration in accelerated frames).
  3. Rotation applied identically to V1 spine AND V2+ b-roll overlays.
  4. Stills always carry Basic Motion scale/center (never unscaled 6000x4000 blowing out 1080x1920).
  5. <link><clipindex> uses the ACTUAL 1-based index of the clip within its specific track
     (never global shot index n).
  6. Premiere stereo track extension (premiereTrackType="Stereo") for correlated stereo pairs,
     and separate dual-mono tracks for one-sided lavs or two distinct mics.
  7. Recursive nested-sequence expansion (read_fcp7 + flatten_fcp7) preserving effects/levels/links.
"""
from __future__ import annotations

import copy
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any

from claudio import config
from claudio.media.probe import Clock
from claudio.timeline.ir import (
    AudioKeyframe,
    AudioSettings,
    Marker,
    TimelineClip,
    TimelineIR,
    Transform,
    Transition,
)
from claudio.timeline.validate import prepare_and_validate


TICKS = 254016000000


def _make_rate(fps: str | Fraction) -> ET.Element:
    f = Fraction(fps) if not isinstance(fps, Fraction) else fps
    r = ET.Element("rate")
    ET.SubElement(r, "timebase").text = str(round(float(f)))
    ET.SubElement(r, "ntsc").text = "TRUE" if f.denominator == 1001 else "FALSE"
    return r


def _parse_rate(el: ET.Element | None, fallback: float = 30.0) -> float:
    if el is None:
        return fallback
    tb_s = el.findtext("rate/timebase")
    if not tb_s:
        return fallback
    tb = int(tb_s)
    ntsc = (el.findtext("rate/ntsc") or "FALSE").upper() == "TRUE"
    return tb * 1000.0 / 1001.0 if ntsc else float(tb)


def _fps_str(rate_f: float) -> str:
    if abs(rate_f - round(rate_f)) > 1e-4:
        return f"{round(rate_f * 1001 / 1000) * 1000}/1001"
    return f"{int(round(rate_f))}/1"


def _path_from_url(url: str | None) -> str:
    u = urllib.parse.unquote(url or "")
    u = re.sub(r"^file://(localhost)?", "", u)
    u = re.sub(r"^/*wsl(\.localhost|\$)/[^/]+(?=/)", "", u, flags=re.I)
    if re.match(r"^/[A-Za-z]:", u):
        u = u[1:]
    return config.local_path(u) if u else ""


def _add_sub(parent: ET.Element, tag: str, text: Any = None, attrib: dict[str, str] | None = None) -> ET.Element:
    el = ET.SubElement(parent, tag, attrib or {})
    if text is not None:
        el.text = str(text)
    return el


def _basic_motion_filter(tf: Transform) -> ET.Element:
    flt = ET.Element("filter")
    eff = _add_sub(flt, "effect")
    _add_sub(eff, "name", "Basic Motion")
    _add_sub(eff, "effectid", "basic")
    _add_sub(eff, "effectcategory", "motion")
    _add_sub(eff, "effecttype", "motion")
    _add_sub(eff, "mediatype", "video")

    p_scale = _add_sub(eff, "parameter")
    _add_sub(p_scale, "parameterid", "scale")
    _add_sub(p_scale, "name", "Scale")
    _add_sub(p_scale, "valuemin", "0")
    _add_sub(p_scale, "valuemax", "1000")
    _add_sub(p_scale, "value", f"{tf.scale_pct:.2f}")

    p_rot = _add_sub(eff, "parameter")
    _add_sub(p_rot, "parameterid", "rotation")
    _add_sub(p_rot, "name", "Rotation")
    _add_sub(p_rot, "valuemin", "-8640")
    _add_sub(p_rot, "valuemax", "8640")
    _add_sub(p_rot, "value", f"{tf.rotation_deg:g}")

    p_ctr = _add_sub(eff, "parameter")
    _add_sub(p_ctr, "parameterid", "center")
    _add_sub(p_ctr, "name", "Center")
    val = _add_sub(p_ctr, "value")
    _add_sub(val, "horiz", f"{tf.center_x:.5f}")
    _add_sub(val, "vert", f"{tf.center_y:.5f}")
    return flt


def _opacity_filter(opacity_pct: float) -> ET.Element:
    flt = ET.Element("filter")
    eff = _add_sub(flt, "effect")
    _add_sub(eff, "name", "Opacity")
    _add_sub(eff, "effectid", "opacity")
    _add_sub(eff, "effectcategory", "motion")
    _add_sub(eff, "effecttype", "motion")
    _add_sub(eff, "mediatype", "video")
    p = _add_sub(eff, "parameter")
    _add_sub(p, "parameterid", "opacity")
    _add_sub(p, "name", "opacity")
    _add_sub(p, "valuemin", "0")
    _add_sub(p, "valuemax", "100")
    _add_sub(p, "value", f"{opacity_pct:.2f}")
    return flt


def _timeremap_filter(speed: float, duration_f: int) -> ET.Element:
    """Premiere FCP7 constant-speed Time Remap filter (speed > 0, e.g. 0.5 = 50%, 5.814 = 581.4%)."""
    flt = ET.Element("filter")
    eff = _add_sub(flt, "effect")
    _add_sub(eff, "name", "Time Remap")
    _add_sub(eff, "effectid", "timeremap")
    _add_sub(eff, "effectcategory", "motion")
    _add_sub(eff, "effecttype", "motion")
    _add_sub(eff, "mediatype", "video")
    p_spd = _add_sub(eff, "parameter")
    _add_sub(p_spd, "parameterid", "speed")
    _add_sub(p_spd, "name", "speed")
    _add_sub(p_spd, "valuemin", "-100000")
    _add_sub(p_spd, "valuemax", "100000")
    _add_sub(p_spd, "value", f"{speed * 100.0:.3f}")
    p_var = _add_sub(eff, "parameter")
    _add_sub(p_var, "parameterid", "variablespeed")
    _add_sub(p_var, "name", "variablespeed")
    _add_sub(p_var, "valuemin", "0")
    _add_sub(p_var, "valuemax", "1")
    _add_sub(p_var, "value", "0")
    return flt


def _audio_levels_filter(gain_db: float, keyframes: list[AudioKeyframe], clip: TimelineClip, seq_fps: float) -> ET.Element:
    flt = ET.Element("filter")
    eff = _add_sub(flt, "effect")
    _add_sub(eff, "name", "Audio Levels")
    _add_sub(eff, "effectid", "audiolevels")
    _add_sub(eff, "effectcategory", "audiolevels")
    _add_sub(eff, "effecttype", "audiolevels")
    _add_sub(eff, "mediatype", "audio")
    par = _add_sub(eff, "parameter", attrib={"authoringApp": "PremierePro"})
    _add_sub(par, "parameterid", "level")
    _add_sub(par, "name", "Level")
    _add_sub(par, "valuemin", "0")
    _add_sub(par, "valuemax", "3.98109")
    _add_sub(par, "value", f"{10.0 ** (gain_db / 20.0):.5f}")
    for kf in keyframes:
        k = _add_sub(par, "keyframe")
        when_f = int(round((clip.src_in_s + (kf.time_s - clip.tl_in_f / seq_fps)) * seq_fps))
        _add_sub(k, "when", when_f)
        _add_sub(k, "value", f"{10.0 ** (kf.db / 20.0):.5f}")
    return flt


def _transition_el(tr: Transition, fps: Fraction) -> ET.Element:
    half = tr.duration_frames // 2
    el = ET.Element("transitionitem")
    _add_sub(el, "start", tr.at_frame - half)
    _add_sub(el, "end", tr.at_frame + tr.duration_frames - half)
    _add_sub(el, "alignment", "center")
    el.append(_make_rate(fps))
    eff = _add_sub(el, "effect")
    if tr.kind == "cross_dissolve":
        _add_sub(eff, "name", "Cross Dissolve")
        _add_sub(eff, "effectid", "CrossDissolve")
        _add_sub(eff, "effectcategory", "Dissolve")
        _add_sub(eff, "effecttype", "transition")
        _add_sub(eff, "mediatype", "video")
    else:
        _add_sub(eff, "name", "Cross Fade (+3dB)")
        _add_sub(eff, "effectid", "KGAudioTransCrossFade3dB")
        _add_sub(eff, "effectcategory", "Dissolve")
        _add_sub(eff, "effecttype", "transition")
        _add_sub(eff, "mediatype", "audio")
    return el


def _marker_el(m: Marker, fps: float) -> ET.Element:
    colors = {
        "green": "Green", "red": "Red", "yellow": "Yellow", "blue": "Blue",
        "cyan": "Cyan", "purple": "Purple", "orange": "Orange",
    }
    el = ET.Element("marker")
    _add_sub(el, "name", m.name)
    _add_sub(el, "comment", m.comment)
    _add_sub(el, "in", int(round(m.at_s * fps)))
    _add_sub(el, "out", -1)
    _add_sub(el, "color", colors.get(m.color, "Green"))
    return el


# ───────────────────────────── IR → FCP7 XML ─────────────────────────────

def write_fcp7(ir: TimelineIR, out_path: str | Path, strict: bool = True) -> dict[str, Any]:
    """Validate and serialize a TimelineIR to FCP7 XML (xmeml v4)."""
    ir, report = prepare_and_validate(ir, auto_fix=True)
    if strict and not report.ok:
        msgs = "; ".join(f"[{e.code}] {e.message}" for e in report.errors)
        raise ValueError(f"TimelineIR inválido: {msgs}")

    seq_fps = ir.fps_fraction
    F = float(seq_fps)
    total_f = ir.duration_frames

    xmeml = ET.Element("xmeml", {"version": "4"})
    seq = _add_sub(xmeml, "sequence", attrib={"id": "seq-1"})
    _add_sub(seq, "name", ir.name)
    _add_sub(seq, "duration", total_f)
    seq.append(_make_rate(seq_fps))

    tc = _add_sub(seq, "timecode")
    tc.append(_make_rate(seq_fps))
    _add_sub(tc, "string", ir.start_tc)
    clk = Clock(seq_fps, ir.start_tc)
    _add_sub(tc, "frame", clk.start)
    _add_sub(tc, "displayformat", "DF" if ir.drop_frame or clk.drop else "NDF")

    media = _add_sub(seq, "media")
    vid_holder = _add_sub(media, "video")
    fmt = _add_sub(vid_holder, "format")
    sc = _add_sub(fmt, "samplecharacteristics")
    sc.append(_make_rate(seq_fps))
    _add_sub(sc, "width", ir.width)
    _add_sub(sc, "height", ir.height)
    _add_sub(sc, "pixelaspectratio", "square")

    aud_holder = _add_sub(media, "audio")

    file_ids: dict[str, str] = {}
    file_emitted: set[str] = set()

    def attach_file_el(parent: ET.Element, clip: TimelineClip) -> None:
        key = config.local_path(clip.path)
        if key not in file_ids:
            file_ids[key] = f"file-{len(file_ids) + 1}"
        fid = file_ids[key]
        if fid in file_emitted:
            _add_sub(parent, "file", attrib={"id": fid})
            return
        file_emitted.add(fid)
        f_el = _add_sub(parent, "file", attrib={"id": fid})
        _add_sub(f_el, "name", os.path.basename(key))
        _add_sub(f_el, "pathurl", config.file_url(key))
        native_fps = Fraction(clip.src_fps) if clip.src_fps else seq_fps
        f_el.append(_make_rate(native_fps))
        if clip.kind == "still":
            _add_sub(f_el, "duration", clip.duration_f)
        else:
            dur_s = clip.src_duration_s if clip.src_duration_s is not None else max(clip.src_out_s, clip.duration_f / F)
            _add_sub(f_el, "duration", int(round(dur_s * float(native_fps))))
        if clip.kind != "still" and clip.src_fps:
            c_clk = Clock(native_fps, clip.start_tc)
            ftc = _add_sub(f_el, "timecode")
            ftc.append(_make_rate(native_fps))
            _add_sub(ftc, "string", c_clk.tc(0))
            _add_sub(ftc, "frame", c_clk.start)
            _add_sub(ftc, "displayformat", "DF" if c_clk.drop else "NDF")
        fmed = _add_sub(f_el, "media")
        if clip.kind in ("video", "still"):
            fv = _add_sub(fmed, "video")
            fsc = _add_sub(fv, "samplecharacteristics")
            fsc.append(_make_rate(native_fps if clip.kind == "video" else seq_fps))
            _add_sub(fsc, "width", clip.raw_width or clip.src_width or ir.width)
            _add_sub(fsc, "height", clip.raw_height or clip.src_height or ir.height)
        ach = min(clip.audio_channels or (2 if clip.kind == "audio" else 0), 2)
        if ach > 0:
            fa = _add_sub(fmed, "audio")
            fasc = _add_sub(fa, "samplecharacteristics")
            _add_sub(fasc, "depth", 16)
            _add_sub(fasc, "samplerate", clip.audio_rate or 48000)
            _add_sub(fa, "channelcount", ach)

    # Group video tracks (1..max)
    v_tracks: dict[int, list[TimelineClip]] = {}
    for c in ir.video_clips():
        v_tracks.setdefault(c.track_index, []).append(c)
    for k in v_tracks:
        v_tracks[k].sort(key=lambda c: c.tl_in_f)

    # Group audio tracks: each logical audio track can expand into 2 exploded channels (stereo or dual_mono)
    # Build concrete XML audio tracks first so we know exact trackindex & clipindex for <link> tags!
    a_logical: dict[int, list[TimelineClip]] = {}
    for c in ir.audio_clips():
        a_logical.setdefault(c.track_index, []).append(c)
    for k in a_logical:
        a_logical[k].sort(key=lambda c: c.tl_in_f)

    # Concrete audio XML track specs: list of (xml_track_index_1based, stereo_exploded_idx_or_None, items[(clip, xml_id, src_ch)])
    concrete_audio_tracks: list[tuple[int, int | None, list[tuple[TimelineClip, str, int]]]] = []
    # Map linked_group -> list of (xml_clip_id, mediatype, xml_track_index, clipindex_1based_in_that_track)
    link_registry: dict[str, list[tuple[str, str, int, int]]] = {}

    max_v = max(v_tracks, default=0)
    for vi in range(1, max_v + 1):
        for pos, c in enumerate(v_tracks.get(vi, []), start=1):
            if c.linked_group:
                link_registry.setdefault(c.linked_group, []).append((c.id, "video", vi, pos))

    next_ax = 1
    for ai in sorted(a_logical):
        items = a_logical[ai]
        has_stereo = any(c.audio.layout == "stereo" and (c.audio_channels or 2) >= 2 for c in items)
        max_ch = max((min(c.audio_channels or 2, 2) for c in items), default=2)
        if has_stereo:
            left_list: list[tuple[TimelineClip, str, int]] = []
            right_list: list[tuple[TimelineClip, str, int]] = []
            for c in items:
                ch1 = c.audio.channel_override or 1
                ch2 = c.audio.channel_override or min(2, max(1, c.audio_channels or 2))
                id1, id2 = f"{c.id}-ch1", f"{c.id}-ch2"
                left_list.append((c, id1, ch1))
                right_list.append((c, id2, ch2))
                if c.linked_group:
                    link_registry.setdefault(c.linked_group, []).append((id1, "audio", next_ax, len(left_list)))
                    link_registry.setdefault(c.linked_group, []).append((id2, "audio", next_ax + 1, len(right_list)))
            concrete_audio_tracks.append((next_ax, 0, left_list))
            concrete_audio_tracks.append((next_ax + 1, 1, right_list))
            next_ax += 2
        elif max_ch >= 2:
            left_list, right_list = [], []
            for c in items:
                ch1 = c.audio.channel_override or 1
                ch2 = c.audio.channel_override or 2
                id1, id2 = f"{c.id}-ch1", f"{c.id}-ch2"
                left_list.append((c, id1, ch1))
                right_list.append((c, id2, ch2))
                if c.linked_group:
                    link_registry.setdefault(c.linked_group, []).append((id1, "audio", next_ax, len(left_list)))
                    link_registry.setdefault(c.linked_group, []).append((id2, "audio", next_ax + 1, len(right_list)))
            concrete_audio_tracks.append((next_ax, None, left_list))
            concrete_audio_tracks.append((next_ax + 1, None, right_list))
            next_ax += 2
        else:
            mono_list = []
            for c in items:
                cid = f"{c.id}-ch1"
                mono_list.append((c, cid, c.audio.channel_override or 1))
                if c.linked_group:
                    link_registry.setdefault(c.linked_group, []).append((cid, "audio", next_ax, len(mono_list)))
            concrete_audio_tracks.append((next_ax, None, mono_list))
            next_ax += 1

    def add_links(ci_el: ET.Element, group: str | None) -> None:
        if not group or len(link_registry.get(group, ())) < 2:
            return
        for ref_id, mtype, tidx, cidx in link_registry[group]:
            lk = _add_sub(ci_el, "link")
            _add_sub(lk, "linkclipref", ref_id)
            _add_sub(lk, "mediatype", mtype)
            _add_sub(lk, "trackindex", tidx)
            _add_sub(lk, "clipindex", cidx)

    # Index transitions by (kind, track_index, at_frame)
    v_trans: dict[tuple[int, int], Transition] = {
        (t.track_index, t.at_frame): t for t in ir.transitions if t.track_kind == "video"
    }
    a_trans: dict[tuple[int, int], Transition] = {
        (t.track_index, t.at_frame): t for t in ir.transitions if t.track_kind == "audio"
    }

    # Emit video tracks
    for vi in range(1, max_v + 1):
        tr_el = _add_sub(vid_holder, "track")
        prev_end: int | None = None
        for c in v_tracks.get(vi, []):
            if prev_end == c.tl_in_f and (vi, c.tl_in_f) in v_trans:
                tr_el.append(_transition_el(v_trans[(vi, c.tl_in_f)], seq_fps))
            prev_end = c.tl_out_f

            ci = _add_sub(tr_el, "clipitem", attrib={"id": c.id})
            _add_sub(ci, "name", c.name)
            _add_sub(ci, "enabled", "TRUE" if c.enabled else "FALSE")

            # Accelerated frame convention when speed != 1.0 (Premiere timeremap rule)
            spd = c.speed or 1.0
            if c.kind == "still":
                clip_dur_f = c.duration_f
                cin_f, cout_f = 0, c.duration_f
            else:
                src_dur = c.src_duration_s if c.src_duration_s is not None else max(c.src_out_s, c.duration_f / F)
                clip_dur_f = max(1, int(round((src_dur * F) / spd)))
                cin_f = int(round((c.src_in_s * F) / spd))
                cout_f = cin_f + c.duration_f

            _add_sub(ci, "duration", clip_dur_f)
            ci.append(_make_rate(seq_fps))
            _add_sub(ci, "start", c.tl_in_f)
            _add_sub(ci, "end", c.tl_out_f)
            _add_sub(ci, "in", cin_f)
            _add_sub(ci, "out", cout_f)
            attach_file_el(ci, c)

            if c.transform is not None:
                tf = c.transform
                needs_motion = (
                    abs(tf.rotation_deg) > 1e-3
                    or abs(tf.scale_pct - 100.0) > 0.05
                    or abs(tf.center_x) > 1e-4
                    or abs(tf.center_y) > 1e-4
                    or c.kind == "still"
                )
                if needs_motion:
                    ci.append(_basic_motion_filter(tf))
                if abs(tf.opacity_pct - 100.0) > 0.05:
                    ci.append(_opacity_filter(tf.opacity_pct))

            if abs(spd - 1.0) > 1e-3:
                ci.append(_timeremap_filter(spd, c.duration_f))

            for m in c.markers:
                ci.append(_marker_el(m, F))

            if c.label_color:
                lbl = _add_sub(ci, "labels")
                _add_sub(lbl, "label2", c.label_color)

            add_links(ci, c.linked_group)

    # Emit audio tracks
    for ax_idx, exploded_idx, entries in concrete_audio_tracks:
        tr_attrib: dict[str, str] = {}
        if exploded_idx is not None:
            tr_attrib = {
                "currentExplodedTrackIndex": str(exploded_idx),
                "totalExplodedTrackCount": "2",
                "premiereTrackType": "Stereo",
            }
        tr_el = _add_sub(aud_holder, "track", attrib=tr_attrib)
        prev_end = None
        for c, cid, src_ch in entries:
            if prev_end == c.tl_in_f and (c.track_index, c.tl_in_f) in a_trans:
                tr_el.append(_transition_el(a_trans[(c.track_index, c.tl_in_f)], seq_fps))
            prev_end = c.tl_out_f

            ci_attrib = {"id": cid}
            if exploded_idx is not None:
                ci_attrib["premiereChannelType"] = "stereo"
            ci = _add_sub(tr_el, "clipitem", attrib=ci_attrib)
            _add_sub(ci, "name", c.name)
            _add_sub(ci, "enabled", "TRUE" if c.enabled else "FALSE")
            src_dur = c.src_duration_s if c.src_duration_s is not None else max(c.src_out_s, c.duration_f / F)
            cin_f = int(round(c.src_in_s * F))
            cout_f = cin_f + c.duration_f
            _add_sub(ci, "duration", max(cout_f, int(round(src_dur * F))))
            ci.append(_make_rate(seq_fps))
            _add_sub(ci, "start", c.tl_in_f)
            _add_sub(ci, "end", c.tl_out_f)
            _add_sub(ci, "in", cin_f)
            _add_sub(ci, "out", cout_f)
            attach_file_el(ci, c)

            st = _add_sub(ci, "sourcetrack")
            _add_sub(st, "mediatype", "audio")
            _add_sub(st, "trackindex", src_ch)

            if abs(c.audio.gain_db) > 1e-3 or c.audio.keyframes:
                ci.append(_audio_levels_filter(c.audio.gain_db, c.audio.keyframes, c, F))

            if c.label_color:
                lbl = _add_sub(ci, "labels")
                _add_sub(lbl, "label2", c.label_color)

            add_links(ci, c.linked_group)
        if exploded_idx is not None:
            _add_sub(tr_el, "outputchannelindex", exploded_idx + 1)

    for m in ir.markers:
        seq.append(_marker_el(m, F))

    out_lp = Path(config.local_path(str(out_path)))
    out_lp.parent.mkdir(parents=True, exist_ok=True)
    xml_bytes = ET.tostring(xmeml, encoding="utf-8", xml_declaration=True)
    # Insert DOCTYPE xmeml right after XML declaration for Premiere/Resolve compatibility
    xml_text = xml_bytes.decode("utf-8")
    if "<!DOCTYPE xmeml>" not in xml_text:
        xml_text = xml_text.replace("?>", "?>\n<!DOCTYPE xmeml>\n", 1)
    out_lp.write_text(xml_text, encoding="utf-8")

    return {
        "path": str(out_lp),
        "nle_path": config.nle_path(out_lp),
        "sequence": ir.name,
        "duration_s": ir.duration_s,
        "duration_frames": total_f,
        "fps": ir.fps,
        "size": f"{ir.width}x{ir.height}",
        "video_clips": len(ir.video_clips()),
        "audio_clips": len(ir.audio_clips()),
        "warnings": [w.model_dump() for w in report.warnings],
    }


# ───────────────────────────── FCP7 XML → IR (+ nested expansion) ─────────────────────────────

def _extract_gain_db(
    c: ET.Element, seq_fps: float, *, tl_in_s: float = 0.0, src_in_s: float = 0.0,
) -> tuple[float, list[AudioKeyframe]]:
    """Clip gain + keyframes. XML `when` is source time; `AudioKeyframe.time_s` is timeline time."""
    gain_lin = 1.0
    kfs: list[AudioKeyframe] = []
    for f in c.findall("filter"):
        if f.findtext("effect/name") != "Audio Levels":
            continue
        for par in f.iter("parameter"):
            if par.findtext("parameterid") != "level":
                continue
            raw_kfs = par.findall("keyframe")
            if raw_kfs:
                vals = []
                for k in raw_kfs:
                    v_s = k.findtext("value")
                    w_s = k.findtext("when")
                    if v_s is None:
                        continue
                    v = max(float(v_s), 1e-6)
                    vals.append(v)
                    if w_s is not None:
                        import math
                        kfs.append(AudioKeyframe(time_s=round(tl_in_s + float(w_s) / seq_fps - src_in_s, 4), db=round(20.0 * math.log10(v), 2)))
                if vals:
                    gain_lin *= sum(vals) / len(vals)
            elif par.findtext("value"):
                gain_lin *= max(float(par.findtext("value")), 1e-6)
    import math
    return round(20.0 * math.log10(max(gain_lin, 1e-6)), 3), kfs


def _extract_transform(c: ET.Element) -> Transform | None:
    scale = 100.0
    cx = cy = rot = 0.0
    op = 100.0
    found = False
    for f in c.findall("filter"):
        eid = (f.findtext("effect/effectid") or "").lower()
        if eid == "basic":
            found = True
            for p in f.findall("effect/parameter"):
                pid = (p.findtext("parameterid") or "").lower()
                if pid == "scale" and p.findtext("value"):
                    scale = float(p.findtext("value"))
                elif pid == "rotation" and p.findtext("value"):
                    rot = float(p.findtext("value"))
                elif pid == "center":
                    hv = p.findtext("value/horiz")
                    vv = p.findtext("value/vert")
                    if hv:
                        cx = float(hv)
                    if vv:
                        cy = float(vv)
        elif eid == "opacity":
            for p in f.findall("effect/parameter"):
                if (p.findtext("parameterid") or "").lower() == "opacity" and p.findtext("value"):
                    op = float(p.findtext("value"))
                    found = True
    return Transform(scale_pct=scale, center_x=cx, center_y=cy, rotation_deg=rot, opacity_pct=op) if found else None


def _extract_speed(c: ET.Element) -> float:
    for f in c.findall("filter"):
        if (f.findtext("effect/effectid") or "").lower() == "timeremap":
            for p in f.findall("effect/parameter"):
                if (p.findtext("parameterid") or "").lower() == "speed" and p.findtext("value"):
                    val = float(p.findtext("value"))
                    if val > 0:
                        return val / 100.0
    return 1.0


def _blank_track(tr: ET.Element) -> ET.Element:
    t = copy.deepcopy(tr)
    for ch in list(t):
        if ch.tag in ("clipitem", "transitionitem", "generatoritem"):
            t.remove(ch)
    return t


def _trim_xml_clip(c: ET.Element, a: float, b: float, wa: float, wb: float, uid: int | None = None) -> ET.Element:
    cc = copy.deepcopy(c)
    i0, o0 = int(c.findtext("in") or 0), int(c.findtext("out") or 0)
    fa, fb = (wa - a) / max(b - a, 1e-9), (wb - a) / max(b - a, 1e-9)
    in_el, out_el = cc.find("in"), cc.find("out")
    if in_el is not None:
        in_el.text = str(int(round(i0 + fa * (o0 - i0))))
    if out_el is not None:
        out_el.text = str(int(round(i0 + fb * (o0 - i0))))
    ti, to = cc.find("pproTicksIn"), cc.find("pproTicksOut")
    if ti is not None and to is not None and ti.text and to.text:
        t0, t1 = int(ti.text), int(to.text)
        ti.text = str(int(round(t0 + fa * (t1 - t0))))
        to.text = str(int(round(t0 + fb * (t1 - t0))))
    if uid is not None:
        cc.set("id", f"{c.get('id')}-{uid}")
        for lk in cc.findall("link/linkclipref"):
            if lk.text:
                lk.text = f"{lk.text}-{uid}"
    return cc


def _resolve_track_items(tr: ET.Element) -> list[tuple[ET.Element, int, int]]:
    """Resolve (clipitem, start_frame, end_frame) honoring FCP7 XML <transitionitem> markers (-1 edges)."""
    children = [el for el in tr if el.tag in ("clipitem", "transitionitem")]
    resolved: list[tuple[ET.Element, int, int]] = []
    for idx, el in enumerate(children):
        if el.tag != "clipitem":
            continue
        st = int(el.findtext("start") or -1)
        en = int(el.findtext("end") or -1)

        # Left edge anchored to a preceding <transitionitem>
        if st < 0 and idx > 0 and children[idx - 1].tag == "transitionitem":
            tr_el = children[idx - 1]
            t_s = int(tr_el.findtext("start") or -1)
            t_e = int(tr_el.findtext("end") or -1)
            align = (tr_el.findtext("alignment") or "center").lower()
            has_left_clip = idx >= 2 and children[idx - 2].tag == "clipitem"
            if t_s >= 0 and t_e >= t_s:
                if not has_left_clip:
                    st = t_s
                elif align == "start":
                    st = t_s
                elif align == "end":
                    st = t_e
                else:
                    st = (t_s + t_e) // 2

        # Right edge anchored to a following <transitionitem>
        if en < 0 and idx + 1 < len(children) and children[idx + 1].tag == "transitionitem":
            tr_el = children[idx + 1]
            t_s = int(tr_el.findtext("start") or -1)
            t_e = int(tr_el.findtext("end") or -1)
            align = (tr_el.findtext("alignment") or "center").lower()
            has_right_clip = idx + 2 < len(children) and children[idx + 2].tag == "clipitem"
            if t_s >= 0 and t_e >= t_s:
                if not has_right_clip:
                    en = t_e
                elif align == "start":
                    en = t_s
                elif align == "end":
                    en = t_e
                else:
                    en = (t_s + t_e) // 2

        if st >= 0 and en > st:
            resolved.append((el, st, en))
    return resolved


def _expand_nests(
    seq: ET.Element,
    lo: float,
    hi: float,
    shift: float,
    seqs: dict[str, ET.Element],
    ctx: dict[str, Any],
    inst: str = "",
) -> dict[str, list[tuple[ET.Element, list[tuple[ET.Element, float, float]]]]]:
    F = _parse_rate(seq)
    out: dict[str, list[tuple[ET.Element, list[tuple[ET.Element, float, float]]]]] = {}
    for kind in ("video", "audio"):
        layers = []
        for tr in seq.findall(f"media/{kind}/track"):
            mine: list[tuple[ET.Element, list[tuple[ET.Element, float, float]]]] = [(_blank_track(tr), [])]
            for c, st, en in _resolve_track_items(tr):
                a, b = st / F, en / F
                wa, wb = max(a, lo), min(b, hi)
                if wb - wa <= 1e-6:
                    continue
                nest = c.find("sequence")
                if nest is not None:
                    sid = nest.get("id")
                    inner = seqs.get(sid or "")
                    if inner is None:
                        ctx["dropped"].append(f"{c.findtext('name')} (sequência aninhada sem conteúdo no XML)")
                        continue
                    key = (inst, sid, st, en, c.findtext("in"))
                    if kind == "audio" and key in ctx["audio_done"]:
                        continue
                    if kind == "audio":
                        ctx["audio_done"].add(key)
                    ctx["nests"].add((sid, inner.findtext("name") or ""))
                    cin = int(c.findtext("in") or 0) / _parse_rate(c, F)
                    sub = _expand_nests(inner, cin + (wa - a), cin + (wb - a), shift + (a - cin), seqs, ctx, inst=f"{inst}{sid}@{st}.")
                    sl = sub.get(kind, [])
                    while len(mine) < len(sl):
                        mine.append((sl[len(mine)][0], []))
                    for k, (_, its) in enumerate(sl):
                        mine[k][1].extend(its)
                    continue
                fe = c.find("file")
                fid = fe.get("id") if fe is not None else None
                full = ctx["files"].get(fid)
                url = full.findtext("pathurl") if full is not None else None
                if url and re.search(r"\.(aegraphic|prgraphic|mogrt)$", url, re.I):
                    ctx["dropped"].append(f"{c.findtext('name')} (MOGRT {a + shift:.2f}–{b + shift:.2f}s: XML não leva texto)")
                    continue
                if full is None or url is None:
                    ctx["dropped"].append(f"{c.findtext('name')} ({kind}, {a + shift:.2f}–{b + shift:.2f}s: sem mídia / adjustment layer)")
                    continue
                uid = abs(hash(inst)) % 10**8 if inst else None
                cc = _trim_xml_clip(c, a, b, wa, wb, uid)
                mine[0][1].append((cc, wa + shift, wb + shift))
            layers.extend(mine)
        out[kind] = layers
    return out


def read_fcp7(xml_path: str | Path) -> TimelineIR:
    """Parse an FCP7 XML (expanding any nested sequences) into a canonical TimelineIR."""
    root = ET.parse(config.local_path(str(xml_path))).getroot()
    top = root.find("sequence")
    if top is None:
        top = root.find(".//sequence")
    if top is None:
        raise ValueError(f"Nenhuma <sequence> encontrada em {xml_path}")

    seqs = {s.get("id"): s for s in root.iter("sequence") if s.get("id") and s.find("media") is not None}
    files: dict[str, ET.Element] = {}
    for f in root.iter("file"):
        fid = f.get("id")
        if not fid:
            continue
        if fid not in files or (files[fid].find("pathurl") is None and f.find("pathurl") is not None):
            if len(f) or fid not in files:
                files[fid] = f

    ctx: dict[str, Any] = {"files": files, "dropped": [], "nests": set(), "audio_done": set()}
    F = _parse_rate(top)
    fps_s = _fps_str(F)
    dur_s = int(top.findtext("duration") or 0) / F
    layers = _expand_nests(top, 0.0, max(dur_s, 1e9), 0.0, seqs, ctx)

    sc = top.find("./media/video/format/samplecharacteristics")
    w = int(sc.findtext("width")) if sc is not None and (sc.findtext("width") or "").isdigit() else 1920
    h = int(sc.findtext("height")) if sc is not None and (sc.findtext("height") or "").isdigit() else 1080

    clips: list[TimelineClip] = []
    markers: list[Marker] = []
    clip_counter = 0

    for kind in ("video", "audio"):
        t_idx = 0
        for tpl, its in layers.get(kind, []):
            if not its:
                continue
            # Merge exploded right-half of a Premiere stereo track instead of duplicating clips
            is_stereo_right = tpl.get("premiereTrackType") == "Stereo" and tpl.get("currentExplodedTrackIndex") == "1"
            if kind == "audio" and is_stereo_right:
                continue
            t_idx += 1
            for c, s, e in sorted(its, key=lambda x: x[1]):
                clip_counter += 1
                fe = c.find("file")
                f_el = files.get(fe.get("id") if fe is not None else "")
                path = _path_from_url(f_el.findtext("pathurl") if f_el is not None else "")
                Fc = _parse_rate(c, F)
                fi, fo = int(c.findtext("in") or 0), int(c.findtext("out") or 0)
                st_f, en_f = int(round(s * F)), int(round(e * F))
                if en_f <= st_f:
                    continue
                ext = os.path.splitext(path)[1].lower()
                ckind: str = "audio" if kind == "audio" else ("still" if ext in config.STILL_EXT else "video")
                enabled = (c.findtext("enabled") or "TRUE").upper() != "FALSE"
                tf = _extract_transform(c) if ckind != "audio" else None
                spd = _extract_speed(c) if ckind == "video" else 1.0
                gain_db, kfs = _extract_gain_db(c, Fc, tl_in_s=s, src_in_s=fi / Fc) if ckind == "audio" else (0.0, [])
                layout = "stereo" if (kind == "audio" and tpl.get("premiereTrackType") == "Stereo") else "dual_mono"

                # File dimensions & native fps
                f_fps = _fps_str(_parse_rate(f_el, Fc)) if f_el is not None else _fps_str(Fc)
                fw = int(f_el.findtext("media/video/samplecharacteristics/width") or 0) if f_el is not None else 0
                fh = int(f_el.findtext("media/video/samplecharacteristics/height") or 0) if f_el is not None else 0
                ach = int(f_el.findtext("media/audio/channelcount") or (2 if ckind == "audio" else 0)) if f_el is not None else 0

                c_markers: list[Marker] = []
                for m in c.findall("marker"):
                    mi = int(m.findtext("in") or 0)
                    c_markers.append(Marker(
                        at_s=round(mi / Fc, 3),
                        name=m.findtext("name") or "",
                        comment=m.findtext("comment") or "",
                    ))
                    markers.append(Marker(
                        at_s=round(s + (mi - fi) / Fc, 3),
                        name=m.findtext("name") or "",
                        comment=m.findtext("comment") or "",
                    ))

                clips.append(TimelineClip(
                    id=c.get("id") or f"clip-{clip_counter}",
                    name=c.findtext("name") or os.path.basename(path),
                    path=path,
                    nle_path=config.nle_path(path) if path else None,
                    kind=ckind,  # type: ignore[arg-type]
                    track_index=t_idx,
                    tl_in_f=st_f,
                    tl_out_f=en_f,
                    src_in_s=round((fi / Fc) * spd, 4),
                    src_out_s=round((fo / Fc) * spd, 4),
                    src_fps=f_fps,
                    src_width=fw,
                    src_height=fh,
                    raw_width=fw,
                    raw_height=fh,
                    rotation_deg=tf.rotation_deg if tf else 0.0,
                    transform=tf,
                    speed=spd,
                    audio=AudioSettings(
                        role="dialogue" if ckind == "audio" else "mute",
                        gain_db=gain_db,
                        layout=layout,  # type: ignore[arg-type]
                        keyframes=kfs,
                    ),
                    audio_channels=ach,
                    label_color=c.findtext("labels/label2"),
                    enabled=enabled,
                    markers=c_markers,
                ))

    for m in top.findall("marker"):
        mi = int(m.findtext("in") or 0)
        markers.append(Marker(
            at_s=round(mi / F, 3),
            name=m.findtext("name") or "",
            comment=m.findtext("comment") or "",
        ))

    tc_str = top.findtext("timecode/string") or "01:00:00:00"
    drop = (top.findtext("timecode/displayformat") or "NDF").upper() == "DF"
    return TimelineIR(
        name=top.findtext("name") or "Timeline",
        fps=fps_s,
        width=w,
        height=h,
        start_tc=tc_str,
        drop_frame=drop,
        clips=clips,
        markers=sorted(markers, key=lambda m: m.at_s),
        metadata={
            "nested_expanded": sorted(n for _, n in ctx["nests"] if n),
            "dropped": ctx["dropped"],
            "source_xml": str(xml_path),
        },
    )


def flatten_fcp7(xml_path: str | Path, out_path: str | Path, name: str | None = None) -> dict[str, Any]:
    """Read an FCP7 XML with nested sequences and write a flat single-sequence XML."""
    ir = read_fcp7(xml_path)
    flat_ir = ir.model_copy(update={"name": name or f"{ir.name} (sem aninhadas)"})
    res = write_fcp7(flat_ir, out_path, strict=False)
    res["nests_expanded"] = ir.metadata.get("nested_expanded", [])
    res["dropped"] = ir.metadata.get("dropped", [])
    return res
