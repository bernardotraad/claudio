"""Tests for zero-XML native Premiere UXP timeline build & read conversion."""
from __future__ import annotations

from claudio.timeline.ir import AudioKeyframe, AudioSettings, Marker, TimelineClip, TimelineIR, Transform
from claudio.timeline.uxp_bridge import ir_to_uxp_plan, uxp_timeline_to_ir


def test_ir_to_uxp_plan_links_sync_pairs_and_preserves_broll_and_music():
    ir = TimelineIR(
        name="ONZE20 — Nativa",
        width=1080,
        height=1920,
        fps="24000/1001",
        clips=[
            # Talking head V1 + linked A1 (same path, same span, 0 dB -> linked overwrite!)
            TimelineClip(
                id="v1", name="BER_01.MP4", path="/job/VIDEOS/BER_01.MP4", nle_path="/job/VIDEOS/BER_01.MP4",
                kind="video", track_index=1, tl_in_f=0, tl_out_f=72, src_in_s=1.0, src_out_s=4.0,
                transform=Transform(scale_pct=110.0, rotation_deg=90.0),
            ),
            TimelineClip(
                id="a1", name="BER_01.MP4", path="/job/VIDEOS/BER_01.MP4", nle_path="/job/VIDEOS/BER_01.MP4",
                kind="audio", track_index=1, tl_in_f=0, tl_out_f=72, src_in_s=1.0, src_out_s=4.0,
            ),
            # Video-only b-roll on V2 (no audio -> with_audio=False!)
            TimelineClip(
                id="v2", name="BROLL.MP4", path="/job/VIDEOS/BROLL.MP4", nle_path="/job/VIDEOS/BROLL.MP4",
                kind="video", track_index=2, tl_in_f=24, tl_out_f=72, src_in_s=3.5, src_out_s=5.5,
            ),
            # Music on A2 with ducking keyframes -> standalone audio clip
            TimelineClip(
                id="m1", name="track.wav", path="/job/trilha.wav", nle_path="/job/trilha.wav",
                kind="audio", track_index=2, tl_in_f=0, tl_out_f=72, src_in_s=0.0, src_out_s=3.0,
                audio=AudioSettings(gain_db=-12.0, keyframes=[AudioKeyframe(time_s=0.0, db=-18.0), AudioKeyframe(time_s=2.0, db=-8.0)]),
            ),
        ],
        markers=[Marker(at_s=1.0, name="B-roll", comment="Hero")],
    )

    plan = ir_to_uxp_plan(ir, target="active")
    assert plan["target"] == "active"
    # 2 video clips (v1 linked with a1, v2 video-only) + 1 standalone music = 3 placements (not 4!)
    assert len(plan["clips"]) == 3
    v1 = plan["clips"][0]
    assert v1["with_audio"] is True
    assert v1["audio_track_index"] == 1
    assert v1["scale_pct"] == 110.0 and v1["rotation_deg"] == 90.0

    v2 = plan["clips"][1]
    assert v2["with_audio"] is False
    assert v2["track_index"] == 2

    mus = plan["clips"][2]
    assert mus["kind"] == "audio"
    assert len(mus["volume_keyframes"]) == 2
    assert len(plan["markers"]) == 1


def test_uxp_timeline_to_ir_roundtrip():
    dom = {
        "sequence": "ONZE20 — JF Natal 2026 v1",
        "width": 1080,
        "height": 1920,
        "fps": 23.976,
        "clips": [
            {
                "kind": "video", "track_index": 1, "clip_index": 0,
                "name": "BER_5752.MP4", "path": "/job/VIDEOS/BER_5752.MP4",
                "tl_in_s": 0.0, "tl_out_s": 4.0, "src_in_s": 1.5, "src_out_s": 5.5,
                "enabled": True, "speed": 1.0,
            },
            {
                "kind": "audio", "track_index": 1, "clip_index": 0,
                "name": "musica.wav", "path": "/job/musica.wav",
                "tl_in_s": 0.0, "tl_out_s": 10.0, "src_in_s": 0.0, "src_out_s": 10.0,
                "enabled": True, "speed": 1.0,
            },
        ],
        "markers": [{"name": "Drop", "comment": "Refrão", "start_s": 4.0, "duration_s": 0.0}],
    }
    ir = uxp_timeline_to_ir(dom)
    assert ir.name == "ONZE20 — JF Natal 2026 v1"
    assert ir.fps == "24000/1001"
    assert len(ir.video_clips()) == 1
    assert len(ir.audio_clips()) == 1
    assert len(ir.markers) == 1
    assert ir.duration_s > 9.9
