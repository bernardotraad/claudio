"""Phase 2 DSP tests: captions DP, cleanup ripple/crossfades, stereo layout, SFX, music beats + long sync, multicam, QC."""
from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from claudio.dsp import captions, cleanup, multicam, music, qc, sfx, stereo, takes
from claudio.timeline.ir import AudioSettings, TimelineClip, TimelineIR


def _write_wav(path: Path, data: np.ndarray, sr: int = 16000) -> Path:
    ch = 1 if data.ndim == 1 else data.shape[1]
    pcm = (np.clip(data, -1.0, 1.0) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def test_captions_dp_never_splits_currency_or_ends_on_glue():
    words = [
        {"w": "Ação.", "s": 0.1, "e": 0.4},
        {"w": "Eu", "s": 0.9, "e": 1.05},
        {"w": "Eu", "s": 1.1, "e": 1.25},
        {"w": "pago", "s": 1.26, "e": 1.55},
        {"w": "R$", "s": 1.56, "e": 1.70},
        {"w": "750", "s": 1.71, "e": 2.10},
        {"w": "por", "s": 2.15, "e": 2.30},
        {"w": "mês", "s": 2.31, "e": 2.65},
        {"w": "na", "s": 2.70, "e": 2.82},
        {"w": "cidade", "s": 2.83, "e": 3.20},
        {"w": "de", "s": 3.21, "e": 3.32},
        {"w": "Juiz", "s": 3.33, "e": 3.60},
        {"w": "de", "s": 3.61, "e": 3.70},
        {"w": "Fora.", "s": 3.71, "e": 4.10},
    ]
    cleaned = captions.clean_for_reading(words)
    texts = [w["w"] for w in cleaned]
    assert "Ação." not in texts
    assert texts[:2] == ["Eu", "pago"]  # stammer removed

    grouped = captions.amounts_at_once(cleaned)
    r_idx = next(i for i, w in enumerate(grouped) if w["w"] == "R$")
    assert grouped[r_idx]["s"] == grouped[r_idx + 1]["s"]
    assert grouped[r_idx]["e"] == grouped[r_idx + 1]["e"]

    cues = captions.build_cues(grouped, max_chars=24, lines=1, fps="24000/1001")
    assert len(cues) >= 2
    for c in cues[:-1]:
        last_word = c["text"].split()[-1].lower().strip(".,?!")
        assert last_word not in ("de", "na", "por", "r$")


def test_cleanup_removes_pauses_fillers_and_notes_with_crossfades():
    ir = TimelineIR(
        name="Depoimento",
        fps="30/1",
        width=1080,
        height=1920,
        clips=[
            TimelineClip(
                id="v1", name="Fala", path="/media/fala.mp4", kind="video",
                track_index=1, tl_in_f=0, tl_out_f=300, src_in_s=0.0, src_out_s=10.0,
                src_fps="30/1", src_duration_s=10.0, src_width=1080, src_height=1920,
                linked_group="g1",
            ),
            TimelineClip(
                id="a1", name="Fala", path="/media/fala.mp4", kind="audio",
                track_index=1, tl_in_f=0, tl_out_f=300, src_in_s=0.0, src_out_s=10.0,
                src_fps="30/1", src_duration_s=10.0, audio_channels=2,
                audio=AudioSettings(role="dialogue"), linked_group="g1",
            ),
            TimelineClip(
                id="m1", name="Song", path="/media/song.wav", kind="audio",
                track_index=2, tl_in_f=0, tl_out_f=300, src_in_s=0.0, src_out_s=10.0,
                src_duration_s=60.0, audio_channels=2,
                audio=AudioSettings(role="music", gain_db=-16.0),
            ),
        ],
    )
    spans = [{
        "a": 0.0, "b": 10.0, "path": "/media/fala.mp4", "off": 0.0,
        "words": [
            {"w": "Ação.", "s": 0.2, "e": 0.5},
            {"w": "Olá", "s": 1.2, "e": 1.5},
            {"w": "pessoal,", "s": 1.55, "e": 2.0},
            {"w": "ãh", "s": 2.3, "e": 2.6},
            {"w": "tudo", "s": 4.2, "e": 4.5},
            {"w": "bem?", "s": 4.55, "e": 5.0},
            {"w": "Editor,", "s": 6.0, "e": 6.4},
            {"w": "corta", "s": 6.45, "e": 6.8},
            {"w": "isso", "s": 6.85, "e": 7.1},
            {"w": "Vamos", "s": 8.2, "e": 8.6},
            {"w": "lá.", "s": 8.65, "e": 9.0},
        ],
    }]
    new_ir, rep = cleanup.apply_clean_speech(ir, spans, pace="apertado", zoom=True, crossfade=True)
    assert rep["removed_s"] > 3.0
    assert rep["pauses_cut"] >= 1
    assert len(rep["fillers_cut"]) == 1
    assert len(rep["notes_cut"]) >= 1
    assert rep["crossfades"] > 0
    assert rep["music_tracks_kept"] == ["A2"]
    # Music track stayed one unbroken clip trimmed to new duration
    music_clips = [c for c in new_ir.audio_clips() if c.track_index == 2]
    assert len(music_clips) == 1
    assert music_clips[0].tl_out_f < 300


def test_stereo_layout_and_fix_on_synthetic_wavs(tmp_path: Path):
    sr = 16000
    t = np.arange(sr * 2) / sr
    sig = 0.2 * np.sin(2 * np.pi * 440 * t)
    rng = np.random.default_rng(42)

    lav_path = _write_wav(tmp_path / "lav.wav", np.column_stack([sig, np.zeros_like(sig)]), sr)
    stereo_path = _write_wav(tmp_path / "st.wav", np.column_stack([sig, sig * 0.95]), sr)
    twomic_path = _write_wav(tmp_path / "mics.wav", np.column_stack([rng.normal(0, 0.1, len(t)), rng.normal(0, 0.1, len(t))]), sr)

    assert stereo.analyze_channel_layout(str(lav_path), 0, 2)["kind"] == "one_side"
    assert stereo.analyze_channel_layout(str(stereo_path), 0, 2)["kind"] == "stereo"
    assert stereo.analyze_channel_layout(str(twomic_path), 0, 2)["kind"] == "two_mics"

    ir = TimelineIR(
        name="Test", fps="30/1", width=1920, height=1080,
        clips=[
            TimelineClip(id="a1", name="Lav", path=str(lav_path), kind="audio", track_index=1, tl_in_f=0, tl_out_f=60, src_in_s=0.0, src_out_s=2.0, audio_channels=2),
        ],
    )
    fixed, rep = stereo.apply_stereo_fix(ir, normalize=True)
    assert len(rep["made_dual_mono"]) == 1
    assert fixed.clips[0].audio.layout == "dual_mono"
    assert fixed.clips[0].audio.channel_override == 1


def test_sfx_synthesis_and_placement_on_ir(tmp_path: Path):
    ir = TimelineIR(
        name="Social", fps="30/1", width=1080, height=1920,
        clips=[
            TimelineClip(id="v1", name="A", path="/m/a.mp4", kind="video", track_index=1, tl_in_f=0, tl_out_f=150, src_in_s=0, src_out_s=5),
            TimelineClip(id="v2", name="B", path="/m/b.mp4", kind="video", track_index=2, tl_in_f=45, tl_out_f=90, src_in_s=0, src_out_s=1.5),
            TimelineClip(id="a1", name="A", path="/m/a.mp4", kind="audio", track_index=1, tl_in_f=0, tl_out_f=150, src_in_s=0, src_out_s=5),
        ],
    )
    words = [{"w": "apenas", "s": 0.5, "e": 0.8}, {"w": "R$", "s": 3.2, "e": 3.4}, {"w": "750", "s": 3.4, "e": 3.8}]
    new_ir, rep = sfx.apply_sfx(ir, words=words, dest_dir=tmp_path / "sfx")
    assert rep["whooshes"] == 1
    assert rep["pops"] >= 1
    assert rep["sfx_track"] == "A2"
    assert len([c for c in new_ir.audio_clips() if c.track_index == 2]) >= 2


def test_music_beat_tracking_and_unlimited_sync_audio(tmp_path: Path):
    # 1. Synthetic 128 BPM click track
    sr = 22050
    dur = 12.0
    x = np.zeros(int(sr * dur), np.float32)
    step = 60.0 / 128.0
    t = 0.25
    while t < dur - 0.1:
        idx = int(t * sr)
        burst = np.hanning(400) * np.sin(2 * np.pi * 1000 * np.arange(400) / sr)
        x[idx : idx + 400] += burst * 0.8
        t += step
    click_wav = _write_wav(tmp_path / "click128.wav", x, sr)
    mm = music.music_map(click_wav)
    assert abs(mm["bpm"] - 128.0) < 2.0

    # 2. Long recorder sync beyond v1's 120s limit (clip placed at t = 210.0 s inside 240 s recorder!)
    sr8 = 8000
    rng = np.random.default_rng(123)
    recorder = rng.normal(0, 0.01, sr8 * 240).astype(np.float32)
    # Create a distinctive bursty 12s clip
    clip = np.zeros(sr8 * 12, np.float32)
    for sec in (0.5, 1.3, 2.7, 3.1, 4.9, 6.2, 7.8, 9.4, 10.6):
        k = int(sec * sr8)
        clip[k : k + 1200] = rng.normal(0, 0.4, 1200)
    recorder[210 * sr8 : 222 * sr8] += clip
    rec_wav = _write_wav(tmp_path / "rec_240s.wav", recorder, sr8)
    cam_wav = _write_wav(tmp_path / "cam_clip.wav", clip, sr8)

    res = music.sync_audio(cam_wav, rec_wav)
    assert res["reliable"] is True
    assert abs(res["offset_sec"] - 210.0) < 0.02


def test_qc_catches_flash_gap_muffled_and_wrong_platform(tmp_path: Path):
    sr = 48000
    t = np.arange(sr * 2) / sr
    # Pure 200 Hz tone = zero energy above 3 kHz -> muffled!
    muffled = 0.2 * np.sin(2 * np.pi * 200 * t)
    muf_wav = _write_wav(tmp_path / "muf.wav", np.column_stack([muffled, muffled]), sr)

    ir = TimelineIR(
        name="Bad Cut", fps="30/1", width=1920, height=1080,
        clips=[
            TimelineClip(id="v1", name="Flash", path=str(muf_wav), kind="video", track_index=1, tl_in_f=0, tl_out_f=2, src_in_s=0, src_out_s=0.06, src_duration_s=2.0),
            TimelineClip(id="v2", name="AfterGap", path=str(muf_wav), kind="video", track_index=1, tl_in_f=30, tl_out_f=90, src_in_s=0, src_out_s=2.0, src_duration_s=2.0),
            TimelineClip(id="a1", name="MuffledVoice", path=str(muf_wav), kind="audio", track_index=1, tl_in_f=0, tl_out_f=60, src_in_s=0, src_out_s=2.0, src_duration_s=2.0),
        ],
    )
    report = qc.qc_timeline(ir, platform="reels", check_audio_files=True)
    names = [i["issue"] for i in report["issues"]]
    assert "flash frame" in names
    assert "buraco na imagem (preto)" in names
    assert "voz abafada" in names
    assert any("Instagram Reels" in n for n in names)


def test_takes_report_prefers_last_and_penalizes_criticized():
    words = [
        {"w": "Bem-vindo", "s": 0.0, "e": 0.5, "p": 0.9},
        {"w": "ao", "s": 0.5, "e": 0.6, "p": 0.9},
        {"w": "nosso", "s": 0.6, "e": 0.9, "p": 0.9},
        {"w": "espaço", "s": 0.9, "e": 1.3, "p": 0.9},
        {"w": "errei", "s": 1.4, "e": 1.7, "p": 0.9},
        {"w": "Bem-vindo", "s": 3.0, "e": 3.5, "p": 0.95},
        {"w": "ao", "s": 3.5, "e": 3.6, "p": 0.95},
        {"w": "nosso", "s": 3.6, "e": 3.9, "p": 0.95},
        {"w": "espaço", "s": 3.9, "e": 4.3, "p": 0.95},
        {"w": "novo.", "s": 4.3, "e": 4.7, "p": 0.95},
    ]
    rep = takes.takes_report(words)
    assert len(rep["groups"]) == 1
    assert rep["groups"][0]["winner"]["s"] == 3.0
