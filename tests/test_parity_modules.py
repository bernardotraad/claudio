"""Unit tests covering full v1->v2 feature parity modules."""
from __future__ import annotations

import json
import wave
import zipfile
from pathlib import Path

import numpy as np

from claudio import install
from claudio.dsp import autocut
from claudio.extras import gpu_workers, grammar, slowmo
from claudio.knowledge import learn, recipes
from claudio.media import people
from claudio.media.store import JobStore
from claudio.motion import captions_render, mogrt, voiceover
from claudio.timeline.ir import TimelineClip, TimelineIR


def _write_sine_wav(path: Path, seconds: float, freq: float = 440.0, amp: float = 0.25, sr: int = 48000) -> bytes:
    n = int(seconds * sr)
    t = np.arange(n, dtype=np.float32) / sr
    sig = (amp * np.sin(2 * np.pi * freq * t) * 32767).astype(np.int16)
    stereo = np.stack([sig, sig], axis=1).reshape(-1)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return path.read_bytes()


def test_autocut_switches_cameras_and_keeps_audio_intact():
    fps = "24/1"
    dur_f = 24 * 14  # 14 s
    ir = TimelineIR(
        name="Podcast Ep 1",
        fps=fps,
        width=1920,
        height=1080,
        clips=[
            TimelineClip(id="v1", name="CamAna.mp4", path="/tmp/ana.mp4", kind="video", track_index=1, tl_in_f=0, tl_out_f=dur_f, src_in_s=0.0, src_out_s=14.0, src_fps=fps),
            TimelineClip(id="v2", name="CamRob.mp4", path="/tmp/rob.mp4", kind="video", track_index=2, tl_in_f=0, tl_out_f=dur_f, src_in_s=0.0, src_out_s=14.0, src_fps=fps),
            TimelineClip(id="v3", name="CamWide.mp4", path="/tmp/wide.mp4", kind="video", track_index=3, tl_in_f=0, tl_out_f=dur_f, src_in_s=0.0, src_out_s=14.0, src_fps=fps),
            TimelineClip(id="a1", name="MicAna.wav", path="/tmp/ana.wav", kind="audio", track_index=1, tl_in_f=0, tl_out_f=dur_f, src_in_s=0.0, src_out_s=14.0),
            TimelineClip(id="a2", name="MicRob.wav", path="/tmp/rob.wav", kind="audio", track_index=2, tl_in_f=0, tl_out_f=dur_f, src_in_s=0.0, src_out_s=14.0),
        ],
    )
    T = int(np.ceil(14.0 / autocut.HOP)) + 1
    ana = np.full(T, -60.0, np.float32)
    rob = np.full(T, -60.0, np.float32)
    ana[0:45] = -14.0      # 0..4.5s Ana talks
    rob[45:90] = -14.0     # 4.5..9.0s Robson talks
    ana[90:125] = -14.0    # 9.0..12.5s both talk -> wide
    rob[90:125] = -14.0

    new_ir, rep = autocut.apply_autocut(
        ir,
        cameras={"V1": ["Ana"], "V2": ["Robson"], "V3": []},
        mics={"Ana": "A1", "Robson": "A2"},
        activity_override={"Ana": ana, "Robson": rob},
    )
    assert rep["cut_track"] == "V4"
    assert rep["shots"] >= 3
    cams_used = [s["camera"] for s in rep["cut_list"]]
    assert "V1" in cams_used and "V2" in cams_used and "V3" in cams_used
    # Original cameras are kept disabled below, top V4 enabled, audio untouched
    assert all(not c.enabled for c in new_ir.video_clips() if c.track_index in (1, 2, 3))
    assert all(c.enabled for c in new_ir.video_clips() if c.track_index == 4)
    assert len(new_ir.audio_clips()) == 2
    assert all(c.enabled for c in new_ir.audio_clips())


def test_people_slate_clustering_and_store_persistence(tmp_path: Path):
    words = [{"w": w, "s": i * 0.2, "e": (i + 1) * 0.2} for i, w in enumerate("Atenção, vídeo Robson, take 1 valendo".split())]
    assert people.slate_names_from_words(words) == ["Robson"]

    e = np.array([[1.0, 0.0], [0.99, 0.1], [0.0, 1.0]], np.float32)
    e /= np.linalg.norm(e, axis=1, keepdims=True)
    labs = people.cluster_embeddings(e, thr=0.8)
    assert labs[0] == labs[1] and labs[0] != labs[2]

    store = JobStore(tmp_path)
    store.save_person("face:caio:P1", "face", "Caio", [0.8, 0.6])
    saved = store.list_people(kind="face")
    assert len(saved) == 1 and saved[0]["name"] == "Caio"


def test_all_ten_builtin_recipes_load():
    items = recipes.listing()
    names = {r["nome"] for r in items}
    expected = {
        "depoimento",
        "depoimento-horizontal",
        "recap-evento",
        "show-multicam",
        "recital",
        "beat-edit",
        "curta-narrativo",
        "podcast",
        "tutorial",
        "cortes-de-video-longo",
    }
    assert expected.issubset(names)
    for nm in expected:
        loaded = recipes.load(nm)
        assert loaded["text"] and loaded["meta"].get("titulo")


def test_learn_aggregate_and_draft_recipe():
    ms = [
        {"video": "a.mp4", "w": 1080, "h": 1920, "duracao_s": 42.0, "corte_a_cada_s": 2.4, "fala_pct": 78, "primeira_fala_s": 0.4, "vinheta_final_s": 1.8, "musica_de_fundo": True, "lufs": -14.2, "true_peak_db": -1.1, "legenda": {"bloco_s": 1.3, "primeira_s": 0.4, "cobertura_pct": 85, "faixa_y": 0.72}, "rosto_pct": 65},
        {"video": "b.mp4", "w": 1080, "h": 1920, "duracao_s": 50.0, "corte_a_cada_s": 2.8, "fala_pct": 82, "primeira_fala_s": 0.6, "vinheta_final_s": 2.1, "musica_de_fundo": True, "lufs": -13.9, "true_peak_db": -1.0, "legenda": {"bloco_s": 1.5, "primeira_s": 0.6, "cobertura_pct": 88, "faixa_y": 0.74}, "rosto_pct": 70},
    ]
    agg = learn.aggregate(ms)
    assert agg["vertical"] is True
    assert learn.base_for(agg) == "depoimento"
    slug, md = learn.draft_recipe("Cliente Teste", agg, "depoimento", "/tmp/entregas")
    assert slug == "cliente-teste"
    assert "Medido nos vídeos prontos" in md
    assert "9:16" in md


def test_grammar_guard_accepts_proofreading_and_rejects_rewrites():
    assert grammar.guard("Você sabe quantos já gastou?", "Você sabe quanto já gastou?") is None
    assert grammar.guard("Custa setecentos e cinquenta reais.", "Custa R$ 750.") is None
    assert grammar.guard("No dia -a -dia da INK.", "No dia a dia da INC.", keep=["INC"]) is None
    # Refuses synonym rewrites and dropped proper nouns
    assert grammar.guard("Eu gosto muito de café.", "Eu adoro demais expresso.") is not None
    assert grammar.guard("A Maria foi viajar.", "Ela foi viajar.") is not None


def test_caption_style_preview_renders_all_styles():
    img = captions_render.caption_style_preview(
        "Você sabe quanto já gastou?",
        accent="#4ea1ff",
        look={"bg": "#0B1220", "color": "#F5D061"},
    )
    assert img.width == 360 * 3
    assert img.height == 220 * 3


def test_voiceover_fix_line_splices_and_shifts_words(tmp_path: Path):
    src = tmp_path / "narracao.wav"
    _write_sine_wav(src, seconds=4.0, freq=330.0, amp=0.2)
    words_data = {
        "text": "Primeira frase. Segunda frase. Terceira frase.",
        "voice": "v123",
        "words": [
            {"w": "Primeira", "s": 0.1, "e": 0.5},
            {"w": "frase.", "s": 0.55, "e": 0.9},
            {"w": "Segunda", "s": 1.4, "e": 1.8},
            {"w": "frase.", "s": 1.85, "e": 2.2},
            {"w": "Terceira", "s": 2.7, "e": 3.1},
            {"w": "frase.", "s": 3.15, "e": 3.6},
        ],
    }
    (tmp_path / "narracao_words.json").write_text(json.dumps(words_data), encoding="utf-8")

    # Fake generator returning a slightly longer replacement (+0.4s) for sentence 2
    def fake_gen(text, voice, speed, prev_t, next_t):
        assert prev_t == "Primeira frase."
        assert next_t == "Terceira frase."
        tmp_new = tmp_path / "_gen.wav"
        raw = _write_sine_wav(tmp_new, seconds=1.6, freq=440.0, amp=0.1)
        return raw, [{"w": "Nova", "s": 0.15, "e": 0.7}, {"w": "segunda.", "s": 0.75, "e": 1.35}]

    res = voiceover.fix_line(src, 2, new_text="Nova segunda.", generate=fake_gen)
    assert Path(res["audio"]).is_file()
    assert Path(res["words_json"]).is_file()
    assert res["delta_s"] > 0.3
    out_meta = json.loads(Path(res["words_json"]).read_text(encoding="utf-8"))
    out_words = out_meta["words"]
    assert [w["w"] for w in out_words] == ["Primeira", "frase.", "Nova", "segunda.", "Terceira", "frase."]
    # Downstream word ("Terceira") shifted forward by delta_s
    assert out_words[4]["s"] > 2.7 + 0.3


def test_mogrt_jsx_generation_and_slowmo_plan_and_workers(tmp_path: Path):
    sp = mogrt.style_spec("social", "9x16", "#4ea1ff")
    jsx_txt = mogrt.generate_jsx([("TestTpl", sp)], tmp_path, tmp_path / "res.json")
    assert "CLAUDIO_JOBS" in jsx_txt and "exportAsMotionGraphicsTemplate" in jsx_txt

    # Slowmo plan: 24p@50% needs RIFE 2x, 60p@40% on 24p seq is skipped (native frames cover it)
    ir = TimelineIR(
        name="Slowmo Test",
        fps="24/1",
        width=1920,
        height=1080,
        clips=[
            TimelineClip(id="c1", name="a24.mp4", path="/tmp/a24.mp4", kind="video", track_index=1, tl_in_f=0, tl_out_f=48, src_in_s=0.0, src_out_s=1.0, src_fps="24/1", speed=0.5),
            TimelineClip(id="c2", name="b60.mp4", path="/tmp/b60.mp4", kind="video", track_index=1, tl_in_f=48, tl_out_f=96, src_in_s=0.0, src_out_s=0.8, src_fps="60/1", speed=0.4),
        ],
    )
    _, rep = slowmo.apply_slowmo(ir, tmp_path / "slowmo", dry_run=True)
    assert rep["dry_run"] is True
    assert rep["to_make"] == 1
    assert rep["clips"][0]["factor"] == 2.0
    assert "skip" in rep["clips"][1]

    st = gpu_workers.status()
    assert {"rife_worker.py", "tts_kokoro.py", "tts_chatterbox.py"}.issubset(set(st["workers"]))


def test_package_uxp_ccx(tmp_path: Path):
    res = install.package_uxp_ccx(tmp_path / "claudio-v2.ccx")
    ccx = Path(res["ccx"])
    pid = res["plugin_id"]
    assert ccx.is_file()
    with zipfile.ZipFile(ccx) as zf:
        names = set(zf.namelist())
        assert f"{pid}/" in names
        assert f"{pid}/manifest.json" in names
        assert f"{pid}/index.html" in names
        assert all(info.compress_type == zipfile.ZIP_STORED for info in zf.infolist())
