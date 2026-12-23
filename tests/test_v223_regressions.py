"""Regressions fixed in v2.2.3: overlay canvas follows the real sequence; live QC has no phantom errors."""
import pytest

from claudio.daemon import mcp_server
from claudio.dsp import qc
from claudio.timeline.uxp_bridge import uxp_timeline_to_ir


@pytest.mark.parametrize("live,args,expected", [
    ("4096x2160", {}, ("2048x1080", 2)),
    ("3840x1600", {}, ("1920x800", 2)),
    ("1440x1080", {}, ("1440x1080", 1)),
    ("3996x2160", {}, ("1998x1080", 2)),
    ("3840x2160", {}, ("16x9", 2)),
    ("2160x3840", {}, ("9x16", 2)),
    ("3840x2160", {"fps": "25", "aspect": "16x9"}, ("16x9", 2)),
    ("3840x2160", {"fps": "25", "aspect": "3840x2160"}, ("3840x2160", 1)),
])
def test_overlay_matches_sequence_canvas(monkeypatch, tmp_path, live, args, expected):
    seen = {}

    def fake_render(js, name, out, *, ar, fps, duration, codec, scale):
        seen.update(ar=ar, scale=scale, fps=fps)
        return {"path": str(tmp_path / "x.mov"), "nle_path": "x.mov"}

    monkeypatch.setattr(mcp_server, "_daemon_rpc", lambda *a, **k: {"fps": "25", "frame_size": live})
    monkeypatch.setattr(mcp_server.renderer, "render_overlay", fake_render)
    mcp_server.overlays("render_html", name="x", code="const DUR = 1;", out_folder=str(tmp_path), **args)
    assert (seen["ar"], seen["scale"]) == expected
    assert seen["fps"] == "25"


def _clip(name, path, a, b, track=1, src=0.0, **kw):
    return {"kind": "video", "track_index": track, "name": name, "path": path, "tl_in_s": a, "tl_out_s": b,
            "src_in_s": src, "src_out_s": src + b - a, **kw}


def _qc(clips):
    ir = uxp_timeline_to_ir({"sequence": "S", "width": 1920, "height": 1080, "fps": 25, "clips": clips})
    return qc.qc_timeline(ir, check_audio_files=False)["issues"]


def test_live_qc_ignores_adjustment_layer_and_still_source_clock(tmp_path):
    png = tmp_path / "Letterbox.PNG"
    png.write_bytes(b"x")
    issues = _qc([
        _clip("Adjustment Layer", "1112293707", 0, 10, track=2, src=3600, is_adjustment_layer=True),
        _clip("Letterbox", str(png), 0, 10, track=3, src=3600),
    ])
    assert not [i for i in issues if i["severity"] == "erro"]


def test_live_qc_still_reports_real_offline_and_holes_under_adjustment_layer():
    issues = _qc([
        _clip("a", "/nao/existe.mp4", 0, 2), _clip("b", "/nao/existe.mp4", 4, 6, src=10),
        _clip("Adjustment Layer", "1112293707", 0, 6, track=2, is_adjustment_layer=True),
    ])
    names = [i["issue"] for i in issues]
    assert names.count("mídia offline") == 2
    assert "buraco na imagem (preto)" in names


def test_looped_texture_is_one_warning():
    issues = _qc([_clip("grain", "/g.mp4", i * 10, i * 10 + 10) for i in range(20)])
    rep = [i for i in issues if i["issue"].startswith("mesmo trecho")]
    assert len(rep) == 1
    assert "20 vezes" in rep[0]["issue"]
