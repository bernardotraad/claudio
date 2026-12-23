"""claudio.timeline.native — editing the live Premiere sequence without XML.

Every function takes `call(method, params, timeout)`, the RPC to the UXP plugin, so the MCP server and the
daemon's panel buttons share the same path. Nothing here writes on the editor's own sequence except the
in-place audio fixes (`stereo_fix`), which are single-undo effects.

Additions (SFX, slow motion, auto cut) go on a full DUPLICATE, so colour, titles and effects survive.
Re-cuts (clean speech, flatten) are rebuilt clip by clip; whatever can't be rebuilt is listed in `not_carried`.
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from claudio import config
from claudio.dsp import autocut as autocut_mod
from claudio.dsp import cleanup, sfx, stereo
from claudio.media.store import JobStore
from claudio.timeline.ir import TimelineClip, TimelineIR
from claudio.timeline.uxp_bridge import expand_live_nests, ir_to_uxp_plan, native_losses, uxp_timeline_to_ir

Call = Callable[..., dict[str, Any]]
OLD_PLUGIN = (
    "O plugin do Cláudio aberto no Premiere é de uma versão anterior e não lê escala, volume e efeitos dos clipes. "
    "Rode `npm run build` em uxp-premiere, `claudio install-uxp` e reabra o painel."
)


def read_live(call: Call, *, effects: bool = False, nests: bool = False) -> TimelineIR:
    """Active sequence -> TimelineIR. `effects=True` also reads motion/volume (needed before any rebuild)."""
    data = call("readTimeline", {"effects": effects, "nests": nests}, timeout=180.0)
    if effects and not data.get("effects_read"):
        raise RuntimeError(OLD_PLUGIN)
    opened: list[str] = []
    if nests:
        data, opened = expand_live_nests(data)
    ir = uxp_timeline_to_ir(data)
    return ir.model_copy(update={"metadata": {**ir.metadata, "guid": data.get("guid"), "project": data.get("project"), "nested_expanded": opened}})


def job_root(call: Call) -> str:
    proj = call("getState", {}, timeout=10.0).get("project")
    if not proj:
        raise RuntimeError("Salve o projeto no Premiere antes: é a pasta dele que diz qual é o trabalho.")
    return str(config.job_of(str(proj)))


def build(call: Call, ir: TimelineIR, *, target: str = "new", **opts: Any) -> dict[str, Any]:
    """Build natively and check what really came out against what was asked."""
    built = call("buildSequence", ir_to_uxp_plan(ir, target=target, **opts), timeout=600.0)
    real = built.get("format") or {}
    if not real:
        # Older plugin: it inherits the active sequence's format without saying so
        st = call("getState", {}, timeout=10.0)
        w, _, h = str(st.get("frame_size") or "").partition("x")
        real = {"width": int(w or 0), "height": int(h or 0), "fps": float(st["fps"]) if st.get("fps") else None}
    out = {**built, "duration_s": round(ir.duration_s, 2), "size": f"{real.get('width')}x{real.get('height')}", "fps": real.get("fps")}
    if opts.get("set_format", True):
        wrong_size = real.get("width") and (real["width"], real["height"]) != (ir.width, ir.height)
        wrong_fps = real.get("fps") and abs(float(real["fps"]) - float(Fraction(ir.fps))) > 0.01
        if wrong_size or wrong_fps:
            out["ok"] = False
            out["format_mismatch"] = (
                f"Pedi {ir.width}x{ir.height} a {float(Fraction(ir.fps)):.3f} fps e a sequência ficou {out['size']} a {out['fps']} fps: "
                "enquadramento e cortes vão estar errados. " + ("" if built.get("format") else OLD_PLUGIN)
            ).strip()
    lost = native_losses(ir)
    if lost:
        out["not_applied"] = lost
    return out


def _split_rebuildable(ir: TimelineIR) -> tuple[TimelineIR, list[str]]:
    """Clips a rebuild can place, plus a plain list of what stays behind."""
    F = ir.fps_float
    keep, lost = [], []
    for c in ir.clips:
        at = f"{c.name} em {c.tl_in_f / F:.2f}s"
        if not c.path:
            what = "camada de ajuste" if c.meta.get("adjustment_layer") else "sequência aninhada" if c.meta.get("nested") else "título/MOGRT"
            lost.append(f"{at}: {what}")
            continue
        if c.meta.get("effects"):
            lost.append(f"{at}: efeitos ({', '.join(c.meta['effects'])})")
        if c.meta.get("animated"):
            lost.append(f"{at}: animação de {', '.join(c.meta['animated'])}")
        keep.append(c)
    return ir.model_copy(update={"clips": keep}), lost


def _rebuild(call: Call, ir: TimelineIR, name: str, lost: list[str]) -> dict[str, Any]:
    res = build(call, ir.model_copy(update={"name": name}), target="new")
    if lost:
        res["not_carried"] = lost[:60]
        res["not_carried_total"] = len(lost)
    return res


def _duplicate_with(call: Call, ir: TimelineIR, clips: list[TimelineClip], *, disable_video: bool = False) -> dict[str, Any]:
    extra = ir.model_copy(update={"clips": clips, "markers": [], "transitions": []})
    return build(call, extra, target="duplicate", set_format=False, disable_video=disable_video)


# ───────────────────────────── ferramentas ─────────────────────────────

def stereo_fix(call: Call, *, normalize: bool = False) -> dict[str, Any]:
    """One-sided audio → both sides, on the active sequence, with Premiere's own effect (one Ctrl+Z)."""
    data = call("readTimeline", {"effects": True}, timeout=180.0)
    if not data.get("effects_read"):
        raise RuntimeError(OLD_PLUGIN)
    ir = uxp_timeline_to_ir(data)
    raw = data.get("clips") or []
    new_ir, rep = stereo.apply_stereo_fix(ir, normalize=normalize)
    ops: list[dict[str, Any]] = []
    for before, after, src in zip(ir.clips, new_ir.clips, raw):
        if before.kind != "audio":
            continue
        where = {"audio_track": before.track_index - 1, "clip_index": int(src["clip_index"])}
        if after.audio.channel_override and after.audio.channel_override != before.audio.channel_override:
            ops.append({"op": "fill_channel", **where, "live_side": "L" if after.audio.channel_override == 1 else "R"})
        if abs(after.audio.gain_db - before.audio.gain_db) > 0.01:
            ops.append({"op": "set_clip_volume", **where, "gain_db": after.audio.gain_db})
    rep["sequence"] = ir.name
    if not ops:
        return {**rep, "ok": True, "applied": 0, "note": "nenhum áudio de um lado só"}
    return {**rep, **call("executeOps", {"label": "Áudio nos dois lados", "operations": ops}, timeout=180.0)}


def add_sfx(call: Call, store: JobStore | None, dest_dir: str | Path) -> dict[str, Any]:
    from claudio.motion import captions_render

    ir = read_live(call, effects=True)
    words = captions_render.timeline_words(ir, store) if store else None
    new_ir, rep = sfx.apply_sfx(ir, words=words, dest_dir=dest_dir)
    if not rep.get("placed"):
        return {**rep, "ok": True}
    return {**rep, **_duplicate_with(call, new_ir, new_ir.clips[len(ir.clips):])}


def clean_speech(call: Call, store: JobStore, **kw: Any) -> dict[str, Any]:
    ir, lost = _split_rebuildable(read_live(call, effects=True))
    spans = cleanup.speech_spans(ir, store)
    if not spans:
        raise ValueError("Não achei fala transcrita nesta sequência: rode media_index na pasta dos brutos antes.")
    new_ir, rep = cleanup.apply_clean_speech(ir, spans, **kw)
    if rep["removed_s"] <= 0:
        return {**rep, "ok": True, "note": "nada para limpar; nenhuma sequência criada"}
    return {**rep, **_rebuild(call, new_ir, new_ir.name, lost)}


def flatten(call: Call) -> dict[str, Any]:
    full = read_live(call, effects=True, nests=True)
    opened = full.metadata.get("nested_expanded") or []
    if not opened:
        return {"ok": True, "nests_expanded": [], "sequence": full.name, "note": "não há sequência aninhada aqui"}
    ir, lost = _split_rebuildable(full)
    return {"nests_expanded": opened, **_rebuild(call, ir, f"{full.name} (sem aninhadas)", lost)}


def auto_cut(call: Call, cameras: dict[str, Any], mics: dict[str, str], **kw: Any) -> dict[str, Any]:
    ir = read_live(call, effects=True)
    new_ir, rep = autocut_mod.apply_autocut(ir, cameras, mics, **kw)
    cut = [c for c in new_ir.clips if c.id.startswith("autocut_")]
    return {**rep, **_duplicate_with(call, new_ir, cut, disable_video=True)}


def slow_motion(call: Call, out_dir: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    from claudio.extras import slowmo

    ir = read_live(call, effects=True)
    from claudio.media.probe import probe_media
    clips = [c.model_copy(update={"src_fps": probe_media(c.path).fps}) if c.kind == "video" and c.path and c.speed != 1.0 else c for c in ir.clips]
    ir = ir.model_copy(update={"clips": clips})
    new_ir, rep = slowmo.apply_slowmo(ir, out_dir, dry_run=dry_run)
    if dry_run or not rep.get("slowed"):
        return rep
    return {**rep, **_duplicate_with(call, new_ir, new_ir.clips[len(ir.clips):])}
