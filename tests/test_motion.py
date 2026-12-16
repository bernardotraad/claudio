"""Phase 3 tests: self-contained motion runtime, RGBA PNG-in-MOV alpha patching, voiceover retime/cleanup, MOGRT plan."""
from __future__ import annotations

import json
import struct
import wave
from pathlib import Path

import numpy as np
from PIL import Image

from claudio.motion import captions_render, mogrt, renderer, voiceover


def test_build_html_self_contained_with_zero_external_deps(tmp_path: Path):
    html = renderer.build_html("const DUR = 3.0;\nfunction seek(t) {}", tmp_path / "ov")
    txt = html.read_text(encoding="utf-8")
    assert "Captions(stage" in txt or "function Captions(" in txt
    assert "LowerThird" in txt
    assert "EndCard" in txt
    assert "const DUR = 3.0;" in txt


def test_png_in_mov_alpha_header_is_patched_to_32bit(tmp_path: Path):
    frames = tmp_path / "frames"
    frames.mkdir()
    for i in range(4):
        im = Image.new("RGBA", (64, 64), (255, 0, 128, 128))
        im.save(frames / f"{i:06d}.png")
    mov = tmp_path / "alpha.mov"
    renderer.encode_png_mov(frames, "24000/1001", mov)
    assert mov.is_file() and mov.stat().st_size > 200

    # Verify stsd PNG entry depth byte is 0x0020 (32-bit RGBA)
    data = mov.read_bytes()
    stsd = data.find(b"stsd")
    assert stsd > 0
    e = stsd + 12
    kind = data[e + 4 : e + 8]
    assert kind == b"png "
    depth_at = e + 8 + 6 + 2 + 16 + 4 + 4 + 4 + 4 + 2 + 32
    depth = struct.unpack(">H", data[depth_at : depth_at + 2])[0]
    assert depth == 32


def test_voiceover_alignment_retime_and_gap_cleaning(tmp_path: Path):
    spoken = voiceover.apply_pronunciation("Na INC você encontra", {"INC": "Ink"})
    assert spoken == "Na Ink você encontra"

    old_w = [
        {"w": "Bem-vindo", "s": 0.0, "e": 0.6},
        {"w": "ao", "s": 0.6, "e": 0.8},
        {"w": "recital", "s": 2.0, "e": 2.6},
    ]
    new_w = [
        {"w": "Bem-vindo", "s": 0.0, "e": 0.6},
        {"w": "ao", "s": 0.6, "e": 0.8},
        {"w": "recital", "s": 3.2, "e": 3.8},
    ]
    clips = [
        {"label": "abertura", "start": 0.0, "end": 1.8},
        {"label": "piano", "start": 1.8, "end": 4.0},
    ]
    plan = voiceover.retime_plan(old_w, new_w, clips, fps="24/1")
    # Second clip anchored on "recital" moved from ~1.8s to ~3.0s (+1.2s shift)
    assert abs(plan["clips"][1]["new_start"] - 3.0) < 0.05

    # Clean click in a 1.0s pause between two words
    sr = 48000
    x = np.zeros(sr * 3, np.float32)
    x[int(0.1 * sr) : int(0.5 * sr)] = 0.25  # word 1
    x[int(1.0 * sr) : int(1.05 * sr)] = 0.6  # mouth click in pause!
    x[int(1.6 * sr) : int(2.2 * sr)] = 0.25  # word 2
    wav = tmp_path / "take.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes((x * 32767).astype(np.int16).tobytes())
    wp = tmp_path / "take_words.json"
    wp.write_text(json.dumps([{"w": "Olá", "s": 0.1, "e": 0.5}, {"w": "mundo", "s": 1.6, "e": 2.2}]), encoding="utf-8")

    res = voiceover.clean_narration_gaps(wav, wp)
    assert res["gaps_cleaned"] == 1
    with wave.open(res["audio"], "rb") as wf:
        out_x = np.frombuffer(wf.readframes(wf.getnframes()), np.int16).astype(np.float32) / 32768.0
    # Click at t=1.02s was silenced; word 1 at t=0.3s stayed intact
    assert np.abs(out_x[int(1.0 * sr) : int(1.05 * sr)]).max() < 0.01
    assert np.abs(out_x[int(0.2 * sr) : int(0.4 * sr)]).max() > 0.2


def test_mogrt_plan_and_srt_roundtrip(tmp_path: Path):
    cues = [{"s": 0.5, "e": 2.1, "text": "Olá mundo"}, {"s": 2.2, "e": 4.0, "text": "R$ 750"}]
    plan_res = mogrt.build_mogrt_plan(cues, mogrt_path="/tmp/fake.mogrt", style="social", out_plan=tmp_path / "plan.json")
    assert plan_res["blocks"] == 2
    data = json.loads(Path(plan_res["plan"]).read_text(encoding="utf-8"))
    assert data["kind"] == "mogrt_plan" and len(data["blocks"]) == 2

    from claudio.timeline.prproj import write_srt
    srt_p = write_srt(cues, tmp_path / "out.srt")
    parsed = captions_render.parse_srt(srt_p)
    assert len(parsed) == 2
    assert parsed[1]["text"] == "R$ 750"
