"""v2.2.4: brief before the build, native delivery without XML, v1 features back, and the bugs fixed on the way."""
from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from claudio.daemon import mcp_server
from claudio.dsp import cleanup, takes
from claudio.knowledge import briefing
from claudio.media import indexer, job_tools
from claudio.media.probe import probe_media
from claudio.media.store import JobStore
from claudio.timeline import native
from claudio.timeline.fcp7 import read_fcp7, write_fcp7
from claudio.timeline.ir import AudioKeyframe, AudioSettings, TimelineClip, TimelineIR
from claudio.timeline.uxp_bridge import expand_live_nests, ir_to_uxp_plan, native_losses, uxp_timeline_to_ir


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("m")
    for name, size, rate in (("cam_a/h.mp4", "640x360", "24"), ("cam_b/v.mp4", "360x640", "24"), ("cam_c/f.mp4", "640x360", "30")):
        p = d / name
        p.parent.mkdir()
        ff("-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d=6", "-f", "lavfi", "-i", "sine=d=6", "-shortest", "-pix_fmt", "yuv420p", p)
    ff("-f", "lavfi", "-i", "color=red:s=640x360", "-frames:v", "1", d / "foto.png")
    return d


@pytest.fixture
def job(tmp_path, media):
    raw = tmp_path / "job" / "brutos"
    shutil.copytree(media, raw)
    return tmp_path / "job"


def words(text, start=0.5, step=0.4):
    return [{"w": w, "s": round(start + i * step, 3), "e": round(start + i * step + 0.3, 3), "p": 0.9} for i, w in enumerate(text.split())]


def audio(path, track, a, b, src=0.0, **kw):
    return TimelineClip(id=f"a{track}-{a}", name=os.path.basename(path), path=str(path), nle_path=str(path), kind="audio",
                        track_index=track, tl_in_f=a, tl_out_f=b, src_in_s=src, src_out_s=src + (b - a) / 25, **kw)


# ───────────── mini entrevista ─────────────

def test_brief_asks_only_what_is_missing(media):
    edit = {"name": "E", "shots": [{"path": str(media / "cam_a/h.mp4")}, {"path": str(media / "cam_b/v.mp4")}]}
    b = briefing.interview(edit, look=False)
    assert [q["id"] for q in b["questions"]] == ["aspect", "resolution", "captions"]
    # The horizontal camera only matters once the answer is vertical
    assert [q["id"] for q in briefing.interview({**edit, "aspect": "9:16"}, look=False)["questions"]] == ["resolution", "captions", "rotation.cam_a"]
    b = briefing.interview(edit, look=False)
    assert b["answers"]["fps"] == "24"

    b = briefing.interview({**edit, "aspect": "16:9", "resolution": "4k", "captions": "sem legenda"}, look=False)
    assert b["questions"] == []  # horizontal material on a horizontal sequence: nothing to turn
    assert b["answers"]["captions"] is False
    assert briefing.apply(edit, b)["resolution"] == [3840, 2160]


def test_brief_ignores_finished_graphics(tmp_path, media):
    d = tmp_path / "claudio_overlays"
    d.mkdir()
    shutil.copy(media / "cam_c/f.mp4", d / "lt.mp4")
    b = briefing.interview({"aspect": "9:16", "shots": [{"path": str(media / "cam_b/v.mp4")}, {"path": str(d / "lt.mp4")}]}, look=False)
    assert [q["id"] for q in b["questions"]] == ["resolution", "captions"] and b["answers"]["fps"] == "24"


def test_brief_mixed_fps_and_rotation_reach_the_shots(media):
    a, c = str(media / "cam_a/h.mp4"), str(media / "cam_c/f.mp4")
    edit = {"name": "E", "shots": [{"path": a}, {"path": c}, {"path": a, "rotation_deg": 0}],
            "brief": {"aspect": "9:16", "resolution": "1080p", "captions": True, "rotation": {"cam_a": 270}}}
    b = briefing.interview(edit, look=False)
    assert [q["id"] for q in b["questions"]] == ["fps", "rotation.cam_c"]
    edit["brief"] |= {"fps": 23.976}
    edit["brief"]["rotation"]["cam_c"] = "crop"
    out = briefing.apply(edit, briefing.interview(edit, look=False))
    assert out["fps"] == "24000/1001" and out["resolution"] == [1080, 1920]
    assert [(s.get("rotation_deg"), s.get("rotate_horizontal")) for s in out["shots"]] == [(270.0, None), (None, False), (0, None)]


def test_accept_suggested_never_guesses_a_rotation_without_evidence(media):
    b = briefing.interview({"shots": [{"path": str(media / "cam_a/h.mp4")}], "aspect": "9:16", "accept_suggested": True}, look=False)
    assert [q["id"] for q in b["questions"]] == ["rotation.cam_a"]


def test_build_waits_for_the_brief_then_remembers_it(monkeypatch, job):
    calls = []

    def rpc(method, params=None, timeout=60.0):
        calls.append(method)
        return {"ok": True, "sequence": params["name"], "format": {"width": 1920, "height": 1080, "fps": 24}}

    monkeypatch.setattr(mcp_server, "_daemon_rpc", rpc)
    edit = {"name": "Corte", "shots": [{"path": str(job / "brutos/cam_a/h.mp4"), "in": 0, "out": 2, "keep": True}]}
    r = mcp_server.premiere_build_sequence(edit, job_root=str(job))
    assert r["status"] == "needs_brief" and not calls
    r = mcp_server.premiere_build_sequence({**edit, "brief": {"aspect": "16:9", "resolution": "1080p", "captions": True}}, job_root=str(job))
    assert r["ok"] and r["size"] == "1920x1080" and "captions" in r["next"]
    assert mcp_server.premiere_build_sequence(edit, job_root=str(job))["ok"]
    # A different edit asks again, with the last answers as suggestions
    other = mcp_server.premiere_build_sequence({**edit, "name": "Outro"}, job_root=str(job))
    sug = {q["id"]: q["suggested"] for q in other["questions"]}
    assert (sug["aspect"], sug["resolution"], sug["captions"]) == ("16:9", "1080p", True)


def test_problem_after_the_build_is_not_a_failed_build(monkeypatch, job, tmp_path):
    monkeypatch.setattr(mcp_server, "_daemon_rpc", lambda *a, **k: {"ok": True, "format": {"width": 1080, "height": 1920, "fps": 24}})
    monkeypatch.setattr(JobStore, "save_timeline_version", lambda *a, **k: 1 / 0)
    out = tmp_path / "x.xml"
    r = mcp_server.premiere_build_sequence(
        {"name": "C", "aspect": "16:9", "resolution": "1080p", "captions": False, "shots": [{"path": str(job / "brutos/cam_a/h.mp4"), "in": 0, "out": 2}]},
        job_root=str(job), out_xml=str(out))
    assert "version_error" in r and not out.exists()
    assert r["ok"] is False and "1080x1920" in r["format_mismatch"]


# ───────────── caminho nativo ─────────────

def live_clip(kind, path, a, b, track=1, src=0.0, i=0, **kw):
    return {"kind": kind, "path": str(path), "name": os.path.basename(str(path)), "track_index": track, "clip_index": i,
            "tl_in_s": a, "tl_out_s": b, "src_in_s": src, "src_out_s": src + b - a, "speed": 1.0, "enabled": True, **kw}


class Premiere:
    def __init__(self, clips, effects_read=True, **extra):
        self.tl = {"sequence": "S", "width": 1920, "height": 1080, "fps": 25, "project": "/job/p.prproj",
                   "clips": clips, "effects_read": effects_read, **extra}
        self.sent = []

    def __call__(self, method, params=None, timeout=60.0):
        if method == "readTimeline":
            return self.tl
        if method == "getState":
            return {"project": "/job/p.prproj", "frame_size": "1920x1080", "fps": "25"}
        self.sent.append((method, params))
        return {"ok": True}


def test_live_read_keeps_motion_and_volume_in_the_rebuild_plan():
    ir = uxp_timeline_to_ir(Premiere([
        live_clip("video", "/job/a.mp4", 0, 2, scale_pct=130, rotation_deg=90, position_x=0.4, position_y=0.5, opacity_pct=80),
        live_clip("audio", "/job/a.mp4", 0, 2, volume_keyframes=[{"time_s": 1, "db": -9}]),
    ]).tl)
    v, a = ir_to_uxp_plan(ir)["clips"]
    assert (v["scale_pct"], v["rotation_deg"], v["position_x"], v["position_y"], v["opacity_pct"]) == (130, 90, 0.4, 0.5, 80)
    assert a["volume_keyframes"][0]["db"] == -9
    assert (v["tl_in_f"], v["tl_out_f"]) == (0, 50)


def test_old_plugin_is_refused_before_a_rebuild():
    with pytest.raises(RuntimeError, match="versão anterior"):
        native.flatten(Premiere([], effects_read=False))


def test_flatten_opens_nests_and_lists_what_stays_behind():
    inner = {"sequence": "Dentro", "clips": [live_clip("video", "/job/a.mp4", 0, 4, src=10), live_clip("video", "/job/b.mp4", 4, 8)]}
    p = Premiere([
        live_clip("video", "", 5, 10, src=2, nest="n1", is_nested=True),
        live_clip("video", "/job/c.mp4", 10, 12, i=1, effects=["Lumetri Color"]),
        live_clip("video", "999", 0, 12, track=2, is_adjustment_layer=True),
    ], nests={"n1": inner})
    flat, opened = expand_live_nests(p.tl)
    got = [(c["path"], c["tl_in_s"], c["tl_out_s"], c["src_in_s"]) for c in flat["clips"][:2]]
    assert opened == ["Dentro"] and got == [("/job/a.mp4", 5, 7, 12), ("/job/b.mp4", 7, 10, 0)]
    r = native.flatten(p)
    assert len(p.sent[0][1]["clips"]) == 3
    assert any("Lumetri" in x for x in r["not_carried"]) and any("camada de ajuste" in x for x in r["not_carried"])


def test_autocut_goes_on_a_duplicate_with_only_the_new_track(monkeypatch):
    p = Premiere([live_clip("video", "/job/a.mp4", 0, 10), live_clip("video", "/job/b.mp4", 0, 10, track=2),
                  live_clip("audio", "/job/a.mp4", 0, 10), live_clip("audio", "/job/b.mp4", 0, 10, track=2)])
    real = native.autocut_mod.apply_autocut

    def fake(ir, cams, mics, **kw):
        import numpy as np
        n = 500
        act = {"Ana": np.r_[np.zeros(n // 2), np.full(n // 2, -60.0)], "Bia": np.r_[np.full(n // 2, -60.0), np.zeros(n // 2)]}
        return real(ir, cams, mics, activity_override=act, **kw)

    monkeypatch.setattr(native.autocut_mod, "apply_autocut", fake)
    native.auto_cut(p, {"V1": ["Ana"], "V2": ["Bia"]}, {"Ana": "A1", "Bia": "A2"})
    plan = p.sent[0][1]
    assert plan["target"] == "duplicate" and plan["disable_video"] and "format" not in plan
    assert {c["track_index"] for c in plan["clips"]} == {3} and all(c["kind"] == "video" for c in plan["clips"])


def test_speed_never_leaves_a_hole_and_is_reported():
    c = TimelineClip(id="v", name="a", path="/a.mp4", nle_path="/a.mp4", kind="video", track_index=1, tl_in_f=0, tl_out_f=100,
                     src_in_s=1, src_out_s=3, speed=0.5)
    ir = TimelineIR(name="S", fps="25", width=1920, height=1080, clips=[c])
    plan = ir_to_uxp_plan(ir)
    assert plan["clips"][0]["src_out_s"] == 5
    assert plan["markers"][0]["name"] == "Velocidade 50%" and "50%" in native_losses(ir)[0]


# ───────────── bugs ─────────────

def test_fcp7_volume_keyframes_survive_two_round_trips(tmp_path, media):
    p = media / "cam_a/h.mp4"
    c = audio(p, 1, 50, 100, src=2.0, audio=AudioSettings(keyframes=[AudioKeyframe(time_s=2.5, db=-12), AudioKeyframe(time_s=3.5, db=0)]))
    ir = TimelineIR(name="S", fps="25", width=1920, height=1080, clips=[c])
    for i in range(2):
        ir = read_fcp7(write_fcp7(ir, tmp_path / f"{i}.xml")["path"])
        assert [k.time_s for k in ir.audio_clips()[0].audio.keyframes] == pytest.approx([2.5, 3.5], abs=0.03)


def test_still_in_shots_keeps_its_length(media):
    ir, _ = takes.fit_edit_to_ir({"fps": "24", "aspect": "16:9", "shots": [{"path": str(media / "foto.png"), "len": 2.0}]})
    assert ir.video_clips()[0].duration_f == 48


def test_failed_transcription_is_retried(monkeypatch, job):
    store = JobStore(job)
    p = job / "brutos/cam_a/h.mp4"
    n = {"calls": 0}

    def stt(*a, **k):
        n["calls"] += 1
        raise RuntimeError("sem motor")

    monkeypatch.setattr(indexer.stt_mod, "transcribe", stt)
    indexer.index_clip(p, store)
    first = n["calls"]
    indexer.index_clip(p, store)
    assert first and n["calls"] == 2 * first


def test_moved_file_updates_its_path(job):
    store = JobStore(job)
    a = job / "brutos/cam_a/h.mp4"
    rec = indexer.index_clip(a, store, skip_stt=True)
    b = job / "brutos/cam_a/renomeado.mp4"
    os.rename(a, b)
    again = indexer.index_clip(b, store, skip_stt=True)
    assert again["clip_id"] == rec["clip_id"] and again["path"] == str(b)


def test_card_ingest_twice_copies_once(tmp_path, media):
    card, root = tmp_path / "CARD", tmp_path / "job"
    card.mkdir()
    shutil.copy(media / "cam_a/h.mp4", card / "C0001.MP4")
    indexer.ingest_card(card, root, camera="A")
    indexer.ingest_card(card, root, camera="A")
    assert len(list(root.rglob("C0001.MP4"))) == 1


def _speech_job(job):
    store = JobStore(job)
    rec = indexer.index_clip(job / "brutos/cam_a/h.mp4", store, skip_stt=True)
    store.replace_words(rec["clip_id"], words("a festa começa agora na praça central da cidade"))
    return store, job / "brutos/cam_a/h.mp4"


def test_words_come_from_any_dialogue_track_once_and_follow_speed(job):
    store, p = _speech_job(job)
    ir = TimelineIR(name="S", fps="25", width=1920, height=1080, clips=[audio(p, 2, 25, 150)])
    (_, _, _, ws), = cleanup.speech_pieces(ir, store)
    assert ws[0]["s"] == pytest.approx(1.5)
    both = ir.model_copy(update={"clips": [audio(p, 1, 25, 150), *ir.clips]})
    assert len(cleanup.speech_pieces(both, store)) == 1
    fast = TimelineClip(**{**audio(p, 1, 0, 60).model_dump(), "speed": 2.0, "src_out_s": 4.8})
    (_, _, _, ws), = cleanup.speech_pieces(ir.model_copy(update={"clips": [fast]}), store)
    assert ws[0]["s"] == pytest.approx(0.25)


def test_clean_speech_leaves_read_back_music_whole(job):
    store, p = _speech_job(job)
    music = job / "Trilhas" / "m.wav"
    music.parent.mkdir()
    ff("-f", "lavfi", "-i", "sine=d=6", music)
    ws = words("um", 0.2) + words("dois", 4.5)
    ir = TimelineIR(name="S", fps="25", width=1920, height=1080, clips=[audio(p, 1, 0, 150), audio(music, 2, 0, 150)])
    new, _ = cleanup.apply_clean_speech(ir, [{"a": 0.0, "b": 6.0, "words": ws, "path": str(p), "off": 0.0}])
    assert new.duration_s < 6
    assert len([c for c in new.audio_clips() if c.track_index == 2]) == 1


# ───────────── de volta do v1 ─────────────

def test_digest_overview_relabel_and_transcript(job):
    store, p = _speech_job(job)
    cid = store.get_clip_by_path(p)["clip_id"]
    store.add_log(cid, 0, 2, "Violonista de vermelho sorri", tags=["violonista de vermelho"])
    assert job_tools.relabel_logs(store, {"violonista de vermelho": "Rayo"})["lines_changed"] == 1
    assert store.search_logs("rayo") and not store.search_logs("violonista")
    d = job_tools.project_digest(store)
    assert d["clips"] == 1 and "praça" in d["frequent_words"]
    o = job_tools.write_overview(store, "v1")
    o.write_text(o.read_text() + "\nnota do editor", encoding="utf-8")
    t = job_tools.write_overview(store, "v2").read_text()
    assert "v2" in t and "v1" not in t and "nota do editor" in t
    r = mcp_server.media_inspect("transcript", str(p), job_root=str(job), start=0, end=2)
    assert r["lines"] and r["picture"]["sharpness"] > 0


def test_slate_and_scenes(job):
    store = JobStore(job)
    for cam, text in (("cam_a/h.mp4", "cena dois take um ação eu preciso te contar uma coisa muito séria corta"),
                      ("cam_b/v.mp4", "cena dois take dois ação eu preciso errei desculpa corta")):
        rec = indexer.index_clip(job / "brutos" / cam, store, skip_stt=True)
        store.replace_words(rec["clip_id"], words(text))
    r = job_tools.scenes_report(store)
    assert [s["scene"] for s in r["scenes"]] == ["cena 2"]
    assert r["scenes"][0]["best"] == "h.mp4" and r["scenes"][0]["candidates"][1]["aborted"]


def test_recap_builds_on_the_music(job, tmp_path):
    from claudio.dsp import recap
    store = JobStore(job)
    for f in ("cam_a/h.mp4", "cam_b/v.mp4", "cam_c/f.mp4"):
        indexer.index_clip(job / "brutos" / f, store, skip_stt=True)
    m = tmp_path / "m.wav"
    ff("-f", "lavfi", "-i", "aevalsrc='sin(880*PI*t)*exp(-20*mod(t,0.5))':d=30", m)
    edit, rep = recap.recap_edit(store, {"name": "R", "aspect": "9:16", "music": {"path": str(m)}, "duration": 8, "faces": False})
    ir, _ = takes.fit_edit_to_ir(edit, store=store)
    assert len(rep["moments"]) >= 3 and 1 <= ir.duration_s <= 9 and "material bom" in rep["note"]


def test_fetch_music_refuses_non_audio_and_never_overwrites(job, media, tmp_path):
    bad = tmp_path / "x.mp3"
    bad.write_text("<html>")
    with pytest.raises(ValueError, match="áudio"):
        job_tools.fetch_music(str(bad), job)
    one, two = tmp_path / "t.wav", tmp_path / "2" / "t.wav"
    two.parent.mkdir()
    ff("-f", "lavfi", "-i", "sine=d=1", one)
    ff("-f", "lavfi", "-i", "sine=f=900:d=2", two)
    a, b, a2 = (job_tools.fetch_music(str(x), job)["path"] for x in (one, two, one))
    assert a != b and a == a2 and probe_media(b).duration == pytest.approx(2, abs=0.05)


def test_multicam_monitor_from_the_open_sequence(monkeypatch, media):
    p = Premiere([live_clip("video", media / "cam_a/h.mp4", 0, 5), live_clip("video", media / "cam_b/v.mp4", 0, 2, track=2)])
    monkeypatch.setattr(mcp_server, "_daemon_rpc", p)
    img, info = mcp_server.premiere_sync_multicam(action="monitor", start=0, end=5, count=3)
    assert len(json.loads(info)["times"]) == 3


def test_captions_proofread_reads_the_open_sequence(monkeypatch, job):
    store, p = _speech_job(job)
    live = Premiere([live_clip("audio", p, 0, 6)], project=str(job / "p.prproj"))
    monkeypatch.setattr(mcp_server, "_daemon_rpc", live)
    monkeypatch.setattr(mcp_server.grammar, "suggest", lambda sents, keep: {"fixes": {1: "X"}, "refused": {}, "offline": False})
    r = mcp_server.captions("proofread", job_root=str(job))
    assert "festa" in r["sentences"][0]["text"].lower()


# ───────────── daemon / painel ─────────────

def _daemon(monkeypatch, premiere):
    from fastapi.testclient import TestClient

    from claudio.daemon.app import create_app
    from claudio.daemon.premiere_hub import PremiereHub

    async def call(self, method, params=None, timeout=60.0):
        return premiere(method, params, timeout)

    monkeypatch.setattr(PremiereHub, "call_premiere", call)
    monkeypatch.setattr(PremiereHub, "is_premiere_connected", property(lambda self: True))
    return TestClient(create_app(require_auth=False))


def test_panel_flatten_works_on_the_open_sequence(monkeypatch, job):
    p = Premiere([live_clip("video", "", 0, 2, nest="n", is_nested=True)],
                 nests={"n": {"sequence": "D", "clips": [live_clip("video", "/job/a.mp4", 0, 4)]}})
    r = _daemon(monkeypatch, p).post("/api/actions/flatten", json={"job_root": str(job)}).json()
    assert r["ok"] and r["native"] and r["nests_expanded"] == ["D"]
    assert [m for m, _ in p.sent] == ["buildSequence"]


def test_apply_mogrt_sends_the_plan_and_reports_failure(monkeypatch, tmp_path):
    seen = {}

    def premiere(method, params, timeout):
        seen.update(params)
        return {"ok": False, "note": "sem API"}

    f = tmp_path / "p.json"
    f.write_text(json.dumps({"mogrt": "x.mogrt", "blocks": []}))
    r = _daemon(monkeypatch, premiere).post("/api/actions/apply_artifact", json={"kind": "mogrt_plan", "path": str(f)}).json()
    assert seen["plan"]["mogrt"] == "x.mogrt" and r["ok"] is False
