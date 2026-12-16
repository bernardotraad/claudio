"""Phase 1 contract tests: Timeline IR, validator, unified FCP7 XML serializer/parser, and lossless diff/adopt.

Every basic bug discovered in v1 is codified here as a permanent regression test.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from claudio.timeline.diff import adopt_timeline, diff_timelines
from claudio.timeline.fcp7 import read_fcp7, write_fcp7
from claudio.timeline.ir import (
    AudioSettings,
    Marker,
    Reframe,
    TimelineClip,
    TimelineIR,
    Transform,
    Transition,
    resolve_transform,
)
from claudio.timeline.validate import prepare_and_validate


def test_rotated_broll_on_v2_keeps_rotation_in_xml(tmp_path: Path):
    """Regression for v1 montage.py bug: V2 overlays dropped rotation."""
    ir = TimelineIR(
        name="Teste Rotacao V2",
        fps="24000/1001",
        width=1080,
        height=1920,
        clips=[
            TimelineClip(
                id="v1-1", name="A-roll", path="/media/aroll.mp4", kind="video",
                track_index=1, tl_in_f=0, tl_out_f=120, src_in_s=0.0, src_out_s=5.005,
                src_fps="24000/1001", src_duration_s=10.0, src_width=1080, src_height=1920,
                raw_width=1080, raw_height=1920,
            ),
            TimelineClip(
                id="v2-1", name="B-roll deitado", path="/media/broll_sideways.mp4", kind="video",
                track_index=2, tl_in_f=24, tl_out_f=96, src_in_s=1.0, src_out_s=4.003,
                src_fps="24000/1001", src_duration_s=10.0, src_width=1080, src_height=1920,
                raw_width=1920, raw_height=1080, rotation_deg=90.0,
            ),
        ],
    )
    xml_out = tmp_path / "rot_v2.xml"
    write_fcp7(ir, xml_out)

    parsed = read_fcp7(xml_out)
    v2 = [c for c in parsed.video_clips() if c.track_index == 2]
    assert len(v2) == 1
    assert v2[0].transform is not None
    assert v2[0].transform.rotation_deg == 90.0
    assert v2[0].rotation_deg == 90.0


def test_mixed_fps_5994_in_23976_sequence(tmp_path: Path):
    """Regression for v1 bug: mixed 59.94 clip in 23.976 sequence preserves native file rate and exact source seconds."""
    ir = TimelineIR(
        name="Mixed FPS",
        fps="24000/1001",
        width=1920,
        height=1080,
        clips=[
            TimelineClip(
                id="v1-5994", name="Canon 59.94", path="/media/c5994.mp4", kind="video",
                track_index=1, tl_in_f=0, tl_out_f=72, src_in_s=2.0, src_out_s=5.003,
                src_fps="60000/1001", src_duration_s=12.0, src_width=1920, src_height=1080,
                raw_width=1920, raw_height=1080,
            ),
        ],
    )
    xml_out = tmp_path / "mixed.xml"
    write_fcp7(ir, xml_out)

    root = ET.parse(xml_out).getroot()
    file_el = root.find(".//clipitem/file")
    assert file_el is not None
    assert file_el.findtext("rate/timebase") == "60"
    assert file_el.findtext("rate/ntsc") == "TRUE"
    # Native 12s at 59.94fps ≈ 719 frames
    assert abs(int(file_el.findtext("duration") or 0) - 719) <= 1

    # Round-trip read_fcp7 recovers source in/out within 1 frame
    back = read_fcp7(xml_out)
    c = back.video_clips()[0]
    assert abs(c.src_in_s - 2.0) < 0.05
    assert abs(c.src_out_s - 5.0) < 0.05
    assert c.src_fps == "60000/1001"


def test_high_res_still_gets_auto_scale_and_validator_catches_unscaled(tmp_path: Path):
    """Regression for v1 recital bug: 6000x4000 still in 1080x1920 sequence must receive Basic Motion scale."""
    raw_ir = TimelineIR(
        name="Foto 6000x4000",
        fps="24000/1001",
        width=1080,
        height=1920,
        clips=[
            TimelineClip(
                id="st-1", name="Foto.jpg", path="/media/foto.jpg", kind="still",
                track_index=1, tl_in_f=0, tl_out_f=72,
                src_width=6000, src_height=4000, raw_width=6000, raw_height=4000,
                fit_mode="cover",
            ),
        ],
    )
    # Without auto_fix, validator flags unscaled still as error
    _, rep_raw = prepare_and_validate(raw_ir, auto_fix=False)
    assert not rep_raw.ok
    assert any(i.code == "unscaled_still" for i in rep_raw.errors)

    # With auto_fix (write_fcp7), Basic Motion scales 6000x4000 to cover 1080x1920 (1920/4000 = 48%)
    xml_out = tmp_path / "still.xml"
    write_fcp7(raw_ir, xml_out)
    back = read_fcp7(xml_out)
    st = back.video_clips()[0]
    assert st.transform is not None
    assert abs(st.transform.scale_pct - 48.0) < 0.2


def test_audio_link_clipindex_matches_actual_track_position(tmp_path: Path):
    """Regression for v1 bug: <link><clipindex> used global shot n even when shots were muted."""
    ir = TimelineIR(
        name="Links",
        fps="30/1",
        width=1920,
        height=1080,
        clips=[
            # Shot 1: muted (video only)
            TimelineClip(
                id="v-1", name="Mute Broll", path="/media/m1.mp4", kind="video",
                track_index=1, tl_in_f=0, tl_out_f=30, src_in_s=0.0, src_out_s=1.0,
                src_fps="30/1", src_duration_s=5.0, src_width=1920, src_height=1080,
            ),
            # Shot 2: dialogue (video + stereo audio) — V1 clip #2, but A1 clip #1!
            TimelineClip(
                id="v-2", name="Fala", path="/media/fala.mp4", kind="video",
                track_index=1, tl_in_f=30, tl_out_f=90, src_in_s=0.0, src_out_s=2.0,
                src_fps="30/1", src_duration_s=5.0, src_width=1920, src_height=1080,
                audio_channels=2, linked_group="g2",
            ),
            TimelineClip(
                id="a-2", name="Fala", path="/media/fala.mp4", kind="audio",
                track_index=1, tl_in_f=30, tl_out_f=90, src_in_s=0.0, src_out_s=2.0,
                src_fps="30/1", src_duration_s=5.0, audio_channels=2,
                audio=AudioSettings(role="dialogue", layout="stereo"),
                linked_group="g2",
            ),
        ],
    )
    xml_out = tmp_path / "links.xml"
    write_fcp7(ir, xml_out)

    root = ET.parse(xml_out).getroot()
    v2_el = root.find(".//clipitem[@id='v-2']")
    assert v2_el is not None
    links = {lk.findtext("linkclipref"): int(lk.findtext("clipindex") or 0) for lk in v2_el.findall("link")}
    assert links["v-2"] == 2
    assert links["a-2-ch1"] == 1
    assert links["a-2-ch2"] == 1


def test_adopt_timeline_preserves_duplicate_clip_reframes_and_layers():
    """Regression for v1 nle_read.edit_from_timeline bug: duplicate clip path clobbered reframe & dropped layers."""
    delivered = TimelineIR(
        name="v1",
        fps="30/1",
        width=1080,
        height=1920,
        clips=[
            TimelineClip(
                id="c1", name="Entrevista", path="/media/int.mp4", kind="video",
                track_index=1, tl_in_f=0, tl_out_f=60, src_in_s=0.0, src_out_s=2.0,
                reframe=Reframe(subject_x=0.25, subject_y=0.5, zoom=1.0),
            ),
            TimelineClip(
                id="c2", name="Entrevista", path="/media/int.mp4", kind="video",
                track_index=1, tl_in_f=60, tl_out_f=120, src_in_s=10.0, src_out_s=12.0,
                reframe=Reframe(subject_x=0.75, subject_y=0.5, zoom=1.15),
            ),
            TimelineClip(
                id="s1", name="Logo", path="/media/logo.png", kind="still",
                track_index=4, tl_in_f=0, tl_out_f=120, fit_mode="contain",
            ),
        ],
    )
    # Editor trimmed c2 slightly and left a marker
    current = delivered.model_copy(
        update={
            "clips": [
                delivered.clips[0].model_copy(update={"reframe": None}),
                delivered.clips[1].model_copy(update={"tl_out_f": 110, "src_out_s": 11.67, "reframe": None}),
                delivered.clips[2],
            ],
            "markers": [Marker(at_s=2.5, name="cortar respiro")],
        }
    )

    diff = diff_timelines(delivered, current)
    assert diff["summary"]["igual"] == 2
    assert diff["summary"]["alterado"] == 1
    assert diff["summary"]["notas"] == 1

    adopted = adopt_timeline(delivered, current)
    c1_a, c2_a, s1_a = adopted.clips
    assert c1_a.reframe and c1_a.reframe.subject_x == 0.25
    assert c2_a.reframe and c2_a.reframe.subject_x == 0.75 and c2_a.reframe.zoom == 1.15
    assert s1_a.track_index == 4 and s1_a.kind == "still"


def test_fcp_center_math_subject_left_and_right():
    """Subject at left of 16:9 frame cropped to 9:16 produces positive horiz center shift."""
    tf_left = resolve_transform(ow=1920, oh=1080, raw_w=1920, raw_h=1080, seq_w=1080, seq_h=1920, reframe=Reframe(subject_x=0.1))
    tf_right = resolve_transform(ow=1920, oh=1080, raw_w=1920, raw_h=1080, seq_w=1080, seq_h=1920, reframe=Reframe(subject_x=0.9))
    assert tf_left.center_x > 0
    assert tf_right.center_x < 0
    assert abs(tf_left.center_x + tf_right.center_x) < 1e-4


def test_fcp7_transitionitem_minus_one_edges_never_create_false_gaps(tmp_path: Path):
    """Regression for real Premiere Pro 2027 XML: clips adjacent to <transitionitem> use start=-1 / end=-1."""
    from claudio.dsp.qc import qc_timeline

    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
<xmeml version="4">
  <sequence id="seq-1">
    <name>Transicoes</name>
    <duration>120</duration>
    <rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
    <media>
      <video>
        <format><samplecharacteristics><width>1080</width><height>1920</height></samplecharacteristics></format>
        <track>
          <clipitem id="c1">
            <name>Shot A</name><enabled>TRUE</enabled>
            <rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
            <start>0</start><end>-1</end><in>0</in><out>60</out>
            <file id="f1"><name>a.mp4</name><pathurl>file://localhost/tmp/a.mp4</pathurl>
              <rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
              <media><video><samplecharacteristics><width>1080</width><height>1920</height></samplecharacteristics></video></media>
            </file>
          </clipitem>
          <transitionitem>
            <start>48</start><end>72</end><alignment>center</alignment>
          </transitionitem>
          <clipitem id="c2">
            <name>Shot B</name><enabled>TRUE</enabled>
            <rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
            <start>-1</start><end>-1</end><in>10</in><out>82</out>
            <file id="f2"><name>b.mp4</name><pathurl>file://localhost/tmp/b.mp4</pathurl>
              <rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
              <media><video><samplecharacteristics><width>1080</width><height>1920</height></samplecharacteristics></video></media>
            </file>
          </clipitem>
          <transitionitem>
            <start>96</start><end>120</end><alignment>end</alignment>
          </transitionitem>
        </track>
      </video>
    </media>
  </sequence>
</xmeml>
"""
    p = tmp_path / "trans.xml"
    p.write_text(xml_text, encoding="utf-8")
    ir = read_fcp7(p)
    v = ir.video_clips()
    assert len(v) == 2
    assert (v[0].tl_in_f, v[0].tl_out_f) == (0, 60)
    assert (v[1].tl_in_f, v[1].tl_out_f) == (60, 120)
    qc = qc_timeline(ir)
    assert not any("buraco" in i["issue"] for i in qc["issues"])
