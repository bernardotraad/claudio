"""Regression tests for v2.2.0 audit fixes & v1 parity (FK indexing, CUDA fallback, language auto, sidecars, snap_cut, selects, music_plan)."""
from __future__ import annotations

import math
import struct
import sys
import types
import wave
from pathlib import Path

import numpy as np
import pytest

from claudio import config
from claudio.dsp import music, takes
from claudio.media import indexer, sidecars, stt
from claudio.media.probe import MediaInfo
from claudio.media.store import JobStore


def _write_sine_wav(path: Path, dur_s: float = 2.0, freq: float = 440.0, sr: int = 16000) -> Path:
    n = int(dur_s * sr)
    frames = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2.0 * math.pi * freq * i / sr))
        frames.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))
    return path


def test_first_time_index_clip_persists_words_without_fk_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Critical FK fix: a brand-new clip MUST persist transcribed words on its VERY FIRST indexing pass."""
    job = tmp_path / "job"
    brutos = job / "BRUTOS"
    brutos.mkdir(parents=True)
    wav = _write_sine_wav(brutos / "01_jah_light.wav", dur_s=2.0)

    seen_lang: dict[str, object] = {}

    def fake_transcribe(audio_path, *, language=None, vocabulary=None, engine=None):
        seen_lang["language"] = language
        return {
            "engine": "whisper-cpu",
            "language": "en",
            "text": "we give thanks",
            "words": [
                {"w": "we", "s": 0.2, "e": 0.4, "p": 0.95},
                {"w": "give", "s": 0.45, "e": 0.7, "p": 0.96},
                {"w": "thanks", "s": 0.75, "e": 1.1, "p": 0.97},
            ],
        }

    monkeypatch.setattr(stt, "transcribe", fake_transcribe)
    store = JobStore(job)
    rec = indexer.index_clip(wav, store)

    # Language defaulted to None (auto-detect, NOT hardcoded 'pt')!
    assert seen_lang["language"] is None
    assert rec["stt_error"] is None
    assert rec["stt_engine"] == "whisper-cpu"
    assert rec["speech"]["language"] == "en"
    assert rec["speech"]["n_words"] == 3

    saved_words = store.get_words(rec["clip_id"])
    assert [w["w"] for w in saved_words] == ["we", "give", "thanks"]
    # FTS5 speech search must immediately find it on 1st pass
    hits = store.search_speech("thanks")
    assert len(hits) == 1 and hits[0]["clip"] == "01_jah_light.wav"


def test_whisper_cuda_inference_failure_falls_back_to_cpu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """If CUDA succeeds at model load but explodes during inference (missing cuBLAS DLL), fall back cleanly to CPU int8."""
    wav = _write_sine_wav(tmp_path / "sample.wav", dur_s=1.0)
    monkeypatch.setattr(config, "IS_MAC", False)
    monkeypatch.setenv("CLAUDIO_GPU", "1")
    monkeypatch.setenv("CLAUDIO_WHISPER_BATCH", "1")

    calls: list[tuple[str, str]] = []

    class FakeWord:
        def __init__(self, word: str, start: float, end: float):
            self.word, self.start, self.end, self.probability = word, start, end, 0.95

    class FakeSeg:
        def __init__(self, text: str, words: list[FakeWord]):
            self.text, self.words = text, words

    class FakeModel:
        def __init__(self, _name: str, device: str, compute_type: str):
            self.device = device
            calls.append((device, compute_type))

        def transcribe(self, _path: str, **_kw):
            if self.device == "cuda":
                def _boom():
                    raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
                    yield  # pragma: no cover
                return _boom(), types.SimpleNamespace(language="pt")
            return iter([FakeSeg("funcionou na cpu", [FakeWord("funcionou", 0.1, 0.5)])]), types.SimpleNamespace(language="pt")

    fake_fw = types.SimpleNamespace(WhisperModel=FakeModel, BatchedInferencePipeline=None)
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_fw)
    monkeypatch.setattr(stt, "preload_cuda_libs", lambda: [])

    res = stt.transcribe_whisper(wav, language="auto")
    assert calls == [("cuda", "float16"), ("cpu", "int8")]
    assert res["engine"] == "whisper-cpu"
    assert "CUDA fallback->CPU" in (res.get("stt_error") or "")
    assert res["words"][0]["w"] == "funcionou"


def test_write_sidecars_and_snap_cut_and_selects_and_music_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    job = tmp_path / "job"
    brutos = job / "BRUTOS"
    brutos.mkdir(parents=True)
    clip_path = brutos / "A001.mp4"
    clip_path.write_bytes(b"fake")

    store = JobStore(job)
    info = MediaInfo(
        clip_id="cid-a001", path=str(clip_path), nle_path=str(clip_path),
        name="A001.mp4", size_bytes=1024, mtime_ns=1, duration=8.0,
        has_video=True, fps="24000/1001", width=2160, height=3840, raw_width=3840, raw_height=2160,
        rotation=90, audio_channels=2, audio_rate=48000,
    )
    store.upsert_clip(
        info,
        audio={"noise_floor_db": -52.0, "peak_db": -3.0, "clipped_ms": 0, "speech_ratio": 0.6},
        picture={"cuts_sec": [3.5]},
        speech={"language": "pt", "n_words": 6, "text_preview": "bom dia galera tudo certo"},
        stt_engine="whisper-mlx",
        indexed=True,
    )
    store.replace_words("cid-a001", [
        {"w": "bom", "s": 0.50, "e": 0.70},
        {"w": "dia", "s": 0.72, "e": 0.95},
        {"w": "galera", "s": 1.00, "e": 1.40},
        {"w": "tudo", "s": 2.20, "e": 2.50},
        {"w": "certo", "s": 2.55, "e": 2.90},
        {"w": "hoje", "s": 2.95, "e": 3.30},
    ])
    store.add_log("cid-a001", 0.5, 3.3, "Close firme olhando pra câmera", tags=["hero"], source="vlm_local")

    # 1. write_sidecars -> <clip>.md + _CLAUDIO.md
    sc = sidecars.write_sidecars(store)
    assert sc["clip_sidecars"] == 1
    assert sc["folder_indexes"] == 1
    clip_md = (brutos / "A001.md").read_text(encoding="utf-8")
    folder_md = (brutos / "_CLAUDIO.md").read_text(encoding="utf-8")
    assert "bom dia galera" in clip_md and "Close firme" in clip_md
    assert "A001.mp4" in folder_md

    # 2. snap_cut -> snaps 1.75s to the midpoint of the 1.40..2.20 pause (1.80s)
    snapped = takes.snap_cut(clip_path, 1.75, store=store, window_s=0.4)
    assert abs(snapped["snapped_s"] - 1.80) < 0.01
    assert snapped["reason"] == "pause_mid"

    # 3. make_selects_ir -> builds contiguous TimelineIR with speech selects + markers
    sel_ir, _ = takes.make_selects_ir(store, name="Selects Teste", aspect="9:16")
    assert len(sel_ir.video_clips()) >= 1
    assert len(sel_ir.markers) >= 1
    assert sel_ir.video_clips()[0].rotation_deg == 0.0
    assert sel_ir.video_clips()[0].transform.scale_pct == 50.0

    # 4. build_music_plan -> beat-aligned window + loudness-calibrated ducking keyframes
    mus_wav = _write_sine_wav(tmp_path / "track.wav", dur_s=12.0, freq=220.0)
    monkeypatch.setattr(music, "music_map", lambda p: {
        "path": str(mus_wav), "nle_path": str(mus_wav), "start": 0.0, "duration": 12.0,
        "bpm": 120.0, "beat_sec": 0.5, "beats": [i * 0.5 for i in range(24)],
        "downbeats": [i * 2.0 for i in range(6)],
        "sections": [{"start": 0.0, "end": 12.0, "level": "mid", "bars": 6}],
        "drop": 4.0, "quiet_bars": [],
    })
    plan = music.build_music_plan(mus_wav, 8.0, speech_ranges=[(0.5, 3.0), (6.0, 7.5)])
    assert plan["bpm"] == 120.0
    assert len(plan["keyframes"]) >= 4
    assert plan["under_speech_db"] < plan["open_db"]
