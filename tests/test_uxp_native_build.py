"""Tests for zero-XML native Premiere UXP timeline build & read conversion."""
from __future__ import annotations

from claudio.media.probe import MediaInfo
from claudio.timeline.ir import (
    AudioKeyframe,
    AudioSettings,
    Marker,
    TimelineClip,
    TimelineIR,
    Transform,
    populate_clip_from_media,
)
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


def _fake_info(name: str, *, width: int, height: int, raw_w: int, raw_h: int, rotation: int = 0, is_still: bool = False) -> MediaInfo:
    return MediaInfo(
        clip_id=f"cid-{name}",
        path=f"/job/VIDEOS/{name}",
        nle_path=f"/job/VIDEOS/{name}",
        name=name,
        size_bytes=1024,
        mtime_ns=1,
        duration=0.0 if is_still else 10.0,
        has_video=True,
        is_still=is_still,
        fps="60000/1001" if not is_still else None,
        width=width,
        height=height,
        raw_width=raw_w,
        raw_height=raw_h,
        rotation=rotation,
    )


def test_native_rotation_and_scale_rules_for_vertical_timeline():
    # 1. 4K vertical clip shot vertically (MP4 rotation=90 -> Premiere already shows it upright 2160x3840)
    #    -> NO rotation (0°), scale 50% for 1080x1920 timeline!
    v4k = populate_clip_from_media(
        TimelineClip(id="v1", name="BER_5833.MP4", path="/job/VIDEOS/BER_5833.MP4", tl_in_f=0, tl_out_f=24),
        _fake_info("BER_5833.MP4", width=2160, height=3840, raw_w=3840, raw_h=2160, rotation=90),
        1080, 1920,
        rotate_horizontal=True,
    )
    assert v4k.rotation_deg == 0.0
    assert v4k.transform is not None
    assert v4k.transform.rotation_deg == 0.0
    assert v4k.transform.scale_pct == 50.0

    # 2. 1080p vertical clip shot vertically -> NO rotation (0°), scale 100%
    v1080 = populate_clip_from_media(
        TimelineClip(id="v2", name="VERT_HD.MP4", path="/job/VIDEOS/VERT_HD.MP4", tl_in_f=24, tl_out_f=48),
        _fake_info("VERT_HD.MP4", width=1080, height=1920, raw_w=1920, raw_h=1080, rotation=90),
        1080, 1920,
        rotate_horizontal=True,
    )
    assert v1080.rotation_deg == 0.0
    assert v1080.transform is not None
    assert v1080.transform.rotation_deg == 0.0
    assert v1080.transform.scale_pct == 100.0

    # 3. 4K horizontal clip (3840x2160, rotation=0) on 1080x1920 vertical timeline
    #    -> rotation 90° + scale 50% (rotated 2160x3840 fills 1080x1920 cleanly!)
    h4k = populate_clip_from_media(
        TimelineClip(id="v3", name="BER_6473.MP4", path="/job/VIDEOS/BER_6473.MP4", tl_in_f=48, tl_out_f=72),
        _fake_info("BER_6473.MP4", width=3840, height=2160, raw_w=3840, raw_h=2160, rotation=0),
        1080, 1920,
        rotate_horizontal=True,
    )
    assert h4k.rotation_deg == 90.0
    assert h4k.transform is not None
    assert h4k.transform.rotation_deg == 90.0
    assert h4k.transform.scale_pct == 50.0

    # 4. 1080p horizontal clip (1920x1080, rotation=0) on 1080x1920 vertical timeline
    #    -> rotation 90° + scale 100%
    h1080 = populate_clip_from_media(
        TimelineClip(id="v4", name="HORIZ_HD.MP4", path="/job/VIDEOS/HORIZ_HD.MP4", tl_in_f=72, tl_out_f=96),
        _fake_info("HORIZ_HD.MP4", width=1920, height=1080, raw_w=1920, raw_h=1080, rotation=0),
        1080, 1920,
        rotate_horizontal=True,
    )
    assert h1080.rotation_deg == 90.0
    assert h1080.transform is not None
    assert h1080.transform.rotation_deg == 90.0
    assert h1080.transform.scale_pct == 100.0

    # 5. Horizontal clip with rotate_horizontal=False -> upright crop (0° rot, 88.89% scale)
    h4k_crop = populate_clip_from_media(
        TimelineClip(id="v5", name="TALK.MP4", path="/job/VIDEOS/TALK.MP4", tl_in_f=96, tl_out_f=120),
        _fake_info("TALK.MP4", width=3840, height=2160, raw_w=3840, raw_h=2160, rotation=0),
        1080, 1920,
        rotate_horizontal=False,
    )
    assert h4k_crop.rotation_deg == 0.0
    assert h4k_crop.transform is not None
    assert abs(h4k_crop.transform.scale_pct - 88.89) < 0.05

    # 6. Wide still/logo is NEVER auto-rotated even when rotate_horizontal=True
    logo = populate_clip_from_media(
        TimelineClip(id="s1", name="LOGO.png", path="/job/LOGO.png", kind="still", track_index=2, tl_in_f=0, tl_out_f=72, fit_mode="contain"),
        _fake_info("LOGO.png", width=2000, height=1000, raw_w=2000, raw_h=1000, is_still=True),
        1080, 1920,
        rotate_horizontal=True,
    )
    assert logo.rotation_deg == 0.0
    assert logo.transform is not None
    assert logo.transform.rotation_deg == 0.0

    # Verify UXP native plan carries the exact resolved values
    ir = TimelineIR(name="Test", width=1080, height=1920, fps="24000/1001", clips=[v4k, h4k])
    plan = ir_to_uxp_plan(ir, target="active")
    assert plan["clips"][0]["rotation_deg"] == 0.0 and plan["clips"][0]["scale_pct"] == 50.0
    assert plan["clips"][1]["rotation_deg"] == 90.0 and plan["clips"][1]["scale_pct"] == 50.0


def test_uxp_timeline_to_ir_respects_25fps_and_infers_25fps_when_fps_null():
    # Exact 25 fps cuts (0.04s per frame -> 1.04s=26f, 2.12s=53f, 3.36s=84f, 4.68s=117f — none are 24fps frames!)
    clips_25 = [
        {"kind": "video", "track_index": 1, "clip_index": 0, "name": "C1.mp4", "path": "/job/C1.mp4", "tl_in_s": 0.0, "tl_out_s": 1.04, "src_in_s": 0.0, "src_out_s": 1.04},
        {"kind": "video", "track_index": 1, "clip_index": 1, "name": "C2.mp4", "path": "/job/C2.mp4", "tl_in_s": 1.04, "tl_out_s": 2.12, "src_in_s": 0.0, "src_out_s": 1.08},
        {"kind": "video", "track_index": 1, "clip_index": 2, "name": "C3.mp4", "path": "/job/C3.mp4", "tl_in_s": 2.12, "tl_out_s": 3.36, "src_in_s": 0.0, "src_out_s": 1.24},
        {"kind": "video", "track_index": 1, "clip_index": 3, "name": "C4.mp4", "path": "/job/C4.mp4", "tl_in_s": 3.36, "tl_out_s": 4.68, "src_in_s": 0.0, "src_out_s": 1.32},
    ]
    # Explicit fps=25 from UXP getTimebase()/getSettings()
    ir_explicit = uxp_timeline_to_ir({"sequence": "Reggae 25", "width": 3840, "height": 2160, "fps": 25, "clips": clips_25})
    assert ir_explicit.fps == "25"
    assert ir_explicit.clips[0].tl_out_f == 26
    assert ir_explicit.metadata == {}

    # Fallback when fps is null: infers exact 25 fps from cut grid instead of silently assuming 24!
    ir_inferred = uxp_timeline_to_ir({"sequence": "Reggae 25", "width": 3840, "height": 2160, "fps": None, "clips": clips_25})
    assert ir_inferred.fps == "25"
    assert ir_inferred.clips[0].tl_out_f == 26
    assert ir_inferred.metadata.get("fps_inferred") is True


def test_overlays_inherits_live_premiere_25fps_4k_format(monkeypatch):
    from claudio.daemon import mcp_server

    monkeypatch.setattr(
        mcp_server,
        "_daemon_rpc",
        lambda method, params=None, timeout=60.0: {"fps": "25", "frame_size": "3840x2160"},
    )
    fps_s, ar, sz = mcp_server._live_premiere_format()
    assert fps_s == "25"
    assert ar == "16x9"
    assert sz == (3840, 2160)
