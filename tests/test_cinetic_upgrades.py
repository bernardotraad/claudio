"""Tests for the 5 Cinetic-inspired upgrades: master QC + mono fold-down, visual pace, SFX onset alignment, kinetic overlays, and motion/punch-in learning."""
from __future__ import annotations

import subprocess
import wave
from pathlib import Path

import numpy as np

from claudio.dsp import master_qc, sfx
from claudio.knowledge import learn
from claudio.motion import renderer


def _write_stereo_wav(path: Path, left: np.ndarray, right: np.ndarray, sr: int = 48000) -> None:
    inter = np.empty(len(left) * 2, dtype=np.float32)
    inter[0::2] = left
    inter[1::2] = right
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(inter, -1.0, 1.0) * 32767).astype(np.int16).tobytes())


def test_mono_fold_detects_phase_cancellation_and_clean_stereo(tmp_path: Path):
    sr = 48000
    t = np.arange(sr * 2) / sr
    tone = (0.25 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)

    clean = tmp_path / "clean.wav"
    _write_stereo_wav(clean, tone, tone, sr)
    r_clean = master_qc.mono_fold_report(str(clean))
    assert r_clean["has_audio"] is True
    assert r_clean["lufs"] is not None
    assert r_clean["mono_fold"]["worst_drop_db"] < 0.5

    # Out-of-phase R = -L cancels almost completely when folded to mono on a phone speaker
    inverted = tmp_path / "inverted.wav"
    _write_stereo_wav(inverted, tone, -tone, sr)
    r_inv = master_qc.mono_fold_report(str(inverted))
    assert r_inv["mono_fold"]["worst_drop_db"] > 20.0


def test_qc_master_detects_stagnant_pace_and_missing_rec709(tmp_path: Path):
    # 5s video: 0..1s moving, 1..3.6s completely frozen (2.6s stagnant), 3.6..5s moving
    import cv2

    raw_mp4 = tmp_path / "sample.mp4"
    fps = 10
    w, h = 240, 160
    proc = subprocess.Popen(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(raw_mp4),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    rng = np.random.default_rng(42)
    frozen = np.full((h, w, 3), 40, dtype=np.uint8)
    cv2.rectangle(frozen, (80, 50), (160, 110), (200, 180, 160), -1)

    for f in range(50):
        if 10 <= f < 36:
            frame = frozen
        else:
            frame = np.full((h, w, 3), 25, dtype=np.uint8)
            cx = 20 + (f * 17) % (w - 40)
            cy = 20 + (f * 13) % (h - 40)
            cv2.circle(frame, (cx, cy), 32, (240, 200, 80), -1)
            # Add texture variation in center
            noise = rng.integers(0, 60, size=(40, 40, 3), dtype=np.uint8)
            frame[60:100, 100:140] = np.clip(frame[60:100, 100:140].astype(np.int16) + noise, 0, 255).astype(np.uint8)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0

    rep = master_qc.qc_master(str(raw_mp4), platform="youtube", window_s=1.4)
    assert rep["pace"]["quiet_runs"], f"Esperava trecho parado detectado: {rep['pace']}"
    qr = rep["pace"]["quiet_runs"][0]
    assert qr["dur_s"] >= 1.5
    assert any("Rec.709" in i["issue"] for i in rep["issues"])
    assert any("parado" in i["issue"] for i in rep["issues"])
    assert len(rep["suggested_markers"]) >= 1


def test_sfx_measures_real_attack_with_leading_silence(tmp_path: Path):
    sr = 48000
    n = int(0.8 * sr)
    sig = np.zeros(n, dtype=np.float32)
    # 300 ms of silence followed by a sharp transient pop
    onset = int(0.30 * sr)
    t = np.arange(n - onset) / sr
    sig[onset:] = 0.85 * np.sin(2 * np.pi * 650.0 * t) * np.exp(-t * 35.0)
    wav_path = tmp_path / "pop_delayed.wav"
    sfx._write_wav(wav_path, sig)

    m = sfx.measure_sfx_attack(wav_path)
    assert 0.78 <= m["duration_s"] <= 0.82
    assert 0.28 <= m["attack_s"] <= 0.32, f"Esperava attack_s ~0.30s, obteve {m}"

    # Builtin whoosh climax should land near ~72% of its 0.55s duration (~0.396s)
    wm = sfx.measure_sfx_attack(sfx.builtin_sfx("whoosh"))
    assert 0.30 <= wm["peak_s"] <= 0.46, f"Esperava peak_s do whoosh ~0.39s, obteve {wm}"


def test_kinetic_kit_and_craft_rules(tmp_path: Path):
    craft = renderer.craft_reference()
    assert "readingTime" in craft
    assert "RiseLine" in craft and "SplitWord" in craft and "MarkPhrase" in craft

    html = renderer.build_html(
        'const DUR = 2.0;\nconst k = SplitWord(stage, {title: "Chegou o v2", subtitle: "v2", dur: 2.0});\nfunction seek(t) { k(t); }\n',
        tmp_path / "kin",
    )
    txt = html.read_text(encoding="utf-8")
    for sym in ("arrive:", "settle:", "travel", "arc", "readingTime", "function RiseLine", "function SplitWord", "function MarkPhrase"):
        assert sym in txt


def test_learn_study_motion_and_punch_in(tmp_path: Path):
    import cv2

    # Build a textured frame and simulate a clean 1.25x punch-in jump + 1.5s quiet closing hold
    w, h, fps = 320, 180, 4
    rng = np.random.default_rng(7)
    base = np.full((h, w, 3), 30, dtype=np.uint8)
    for _ in range(45):
        x, y = int(rng.integers(15, w - 15)), int(rng.integers(15, h - 15))
        r = int(rng.integers(5, 16))
        col = tuple(int(c) for c in rng.integers(80, 250, size=3))
        cv2.circle(base, (x, y), r, col, -1)

    # 1.25x center crop resized back to (w, h) = clean punch-in!
    cw, ch = int(w / 1.25), int(h / 1.25)
    x0, y0 = (w - cw) // 2, (h - ch) // 2
    punched = cv2.resize(base[y0 : y0 + ch, x0 : x0 + cw], (w, h), interpolation=cv2.INTER_LINEAR)

    mp4 = tmp_path / "ref_punch.mp4"
    proc = subprocess.Popen(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    # 2s wide -> 2s punch-in (quiet hold at end)
    for f in range(16):
        proc.stdin.write((base if f < 8 else punched).tobytes())
    proc.stdin.close()
    assert proc.wait() == 0

    st = learn.study_motion_and_scale(str(mp4), duration=4.0, fps=4, width=240)
    assert st["movimento_mediano"] is not None
    assert st["fechamento_parado_s"] >= 1.2
    assert st["punch_ins_por_min"] >= 10.0  # 1 punch-in in 4s = 15/min

    # Verify aggregate + draft_recipe emit the new measured rows cleanly
    sample = {
        "video": "ref_punch.mp4", "path": str(mp4), "w": w, "h": h, "fps": "24",
        "duracao_s": 4.0, "planos": 2, "corte_a_cada_s": 2.0, "fala_pct": 60,
        "primeira_fala_s": 0.4, "vinheta_final_s": 1.0, "musica_de_fundo": True,
        "lufs": -14.2, "true_peak_db": -1.2, "legenda": None, "rosto_pct": 80,
        **st,
    }
    agg = learn.aggregate([sample])
    _, md = learn.draft_recipe("Cliente Teste", agg, "depoimento-horizontal", str(tmp_path))
    assert "punch-ins / jump-zooms" in md
    assert "fechamento parado" in md
    assert '"punch_ins":' in md
