"""Unit tests for the 3 editorial-quality upgrades:
  1. Ollama WoL/HA + gpu_check + 2x2 VLM curation (gemma4:12b default, think=False)
  2. Sliding-window DSP b-roll curation (trims shaky heads/tails, absolute focus floor, VLM fusion)
  3. J/L-cuts, Alternates track + markers, editorial grammar warnings, and Cut-Edge Strip (IN/MID/OUT)
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest import mock

import numpy as np

from claudio.dsp import takes
from claudio.extras import ollama_wol
from claudio.media import describe, indexer, visual
from claudio.media.store import JobStore
from claudio.timeline.ir import TimelineClip, TimelineIR
from claudio.timeline.validate import editorial_warnings, prepare_and_validate


def _make_test_mp4(path: Path, seconds: float = 4.0, color: str = "blue") -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        check=True,
    )
    return path


def test_ollama_defaults_to_gemma4_12b_and_detects_vram_spill(monkeypatch):
    monkeypatch.delenv("CLAUDIO_VLM_MODEL", raising=False)
    monkeypatch.delenv("CLAUDIO_LLM_MODEL", raising=False)
    assert ollama_wol.default_model("vlm") == "gemma4:12b"
    assert ollama_wol.default_model("llm") == "gemma4:12b"

    fake_ps = {
        "models": [{"name": "gemma4:12b", "size": 8_000_000_000, "size_vram": 6_000_000_000}]
    }
    with mock.patch.object(ollama_wol, "_req", return_value=fake_ps):
        warn = ollama_wol.gpu_check("gemma4:12b")
        assert warn is not None and "25%" in warn

    fake_ps_ok = {
        "models": [{"name": "gemma4:12b", "size": 8_000_000_000, "size_vram": 8_000_000_000}]
    }
    with mock.patch.object(ollama_wol, "_req", return_value=fake_ps_ok):
        assert ollama_wol.gpu_check("gemma4:12b") is None


def test_broll_subwindows_trims_shaky_edges_and_rejects_all_blurry_clip():
    # 1. Clip with 2s shaky camera lift + 4s steady sharp middle + 2s whip-pan exit (at 6 fps = 48 samples)
    fps = 6
    n = 48
    ts = np.arange(n, dtype=np.float32) / fps
    q = np.zeros((n, 9), dtype=np.float32)
    q[:, 0] = ts
    q[:, 1] = 180.0   # sharp global
    q[:, 8] = 220.0   # sharp center
    q[:, 2] = 110.0   # luma
    # Shaky head [0..12) and whip-pan tail [36..48): alternating high dx/dy spikes (high jerk!)
    for i in list(range(0, 12)) + list(range(36, 48)):
        q[i, 5] = 14.0 if i % 2 == 0 else -14.0
        q[i, 6] = 8.0 if i % 2 == 0 else -8.0
    # Smooth slow pan in the clean middle [12..36): constant dx = +2.5 -> low jerk!
    q[12:36, 5] = 2.5
    q[12:36, 6] = 0.0

    res = takes.broll_windows(q, cuts_sec=[], min_len=1.5)
    assert len(res["windows"]) == 1
    w = res["windows"][0]
    # Must have trimmed off the bad head (>= 2.0s) and bad tail (<= 6.0s)
    assert w["s"] >= 2.1 and w["e"] <= 5.9
    assert w["camera"] == "pan_r"
    assert w["trimmed_edges"] is True

    # 2. All-blurry clip: sharp=4.0 everywhere -> sharp/p90 == 1.0, MUST still be rejected by abs_sharp_min!
    q_blur = q.copy()
    q_blur[:, 1] = 4.0
    q_blur[:, 8] = 3.5
    q_blur[:, 5] = 0.0
    q_blur[:, 6] = 0.0
    res_blur = takes.broll_windows(q_blur, cuts_sec=[], min_len=1.5)
    assert res_blur["windows"] == []
    assert res_blur["rejected"] and "soft" in res_blur["rejected"][0]["reasons"]

    # 3. VLM fusion: reject a window flagged as desfocado / nota 2, promote hero (nota 5)
    vlm_bad = [{"s": 2.0, "e": 6.0, "rating": 2, "tags": ["vlm_local", "desfocado", "medio"], "text": "fora de foco"}]
    res_vlm_bad = takes.broll_windows(q, cuts_sec=[], min_len=1.5, vlm_logs=vlm_bad)
    assert res_vlm_bad["windows"] == []
    assert any("vlm:desfocado" in r["reasons"] for r in res_vlm_bad["rejected"])

    vlm_hero = [{"s": 2.0, "e": 6.0, "rating": 5, "tags": ["vlm_local", "nitido", "detalhe", "hero"], "text": "mãos no violão"}]
    res_vlm_hero = takes.broll_windows(q, cuts_sec=[], min_len=1.5, vlm_logs=vlm_hero)
    assert len(res_vlm_hero["windows"]) == 1
    assert res_vlm_hero["windows"][0]["hero"] is True
    assert res_vlm_hero["windows"][0]["shot_scale"] == "detalhe"


def test_describe_2x2_vlm_curation_caches_and_writes_jobstore(tmp_path: Path):
    vid = _make_test_mp4(tmp_path / "take1.mp4", seconds=4.0)
    store = JobStore(tmp_path / "job")
    indexer.index_clip(vid, store, skip_stt=True)

    calls = {"n": 0}

    def fake_vlm(jpeg_bytes: bytes, prompt: str, schema: dict):
        calls["n"] += 1
        assert len(jpeg_bytes) > 500
        assert "ring light" in prompt.lower()
        return {
            "descricao": "Padrão de teste colorido sem pessoas visíveis.",
            "enquadramento": "aberto",
            "lugar": "estúdio",
            "luz": "interna",
            "foco_sujeito": "nitido",
            "estabilidade": "cravado",
            "acao": "contagem de quadros",
            "pessoas_visiveis": False,
            "nota_editorial": 5,
            "melhor_quadro": 2,
        }

    rep1 = describe.describe_job(store, evaluator=fake_vlm, wake=False)
    assert rep1["ok"] is True
    assert rep1["clips_curated"] == 1
    assert rep1["total_heroes"] == 1
    assert calls["n"] == 1

    # Second run must hit vlm_v2.json cache (0 extra VLM calls)
    rep2 = describe.describe_job(store, evaluator=fake_vlm, wake=False)
    assert rep2["clips_curated"] == 1
    assert calls["n"] == 1

    clip = store.list_clips(indexed_only=True)[0]
    logs = store.get_logs(clip["clip_id"])
    assert len(logs) == 1 and logs[0]["rating"] == 5 and "hero" in logs[0]["tags"]


def test_jl_cuts_alternates_editorial_warnings_and_cut_edge_strip(tmp_path: Path):
    v1 = _make_test_mp4(tmp_path / "shot1.mp4", seconds=4.0)
    v2 = _make_test_mp4(tmp_path / "shot2.mp4", seconds=4.0)
    v3 = _make_test_mp4(tmp_path / "shot3.mp4", seconds=4.0)

    edit = {
        "name": "Upgrade Test",
        "aspect": "16:9",
        "fps": "24/1",
        "pace": "medium",
        "shots": [
            {
                "path": str(v1), "in": 0.5, "out": 2.5, "audio": "dialogue",
                "audio_tail_s": 0.5, "shot_scale": "aberto", "camera_motion": "pan_l",
                "alternates": [{"path": str(v3), "in": 0.5, "out": 2.5, "why": "ângulo mais aberto"}],
            },
            {
                "path": str(v2), "in": 1.0, "out": 3.0, "audio": "dialogue",
                "audio_lead_s": 0.5, "shot_scale": "aberto", "camera_motion": "pan_r",
            },
            {
                "path": str(v3), "in": 0.5, "out": 2.5, "audio": "dialogue",
                "shot_scale": "aberto", "camera_motion": "static",
            },
        ],
    }
    ir, _ = takes.fit_edit_to_ir(edit)
    ir_clean, vrep = prepare_and_validate(ir)
    # J/L-cut split audio MUST route cleanly to non-overlapping audio lanes (0 structural errors!)
    assert vrep.ok is True, vrep.errors

    # Verify split audio tracks & disabled alternate track + cyan marker
    a_clips = ir_clean.audio_clips()
    assert len(a_clips) == 3
    assert any(c.meta.get("l_cut_s") == 0.5 for c in a_clips)
    assert any(c.meta.get("j_cut_s") == 0.5 for c in a_clips)
    assert len({c.track_index for c in a_clips}) >= 2  # overlapped J/L audio split across A1/A2

    alts = [c for c in ir_clean.video_clips() if not c.enabled]
    assert len(alts) == 1 and alts[0].track_index >= 2
    assert any(m.color == "cyan" and "Alternativa" in m.name for m in ir_clean.markers)

    # Editorial warnings must catch pan_l -> pan_r motion clash AND 3 consecutive 'aberto' shots!
    ew = editorial_warnings(ir_clean)
    codes = {i.code for i in ew}
    assert "motion_clash" in codes
    assert "monotone_scale" in codes

    # Cut-Edge Strip (IN · MID · OUT) renders cleanly
    strip = visual.cut_edge_strip(ir_clean)
    assert strip.width >= 240 * 3 and strip.height > 100
