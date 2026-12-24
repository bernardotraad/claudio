"""Bugs found reviewing the modules left out of the v2.2.4 hunt (QC de master, STT, pessoas, narração, extras, clientes)."""
from __future__ import annotations

import json
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from claudio import config
from claudio.daemon import tools_bridge
from claudio.dsp import master_qc
from claudio.extras import grammar, ollama_wol, slowmo
from claudio.knowledge import clients, learn, recipes
from claudio.media import clip_search, describe, people, sidecars, stt, visual
from claudio.media.probe import MediaInfo, probe_media
from claudio.media.store import JobStore
from claudio.motion import mogrt, voiceover
from claudio.timeline.ir import TimelineClip, TimelineIR


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True)


def add_clip(store, path, cid, words=(), **info):
    kw = {"duration": 6.0, "width": 640, "height": 360, "fps": "24", "has_video": True, "size_bytes": 1, "mtime_ns": 1, **info}
    store.upsert_clip(MediaInfo(clip_id=cid, path=str(path), nle_path=str(path), name=Path(path).name, **kw), indexed=True)
    if words:
        store.replace_words(cid, list(words))
    return store.get_clip(cid)


def say(text, start=0.0, step=0.5):
    return [{"w": w, "s": round(start + i * step, 3), "e": round(start + i * step + 0.3, 3), "p": 0.9} for i, w in enumerate(text.split())]


# ───────────── pastas e perfis ─────────────

def test_job_folder_with_a_dot_is_not_a_file(tmp_path):
    job = tmp_path / "Dr. Fulano"
    job.mkdir()
    assert config.job_of(job) == job
    assert config.job_of(job / "#projeto" / "x.prproj") == job


@pytest.fixture
def cdir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDIO_CLIENTS", str(tmp_path / "cli"))
    (tmp_path / "cli").mkdir()
    return tmp_path / "cli"


def test_client_with_accent_is_updated_in_its_own_file(cdir):
    (cdir / "Café do Zé.md").write_text("# Café do Zé\nnota do editor\n", encoding="utf-8")
    clients.save_client("Café do Zé", {"receita": "podcast"})
    assert [p.name for p in cdir.glob("*.md")] == ["Café do Zé.md"]
    assert "nota do editor" in (cdir / "Café do Zé.md").read_text(encoding="utf-8")
    assert clients.load_client("cafe do ze")["receita"] == "podcast"


def test_client_is_detected_when_folder_uses_spaces(cdir):
    clients.save_client("ANR Live", {"receita": "show-multicam"})
    assert clients.detect_client_for_path("/jobs/2026/ANR Live/projeto/a.prproj")["receita"] == "show-multicam"
    assert clients.detect_client_for_path("/jobs/2026/banr lives/x.prproj") is None


def test_broken_profile_is_never_overwritten(cdir):
    p = cdir / "inc.md"
    broken = f'{clients.JSON_START}\n```json\n{{"cores": ["#fff"],}}\n```\n{clients.JSON_END}\n'
    p.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError):
        clients.save_client("inc", {"receita": "podcast"})
    assert p.read_text(encoding="utf-8") == broken


def test_recipe_accents_and_learn_base(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDIO_RECIPES", str(tmp_path))
    recipes.save("Café", "---\nnome: Café\ntitulo: T\nquando: Q\n---\n## Seção única\ncorpo\n")
    assert "corpo" in recipes.load("cafe", section="secao")["text"]
    (tmp_path / "relat-rio.md").write_text("---\nnome: r\ntitulo: T\nquando: Q\n---\nx\n", encoding="utf-8")
    assert recipes.load("Relatório")["nome"] == "r"  # saved by an older version
    agg = learn.aggregate([{"w": 1080, "h": 1920, "duracao_s": 30, "fala_pct": 80}])
    assert "corpo" in learn.draft_recipe("X", agg, "Café", "pasta")[1]
    monkeypatch.setattr(learn, "measure_video", lambda *a, **k: pytest.fail("mediu antes de conferir a base"))
    assert "error" in learn.learn_from_videos("X", paths=["/x.mp4"], base="nao-existe")


# ───────────── transcrição, rostos, busca ─────────────

def test_language_with_region_reaches_whisper_as_two_letters():
    assert stt._norm_language("pt-BR") == "pt" and stt._norm_language("en_US") == "en"
    assert stt._norm_language("auto") is None


def test_scribe_probability_stays_between_0_and_1(tmp_path, monkeypatch):
    import httpx
    f = tmp_path / "a.wav"
    f.write_bytes(b"x")
    body = {"text": "oi", "words": [{"type": "word", "text": "oi", "start": 0, "end": 1, "logprob": -3.0}]}
    monkeypatch.setattr(stt, "elevenlabs_key", lambda: "k")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json=body, request=httpx.Request("POST", "http://x")))
    assert stt.transcribe_scribe(f)["words"][0]["p"] == pytest.approx(0.05, abs=0.01)


def test_word_on_the_boundary_belongs_to_one_side_only():
    w = [{"w": "oi", "s": 0.9, "e": 1.1}]
    assert len(stt.words_in_range(w, 0, 1)) + len(stt.words_in_range(w, 1, 2)) == 1


def test_grab_at_the_very_end_returns_the_last_frame(tmp_path):
    v = tmp_path / "v.mp4"
    ff("-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=2", "-pix_fmt", "yuv420p", v)
    assert visual.grab(v, 2.0, 160).size == (160, 90)


def test_search_hits_stay_inside_the_clip_and_offline_media_is_skipped(tmp_path, monkeypatch):
    store = JobStore(tmp_path)
    a = add_clip(store, "/x/a.mp4", "a", duration=5.0)
    b = add_clip(store, "/x/b.mp4", "b")

    def emb(_s, c, force=False):
        if c["clip_id"] == "b":
            raise RuntimeError("offline")
        return {"times": [0.0, 2.0, 4.0, 5.0], "emb": np.eye(4, dtype=np.float32)}
    monkeypatch.setattr(clip_search, "embed_clip", emb)
    hits = clip_search._rank(store, [b, a], np.array([0, 0, 0, 1], np.float32), top=1)
    assert hits[0]["end"] <= 5.0


def test_board_shows_clips_with_the_editor_rotation(monkeypatch):
    seen = []
    monkeypatch.setattr(visual, "grab", lambda p, t, w, user_rotation=0: seen.append(user_rotation) or visual.Image.new("RGB", (w, 90)))
    clip_search.hits_board([{"path": "/x", "clip": "x", "peak": 1.0, "score": 0.3, "rotation": 90}])
    assert seen == [90]


def test_voices_are_not_cached_empty_before_the_transcript(tmp_path, monkeypatch):
    store = JobStore(tmp_path)
    c = add_clip(store, "/x/a.mp4", "a")
    np.zeros(16000 * 4, np.int16).tofile(store.blob_dir("a") / "a16.pcm")
    assert people.voices_clip(store, c) == []

    class Ext:
        def create_stream(self):
            return type("S", (), {"accept_waveform": lambda *a: None, "input_finished": lambda *a: None})()
        is_ready = staticmethod(lambda st: True)
        compute = staticmethod(lambda st: [1.0, 0.0])
    monkeypatch.setattr(people, "_voice", lambda: Ext())
    store.replace_words("a", say("um dois tres quatro cinco"))
    assert len(people.voices_clip(store, c)) == 1


def test_renaming_a_person_replaces_the_old_name(tmp_path):
    store = JobStore(tmp_path)
    cen = np.array([1.0, 0.0], np.float32)
    res = {"faces": [{"id": "P1", "centroid": cen}], "voices": []}
    people.name_people(store, {"P1": "Caio"}, res)
    people.name_people(store, {"P1": "Robson"}, res)
    assert [p["name"] for p in store.list_people("face")] == ["Robson"]
    other = {"faces": [{"id": "P2", "centroid": np.array([0.0, 1.0], np.float32)}], "voices": []}
    people.name_people(store, {"P2": "Ana"}, other)
    assert len(store.list_people("face")) == 2


def test_clustering_scales_and_keeps_groups():
    import time
    rng = np.random.default_rng(1)
    base = np.eye(8, dtype=np.float32)
    E = np.repeat(base, 90, 0) + rng.normal(0, 0.03, (720, 8)).astype(np.float32)
    E /= np.linalg.norm(E, axis=1, keepdims=True)
    t = time.time()
    lab = people.cluster_embeddings(E, 0.5)
    assert time.time() - t < 8
    assert all(len(set(lab[i * 90:(i + 1) * 90])) == 1 for i in range(8)) and len(set(lab)) == 8


def test_vlm_failure_keeps_what_was_already_logged(tmp_path):
    store = JobStore(tmp_path)
    v = tmp_path / "v.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=24", "-pix_fmt", "yuv420p", v)
    c = add_clip(store, v, "a", duration=24.0)
    ok = {"descricao": "plano", "nota_editorial": 3}
    describe.describe_clip_vlm(store, c, model="m", evaluator=lambda *a: ok)
    n = len(store.get_logs("a"))

    def down(*a):
        raise OSError("desligou")
    r = describe.describe_clip_vlm(store, c, model="m", evaluator=down, force=True)
    assert n == 3 and len(store.get_logs("a")) == n and r["vlm_error"]


def test_sidecar_never_overwrites_the_editor_notes(tmp_path):
    store = JobStore(tmp_path / "job")
    for n in ("a.mp4", "b.mp4", "b.wav"):
        (tmp_path / n).write_bytes(b"")
        add_clip(store, tmp_path / n, n, has_video=n.endswith("mp4"))
    (tmp_path / "a.md").write_text("minhas notas", encoding="utf-8")
    sidecars.write_sidecars(store)
    sidecars.write_sidecars(store)
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == "minhas notas"
    txt = {p.name: p.read_text(encoding="utf-8") for p in tmp_path.glob("*.md")}
    assert "# a.mp4" in txt["a.mp4.md"]
    assert any("# b.mp4" in t for t in txt.values()) and any("# b.wav" in t for t in txt.values())


# ───────────── QC do master ─────────────

def test_master_qc_finds_a_flash_of_one_frame(tmp_path):
    v = tmp_path / "v.mp4"
    ff("-f", "lavfi", "-i", "color=0x202020:s=320x180:r=30:d=3", "-vf",
       "drawbox=c=white:t=fill:enable='eq(n,41)'", "-c:v", "libx264", "-qp", "10", "-pix_fmt", "yuv420p", v)
    fl = master_qc.visual_pace_report(str(v))["flashes"]
    assert len(fl) == 1 and fl[0]["at_s"] == pytest.approx(41 / 30, abs=0.02)


def test_short_shots_are_not_flashes(tmp_path):
    v = tmp_path / "v.mp4"
    ff("-f", "lavfi", "-i", "color=0x202020:s=320x180:r=30:d=3", "-vf",
       "drawbox=c=white:t=fill:enable='between(n,41,44)'", "-pix_fmt", "yuv420p", v)
    assert master_qc.visual_pace_report(str(v))["flashes"] == []


def test_unknown_platform_is_an_error_not_a_silent_pass(tmp_path):
    v = tmp_path / "v.mp4"
    ff("-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=1", "-pix_fmt", "yuv420p", v)
    with pytest.raises(ValueError):
        master_qc.qc_master(str(v), platform="instagran")


# ───────────── narração ─────────────

def take(d, name="narra", text="Um dois. Tres quatro."):
    p = d / f"{name}.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(48000)
        w.writeframes((np.sin(np.arange(48000 * 4) / 20) * 8000).astype(np.int16).tobytes())
    ws = say(text, 0.2, 0.9)
    p.with_name(f"{name}_words.json").write_text(json.dumps({"words": ws, "text": text, "voice": "v"}), encoding="utf-8")
    return p


def test_clean_gaps_works_on_a_fixed_take_and_can_be_fixed_again(tmp_path):
    p = take(tmp_path)
    r = voiceover.clean_narration_gaps(p)
    assert r["gaps_cleaned"] == 3
    out = Path(r["audio"])
    gen = lambda *a: (p.read_bytes(), say("Novo texto.", 0.2))
    assert voiceover.fix_line(out, 1, "Novo texto.", generate=gen)["line"] == 1


def test_new_narration_never_overwrites_the_previous_take(tmp_path, monkeypatch):
    import base64
    import httpx
    body = {"audio_base64": base64.b64encode(b"mp3").decode(), "alignment": {}}
    monkeypatch.setattr(voiceover, "elevenlabs_key", lambda: "k")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json=body, request=httpx.Request("POST", "http://x")))
    a = voiceover.generate_elevenlabs_take("Oi.", tmp_path, voice="v")
    b = voiceover.generate_elevenlabs_take("Tchau.", tmp_path, voice="v")
    assert a["audio"] != b["audio"] and a["words_json"] != b["words_json"]
    assert json.loads(Path(b["words_json"]).read_text(encoding="utf-8"))["voice"] == "v"


def test_retime_moves_the_tail_with_the_last_word():
    old, new = say("um dois tres"), say("um dois tres", 0.0, 1.5)
    clips = [{"start": 0, "end": 1}, {"start": 1.0, "end": 3}, {"start": 3.0, "end": 5}]
    m = voiceover.retime_plan(old, new, clips, fps="25")["clips"]
    assert m[2]["new_start"] == pytest.approx(5.0, abs=0.05)
    assert all(c["new_duration"] >= 0 for c in m)
    assert voiceover.retime_plan({"words": old}, {"words": new}, clips, fps="25")["clips"] == m


def test_pronunciation_accepts_symbols():
    assert voiceover.apply_pronunciation("Use C++ hoje", {"C++": r"cê \mais"}) == r"Use cê \mais hoje"


# ───────────── MOGRT e câmera lenta ─────────────

def test_mogrt_template_follows_the_sequence_size():
    assert mogrt.style_spec("social", "1920x1080")["W"] == 1920
    assert mogrt.style_spec("social", "3840x2160") == mogrt.style_spec("social", "16x9") | {}
    assert mogrt.style_spec("social", "1080x1920")["H"] == 1920
    assert mogrt.style_spec("social", "1080x1350")["H"] == 1350


def test_after_effects_with_work_open_is_never_touched(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDIO_MOGRT_DIR", str(tmp_path))
    monkeypatch.setattr(mogrt, "_find_afterfx", lambda: "/ae")
    monkeypatch.setattr(mogrt, "_ae_running", lambda: True)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("abriu o AE"))
    assert "aberto" in mogrt.build_mogrt_with_ae("social")["error"]
    jsx = mogrt.AE_SCRIPT_PATH.read_text(encoding="utf-8")
    assert jsx.index("app.project.numItems") < jsx.index("DO_NOT_SAVE_CHANGES")


def slow_ir(path, frames, src_in=1.0):
    return TimelineIR(name="S", fps="24", width=640, height=360, clips=[TimelineClip(
        id="1", name="c", path=str(path), nle_path=str(path), kind="video", track_index=1, tl_in_f=0, tl_out_f=frames,
        src_in_s=src_in, src_out_s=src_in + frames / 48, speed=0.5, src_fps="24")])


def test_slowmo_cache_does_not_mix_clips_or_lengths(tmp_path, monkeypatch):
    made = []

    def fake(path, src_in, n_in, factor, out, fps, *, n_out=None, scale=None):
        made.append(str(out))
        ff("-f", "lavfi", "-i", "color=red:s=64x36:r=24:d=1", out)
        return {"seconds": 0}
    monkeypatch.setattr(slowmo, "interpolate_clip", fake)
    monkeypatch.setattr(slowmo.gpu_workers, "rife_status", lambda: None)
    for p, n in (("/a/C0001.mp4", 24), ("/a/C0001.mp4", 48), ("/b/C0001.mp4", 24), ("/a/C0001.mp4", 24)):
        slowmo.apply_slowmo(slow_ir(p, n), tmp_path)
    assert len(made) == 3 and len(set(made)) == 3


def test_failed_interpolation_leaves_nothing_to_reuse(tmp_path, monkeypatch):
    src = tmp_path / "s.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=64x36:r=24:d=1", "-pix_fmt", "yuv420p", src)
    w = tmp_path / "w.py"
    w.write_text("import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read(64*36*6*3))\nsys.exit(1)\n")
    monkeypatch.setattr(slowmo.gpu_workers, "rife_status", lambda: None)
    monkeypatch.setattr(slowmo.gpu_workers, "venv_python", lambda v: __import__("sys").executable)
    monkeypatch.setattr(slowmo.gpu_workers, "worker_script", lambda n: w)
    out = tmp_path / "o.mov"
    with pytest.raises(RuntimeError):
        slowmo.interpolate_clip(src, 0, 12, 2.0, out, 24)
    assert not out.exists()


def test_slowmo_of_phone_footage_stays_upright(tmp_path, monkeypatch):
    raw, src = tmp_path / "r.mp4", tmp_path / "s.mp4"
    ff("-f", "lavfi", "-i", "testsrc2=s=64x36:r=24:d=1", "-pix_fmt", "yuv420p", raw)
    ff("-display_rotation", "90", "-i", raw, "-c", "copy", src)
    want = probe_media(src)
    assert (want.width, want.height) == (36, 64)
    w = tmp_path / "w.py"
    w.write_text("import sys\nb=sys.stdin.buffer.read()\nn=64*36*6\nfor i in range(0,len(b),n):\n sys.stdout.buffer.write(b[i:i+n]*2)\n")
    monkeypatch.setattr(slowmo.gpu_workers, "rife_status", lambda: None)
    monkeypatch.setattr(slowmo.gpu_workers, "venv_python", lambda v: __import__("sys").executable)
    monkeypatch.setattr(slowmo.gpu_workers, "worker_script", lambda n: w)
    slowmo.interpolate_clip(src, 0, 12, 2.0, tmp_path / "o.mov", 24)
    got = probe_media(tmp_path / "o.mov")
    assert (got.width, got.height) == (36, 64)


# ───────────── revisão de legenda e chat ─────────────

@pytest.mark.parametrize("said,fixed,ok", [
    ("Custa setecentos reais.", "Custa R$ 800.", False),
    ("Custa setecentos e cinquenta reais.", "Custa R$ 750.", True),
    ("São cinquenta e cinco mil reais.", "São R$ 55 mil.", True),
    ("Foram dois milhões de reais.", "Foram R$ 2 milhões.", True),
    ("Rendeu cem por cento.", "Rendeu 100%.", True),
    ("Rendeu dez por cento.", "Rendeu 100%.", False),
    ("Comprei dois carros.", "Comprei três carros.", False),
    ("Custa 1.500 reais.", "Custa R$ 1.500.", True),
])
def test_proofreading_never_changes_a_number(said, fixed, ok):
    assert (grammar.guard(said, fixed) is None) is ok


def test_proofreading_keeps_fixes_when_ollama_drops(monkeypatch):
    answers = iter([{"legenda": "Nós fizemos."}, TimeoutError("caiu")])

    def chat(*a, **k):
        x = next(answers)
        if isinstance(x, Exception):
            raise x
        return x
    monkeypatch.setattr(ollama_wol, "is_alive", lambda timeout=0: True)
    monkeypatch.setattr(ollama_wol, "chat_json", chat)
    r = grammar.suggest([{"id": 1, "text": "nós fizemos"}, {"id": 2, "text": "outra"}, {"id": 3, "text": "mais"}])
    assert 1 in r["fixes"] and r["note"]


def test_chat_tools_validate_and_convert_arguments(monkeypatch):
    out, _, _ = tools_bridge.execute_tool("client_profile", {"action": "save", "name": "x", "updates": "não é json"})
    assert "error" in json.loads(out)
    seen = {}
    monkeypatch.setattr(clients, "save_client", lambda n, u: seen.update(u) or u)
    tools_bridge.execute_tool("client_profile", {"action": "save", "name": "x", "updates": '{"receita": "podcast"}'})
    assert seen == {"receita": "podcast"}
    assert "nada" in tools_bridge.execute_tool("client_profile", {"nada": 1})[0]


def test_gemini_can_fill_free_form_arguments():
    decl = {d["name"]: d for d in tools_bridge.gemini_tools()[0]["functionDeclarations"]}
    p = decl["premiere_build_sequence"]["parameters"]["properties"]["edit"]
    assert p["type"] == "STRING" and "JSON" in p["description"]
    assert "_note" not in json.dumps(decl)


def test_caption_kit_escapes_text_and_switches_cue_on_time(tmp_path):
    from playwright.sync_api import sync_playwright
    from claudio.motion import browser, renderer
    cues = [{"s": 0, "e": 1, "text": "a <b> &c", "word_start": 0, "word_end": 1}, {"s": 1, "e": 2, "text": "dois", "word_start": 2, "word_end": 2}]
    ws = [{"w": "<b>", "s": 0, "e": .5}, {"w": "&lt;", "s": .5, "e": 1}, {"w": "dois", "s": 1, "e": 2}]
    html = renderer.build_html(
        f"const DUR=2; const seekCap=Captions(stage,{json.dumps(ws)},{json.dumps(cues)},{{style:'social'}}); function seek(t){{seekCap(t);}}", tmp_path)
    opts = browser.launch_options(auto_install=False)
    with sync_playwright() as p:
        b = p.chromium.launch(**opts)
        page = b.new_page()
        page.goto(html.as_uri() + "?ar=9x16")
        page.wait_for_function("window.ready===true")
        read = lambda t: page.evaluate(f"(window.seek({t}), document.querySelector('.cl-cap-line').textContent)")
        assert read(0.2) == "<b> &lt;" and read(1.0) == "dois"
        b.close()


def test_after_effects_script_starts_the_way_each_system_needs(tmp_path, monkeypatch):
    from claudio.motion import mogrt
    calls = []
    monkeypatch.setattr(mogrt.subprocess, "Popen", lambda cmd, **k: calls.append(cmd))
    ae = "/Applications/Adobe After Effects 2027/Adobe After Effects 2027.app/Contents/MacOS/After Effects"
    monkeypatch.setattr(config, "IS_WIN", False)
    mogrt._launch_script(ae, tmp_path / "a.jsx", 60)
    assert calls[0][0] == "osascript" and "-r" not in calls[0]  # the Mac app ignores -r
    assert calls[0][-2:] == [ae.split("/Contents")[0], str(tmp_path / "a.jsx")]
    monkeypatch.setattr(config, "IS_WIN", True)
    mogrt._launch_script("AfterFX.exe", tmp_path / "a.jsx", 60)
    assert calls[1][:2] == ["AfterFX.exe", "-r"]


def test_after_effects_without_script_permission_is_explained_at_once(tmp_path, monkeypatch):
    from claudio.motion import mogrt
    prefs = tmp_path / "Library/Preferences/Adobe/After Effects"
    for ver, v in (("26.5", 1), ("27.0", 0)):
        (prefs / ver).mkdir(parents=True)
        (prefs / ver / "Prefs.txt").write_text(f'["Main"]\r\t"Pref_SCRIPTING_FILE_NETWORK_SECURITY" = "{v}"\r')
    monkeypatch.setattr(config, "IS_WIN", False)
    monkeypatch.setattr(mogrt.Path, "home", lambda: tmp_path)
    assert mogrt._scripts_may_write("/x/Adobe After Effects 2026.app") and not mogrt._scripts_may_write("/x/Adobe After Effects 2027.app")
    monkeypatch.setenv("CLAUDIO_MOGRT_DIR", str(tmp_path / "m"))
    monkeypatch.setattr(mogrt, "_find_afterfx", lambda: "/x/Adobe After Effects 2027.app")
    monkeypatch.setattr(mogrt, "_ae_running", lambda: False)
    monkeypatch.setattr(mogrt.subprocess, "Popen", lambda *a, **k: pytest.fail("não devia abrir o After Effects"))
    assert "Permitir que scripts" in mogrt.build_mogrt_with_ae("social")["error"]


def test_each_mogrt_caption_carries_its_own_text(tmp_path):
    import zipfile
    from claudio.motion import mogrt
    loc = lambda s: {"strDB": [{"localeString": "pt_BR", "str": s}]}
    names = {"Texto": "Sua legenda aqui", "Tempos": "0||2"}
    definition = {
        "capsuleID": "modelo",
        "clientControls": [{"uiName": loc("Cor da caixa"), "value": [0, 0, 0, 1]}] + [{"uiName": loc(n), "value": loc(v)} for n, v in names.items()],
        "sourceInfoLocalized": {"pt_BR": {"capsuleparams": {"capParams": [{"capPropUIName": "Cor da caixa", "capPropDefault": [0, 0, 0, 1]}] + [
            {"capPropUIName": n, "capPropDefault": v, "textEditValue": v, "fontTextRunLength": [len(v)]} for n, v in names.items()]}}},
    }
    tpl = tmp_path / "modelo.mogrt"

    def template(d):
        with zipfile.ZipFile(tpl, "w") as z:
            z.writestr("definition.json", json.dumps(d))
            z.writestr("project.aegraphic", b"ae")
            z.writestr("thumb.mp4", b"x" * 1000)

    template(definition)
    cues = [{"s": 0, "e": 1, "text": 'Ação & "R$ 5/10" 🎬'}, {"s": 1, "e": 2, "text": "dois"}]
    plan = json.loads(Path(mogrt.build_mogrt_plan(cues, mogrt_path=tpl, out_plan=tmp_path / "seq.mogrt-plan.json")["plan"]).read_text(encoding="utf-8"))
    ids = set()
    for cue, block in zip(cues, plan["blocks"]):
        with zipfile.ZipFile(block["mogrt"]) as z:
            assert sorted(z.namelist()) == ["definition.json", "project.aegraphic"]
            d = json.loads(z.read("definition.json"))
        params = {p["capPropUIName"]: p for p in d["sourceInfoLocalized"]["pt_BR"]["capsuleparams"]["capParams"]}
        assert params["Texto"]["textEditValue"] == cue["text"] == d["clientControls"][1]["value"]["strDB"][0]["str"]
        assert params["Tempos"]["textEditValue"] == block["tempos"]
        assert params["Cor da caixa"] == {"capPropUIName": "Cor da caixa", "capPropDefault": [0, 0, 0, 1]}
        assert d["capsuleName"] == Path(block["mogrt"]).stem
        ids.add(d["capsuleID"])
    assert len(ids) == 2 and "modelo" not in ids
    definition["sourceInfoLocalized"]["pt_BR"]["capsuleparams"]["capParams"].pop()
    template(definition)
    with pytest.raises(ValueError, match="Texto e Tempos"):
        mogrt.build_mogrt_plan(cues, mogrt_path=tpl, out_plan=tmp_path / "b.json")
