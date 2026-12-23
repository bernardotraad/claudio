"""claudio.daemon.mcp_server — Lean 16-tool MCP server for Claude Code, Antigravity, and Claude Desktop.

~15x smaller context footprint than v1 (16 orthogonal tools vs ~172 combined tools).
Every Premiere mutation routes through the local daemon's UXP WebSocket hub (atomic Ctrl+Z transactions),
or falls back cleanly to validated FCP7 XML when Premiere is offline.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP, Image

from claudio import config
from claudio.dsp import autocut, captions as cap_dsp
from claudio.dsp import cleanup, master_qc, multicam, music, qc, sfx, stereo, takes
from claudio.extras import grammar, slowmo
from claudio.knowledge import bench, clients, learn, recipes
from claudio.media import clip_search, describe, indexer, people as people_mod, sidecars, visual
from claudio.media.probe import probe_media
from claudio.media.store import JobStore
from claudio.motion import captions_render, mogrt, renderer, voiceover
from claudio.timeline.diff import adopt_timeline, diff_timelines
from claudio.timeline.fcp7 import flatten_fcp7, read_fcp7, write_fcp7
from claudio.timeline.ir import Reframe, TimelineIR
from claudio.timeline.prproj import read_premiere_captions, write_srt
from claudio.timeline.uxp_bridge import ir_to_uxp_plan, uxp_timeline_to_ir
from claudio.timeline.validate import editorial_warnings

DAEMON_URL = f"http://127.0.0.1:{config.env('PORT', '7788')}"

INSTRUCTIONS = """Cláudio v2 — editor assistido nativo para Premiere Pro 25.6+ (SEM XML no dia a dia).
Fluxo:
1. media_index / media_search / media_inspect → decupe OLHANDO contact sheets e frames reais.
2. analyze_takes / analyze_broll / analyze_music → escolhas por evidência.
3. premiere_state(include_clips=True) → lê a timeline ao vivo direto via UXP (sem exportar XML);
   premiere_build_sequence(edit=..., mode='native', target='auto'|'active'|'new') → monta direto no Premiere reaproveitando os clipes dos bins existentes (ZERO XML, ZERO clipe duplicado);
   premiere_ops → ajustes cirúrgicos atômicos (Ctrl+Z único).
4. captions / overlays / audio_tools → legendas, overlays RGBA, narração, stereo, limpeza e SFX.
5. premiere_qc() sem xml_path já lê a timeline ao vivo; recipe() para etapas em 3 fases.
Regras: prefira SEMPRE montagem nativa (mode='native') sem importar XML; nunca sobrescreva edição existente sem pedir; nunca aninhe sequências; overlay/mídia nova sempre em trilha nova; material em log não é defeito; nunca renderize vídeo final sem autorização."""

mcp = FastMCP("claudio", instructions=INSTRUCTIONS)


def _daemon_rpc(method: str, params: dict[str, Any] | None = None, timeout: float = 60.0) -> dict[str, Any]:
    r = httpx.post(
        f"{DAEMON_URL}/api/premiere/rpc",
        headers={"X-Claudio-Token": config.ensure_daemon_token()},
        json={"method": method, "params": params or {}, "timeout": timeout},
        timeout=timeout + 5.0,
    )
    if r.status_code != 200:
        detail = r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else r.text
        raise RuntimeError(f"Premiere UXP indisponível: {detail}")
    return r.json().get("result") or {}


def _resolve_info(path: str, job_root: str | None = None):
    lp = config.local_path(path)
    if job_root:
        store = JobStore(job_root)
        rec = store.get_clip_by_path(lp)
        if rec:
            return rec["info"], store, rec["clip_id"]
    info = probe_media(lp)
    return info, (JobStore(job_root) if job_root else None), info.clip_id


# ───────────────────────────── 1–3. Mídia & Índice ─────────────────────────────

@mcp.tool()
def media_index(
    action: str,
    folder: str | None = None,
    job_root: str | None = None,
    path: str | None = None,
    card: str | None = None,
    camera: str | None = None,
    language: str | None = None,
    vocabulary: str | None = None,
    model: str | None = None,
    wake: bool = True,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Indexar, decupar via VLM (3060+WoL), gerar sidecars .md ou ingerir cartão. action: 'folder'|'clip'|'describe'|'sidecars'|'status'|'ingest_card'."""
    root = job_root or (str(config.job_of(folder or path or ".")) if (folder or path) else ".")
    if action == "ingest_card":
        if not card:
            raise ValueError("card obrigatório")
        return indexer.ingest_card(card, root, camera=camera, dry_run=dry_run)
    store = JobStore(root)
    if action == "status":
        return {"jobs": store.list_jobs(), "clips_indexed": len(store.list_clips(indexed_only=True))}
    if action == "sidecars":
        return sidecars.write_sidecars(store)
    if action == "describe":
        return describe.describe_job(store, model=model, wake=wake, force=force)
    if action == "clip":
        if not path:
            raise ValueError("path obrigatório")
        rec = indexer.index_clip(path, store, language=language, vocabulary=vocabulary, force=force)
        return {"clip_id": rec["clip_id"], "name": rec["name"], "kind": rec["kind"], "stt_engine": rec["stt_engine"]}
    if action == "folder":
        target = folder or str(config.raw_folder_of(root))
        return indexer.index_folder(target, store, language=language, vocabulary=vocabulary, force=force)
    raise ValueError(f"action inválida: {action}")


@mcp.tool()
def media_search(
    job_root: str,
    query: str = "",
    kind: str = "all",
    limit: int = 15,
    path: str | None = None,
    at_s: float | None = None,
    mapping: dict[str, str] | None = None,
    board: bool = False,
) -> Any:
    """Busca no job. kind: 'all' | 'speech' | 'logs' | 'library' | 'visual' (CLIP EN) | 'similar' | 'people' | 'name_people'."""
    store = JobStore(job_root)
    if kind == "library":
        clips = store.list_clips(indexed_only=False)
        return {
            "clips": [
                {"name": c["name"], "path": c["nle_path"], "kind": c["kind"], "duration": round(c["info"].duration, 1), "fps": c["info"].fps}
                for c in clips[:limit]
            ]
        }
    if kind == "visual":
        hits = clip_search.search_visual(store, query, top=limit)
        if board and hits:
            img = clip_search.hits_board(hits)
            if img:
                return [Image(data=visual.to_jpeg(img), format="jpeg"), json.dumps({"query": query, "hits": hits}, ensure_ascii=False)]
        return {"query": query, "hits": hits}
    if kind == "similar":
        if not path or at_s is None:
            raise ValueError("similar exige path e at_s")
        hits = clip_search.search_similar(store, path, at_s, top=limit)
        if board and hits:
            img = clip_search.hits_board(hits)
            if img:
                return [Image(data=visual.to_jpeg(img), format="jpeg"), json.dumps({"ref": path, "at_s": at_s, "hits": hits}, ensure_ascii=False)]
        return {"ref": path, "at_s": at_s, "hits": hits}
    if kind == "people":
        res = people_mod.analyze_people(store)
        summ = people_mod.summarize_people(res)
        if board:
            img = people_mod.people_board(res)
            if img:
                return [Image(data=visual.to_jpeg(img), format="jpeg"), json.dumps(summ, ensure_ascii=False)]
        return summ
    if kind == "name_people":
        if not mapping:
            raise ValueError("name_people exige mapping (ex.: {'P1': 'Caio'})")
        return {"named": people_mod.name_people(store, mapping)}
    out: dict[str, Any] = {"query": query}
    if kind in ("all", "speech"):
        out["speech"] = store.search_speech(query, limit=limit)
    if kind in ("all", "logs"):
        out["logs"] = store.search_logs(query, limit=limit)
    return out


@mcp.tool()
def media_inspect(
    view: str,
    path: str,
    job_root: str | None = None,
    start: float | None = None,
    end: float | None = None,
    times: list[float] | None = None,
    count: int = 12,
    degrees: int | None = None,
    text: str | None = None,
    tags: list[str] | None = None,
    aspect: str = "9:16",
    subject_x: float | None = None,
    subject_y: float | None = None,
    zoom: float = 1.0,
) -> Any:
    """Olhar ou anotar um clipe. view: 'overview' | 'contact_sheet' | 'timeline_strip' | 'frames' | 'reframe_preview' | 'set_rotation' | 'annotate'."""
    info, store, cid = _resolve_info(path, job_root)
    words = store.get_words(cid) if store else []

    if view == "overview":
        rec = store.get_clip(cid) if store else None
        return {
            "info": info.model_dump(exclude={"size_bytes", "mtime_ns"}),
            "words_count": len(words),
            "speech_preview": " ".join(w["w"] for w in words[:80]),
            "logs": store.get_logs(cid) if store else [],
            "audio": rec["audio"] if rec else None,
            "picture": rec["picture"] if rec else None,
        }
    if view == "contact_sheet":
        img, ts = visual.contact_sheet(info, words, start=start, end=end, count=count)
        return [Image(data=visual.to_jpeg(img), format="jpeg"), json.dumps({"times": ts})]
    if view == "timeline_strip":
        import numpy as np
        rms = None
        thr = -40.0
        cuts: list[float] = []
        if store:
            rec = store.get_clip(cid)
            p = store.blob_dir(cid) / "rms_db.npy"
            if p.is_file():
                rms = np.load(p)
            if rec and rec.get("audio"):
                thr = rec["audio"].get("silence_threshold_db", -40.0)
            if rec and rec.get("picture"):
                cuts = rec["picture"].get("cuts_sec") or []
        img = visual.timeline_strip(info, words, rms, thr, cuts, start or 0.0, end or min(info.duration, (start or 0.0) + 15.0))
        return Image(data=visual.to_jpeg(img), format="jpeg")
    if view == "frames":
        img = visual.frames_image(info, [float(t) for t in (times or [info.duration / 2])], words)
        return Image(data=visual.to_jpeg(img), format="jpeg")
    if view == "reframe_preview":
        from claudio.timeline.ir import DEFAULT_RESOLUTIONS
        tw, th = DEFAULT_RESOLUTIONS.get(aspect, (1080, 1920))
        ts = [float(t) for t in (times or [info.duration * 0.25, info.duration * 0.5, info.duration * 0.75])]
        if subject_x is None or subject_y is None:
            frs = [im for _, im in visual.grab_many(info.path, min(ts), max(ts) + 0.1, min(len(ts), 4), 320, info.user_rotation)]
            sug = takes.face_aware_reframe(frs)
            rf = Reframe(subject_x=subject_x if subject_x is not None else sug.subject_x, subject_y=subject_y if subject_y is not None else sug.subject_y, zoom=zoom)
        else:
            rf = Reframe(subject_x=subject_x, subject_y=subject_y, zoom=zoom)
        img = visual.reframe_preview(info, ts, tw, th, rf)
        return [Image(data=visual.to_jpeg(img), format="jpeg"), rf.model_dump_json()]
    if view == "set_rotation":
        if not store or degrees is None:
            raise ValueError("set_rotation exige job_root e degrees")
        store.set_user_rotation(cid, degrees)
        return {"clip_id": cid, "user_rotation": degrees % 360}
    if view == "annotate":
        if not store or not text:
            raise ValueError("annotate exige job_root e text")
        clk = info.clock()
        s = start or 0.0
        e = end or min(info.duration, s + 2.0)
        logs = store.add_log(cid, s, e, text, tags=tags, tc_in=clk.tc(clk.frame(s, "floor")))
        return {"logs": logs}
    raise ValueError(f"view inválida: {view}")


# ───────────────────────────── 4–6. Análise Editorial ─────────────────────────────

@mcp.tool()
def analyze_takes(
    job_root: str,
    path: str,
    action: str = "takes",
    pause_gap: float = 0.7,
    prefer: str = "last",
    at_s: float | None = None,
    music_path: str | None = None,
    window_s: float = 0.4,
) -> dict[str, Any]:
    """Agrupa/ranqueia takes de diálogo (action='takes') ou encaixa corte em pausa/batida (action='snap', at_s)."""
    store = JobStore(job_root)
    if action == "snap":
        if at_s is None:
            raise ValueError("at_s obrigatório para action='snap'")
        return takes.snap_cut(path, at_s, store=store, music_path=music_path, window_s=window_s)
    rec = store.get_clip_by_path(path)
    if not rec:
        raise FileNotFoundError(f"Clipe não indexado no job: {path}")
    return takes.takes_report(store.get_words(rec["clip_id"]), pause_gap=pause_gap, prefer=prefer)


@mcp.tool()
def analyze_broll(job_root: str, path: str, min_len: float = 1.5) -> dict[str, Any]:
    """Sub-janelas limpas de b-roll (poda pontas tremidas/desfocadas, mede jerk + foco absoluto e funde notas do VLM local)."""
    import numpy as np
    store = JobStore(job_root)
    rec = store.get_clip_by_path(path)
    if not rec:
        raise FileNotFoundError(f"Clipe não indexado no job: {path}")
    qp = store.blob_dir(rec["clip_id"]) / "q.npy"
    if not qp.is_file():
        raise FileNotFoundError("Análise de imagem ausente — rode media_index primeiro")
    cuts = (rec.get("picture") or {}).get("cuts_sec") or []
    vlm_logs = [lg for lg in store.get_logs(rec["clip_id"]) if lg.get("source") == describe.VLM_SOURCE]
    return takes.broll_windows(np.load(qp), cuts, min_len=min_len, vlm_logs=vlm_logs or None)


@mcp.tool()
def analyze_music(
    action: str,
    path: str,
    duration: float | None = None,
    video_path: str | None = None,
    speech_ranges: list[list[float]] | None = None,
    n: int = 3,
) -> dict[str, Any]:
    """Mapa musical, plano de trilha/ducking e sync de áudio externo. action: 'map'|'windows'|'plan'|'sync_audio'."""
    if action == "sync_audio":
        if not video_path:
            raise ValueError("video_path obrigatório para sync_audio")
        return music.sync_audio(video_path, path)
    if action == "plan":
        if not duration:
            raise ValueError("duration obrigatória para plan")
        sr = [(float(r[0]), float(r[1])) for r in (speech_ranges or []) if len(r) >= 2]
        return music.build_music_plan(path, duration, speech_ranges=sr)
    m = music.music_map(path)
    if action == "windows":
        if not duration:
            raise ValueError("duration obrigatória para windows")
        return {"bpm": m["bpm"], "windows": music.music_windows(m, duration, n=n)}
    return {k: m[k] for k in ("nle_path", "duration", "bpm", "beat_sec", "sections", "drop", "quiet_bars")}


# ───────────────────────────── 7–11. Premiere & Timeline ─────────────────────────────

@mcp.tool()
def premiere_state(xml_path: str | None = None, prproj: str | None = None, include_clips: bool = False) -> dict[str, Any]:
    """Estado ao vivo do Premiere via UXP (projeto, sequência, trilhas, playhead; include_clips=True lê toda a timeline SEM XML) ou XML/.prproj."""
    if xml_path:
        ir = read_fcp7(xml_path)
        return {"source": "xml", "name": ir.name, "fps": ir.fps, "size": f"{ir.width}x{ir.height}", "duration_s": ir.duration_s, "clips": len(ir.clips), "markers": [m.model_dump() for m in ir.markers]}
    if prproj:
        from claudio.timeline.prproj import list_sequences
        return {"source": "prproj", "sequences": list_sequences(prproj)}
    try:
        if include_clips:
            return {"source": "uxp_live_timeline", **_daemon_rpc("readTimeline")}
        return {"source": "uxp_live", **_daemon_rpc("getState", {"include_sequences": True})}
    except Exception as e:
        return {"source": "offline", "error": str(e)}


def _default_export_xml_path() -> Path:
    import re as _re
    import tempfile
    import time

    st = _daemon_rpc("getState")
    proj = st.get("project")
    seq = st.get("sequence") or "sequencia"
    safe = _re.sub(r'[\\/:*?"<>|]+', "_", str(seq)).strip("_")[:60] or "sequencia"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if proj:
        bdir = Path(config.local_path(str(proj))).parent / "claudio_backups"
    else:
        bdir = Path(tempfile.gettempdir()) / "claudio_backups"
    bdir.mkdir(parents=True, exist_ok=True)
    return bdir / f"{safe}_{stamp}.xml"


@mcp.tool()
def premiere_ops(operations: list[dict[str, Any]], label: str = "Cláudio", dry_run: bool = False) -> dict[str, Any]:
    """Operações atômicas no Premiere Pro (Ctrl+Z único) via UXP. Índices 0-based (V1=0, A1=0, C1=0, clip_index=0).
    Ops: overwrite_clip, insert_clip, move_clip (delta_s|new_start_s), trim_clip (new_start_s/end/in/out), remove_clip (ripple), set_motion (scale_pct, rotation_deg, position_x/y 0..1, opacity_pct), set_clip_volume (audio_track, clip_index|'all', gain_db), set_volume_keyframes, set_track_state (video|audio|caption, muted, locked), set_clip_enabled, list_sequences, set_active_sequence, duplicate_sequence, set_playhead (at_s), add_marker, import_media, open_in_source, import_xml, export_xml (path opcional), add_caption_track, save_project."""
    norm_ops: list[dict[str, Any]] = []
    exported_paths: list[str] = []
    for op in operations:
        item = dict(op)
        if item.get("op") == "export_xml":
            raw_p = item.get("path") or item.get("out_path")
            out_p = Path(config.local_path(str(raw_p))) if raw_p else _default_export_xml_path()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            item["path"] = config.nle_path(out_p)
            exported_paths.append(item["path"])
        norm_ops.append(item)
    if dry_run:
        return {"dry_run": True, "label": label, "operations_count": len(norm_ops), "operations": norm_ops}
    res = _daemon_rpc("executeOps", {"label": label, "operations": norm_ops})
    if exported_paths:
        res["exported_xml"] = exported_paths[-1]
    return res


@mcp.tool()
def premiere_build_sequence(
    edit: dict[str, Any],
    out_xml: str | None = None,
    job_root: str | None = None,
    target: str = "auto",
    mode: str = "native",
    import_to_premiere: bool = False,
    storyboard: bool = False,
) -> Any:
    """Monta sequência validada pelo TimelineIR direto no Premiere via UXP (mode='native', SEM XML e SEM duplicar clipes; target='auto'|'active'|'new'|'clone_clean') ou exporta FCP7 XML (mode='xml' / offline)."""
    store = JobStore(job_root) if job_root else None
    if edit.get("mode") == "selects" or edit.get("kind") == "selects":
        if not store:
            raise ValueError("job_root obrigatório para montar selects")
        ir, warns = takes.make_selects_ir(
            store,
            name=str(edit.get("name") or "Cláudio — Selects"),
            aspect=str(edit.get("aspect") or "9:16"),
            fps=edit.get("fps"),
            min_broll_len=float(edit.get("min_broll_len", 1.5)),
            include_speech=bool(edit.get("include_speech", True)),
            include_broll=bool(edit.get("include_broll", True)),
            paths=edit.get("paths"),
        )
    else:
        ir, warns = takes.fit_edit_to_ir(edit, store=store)
    ew = [w.model_dump() for w in editorial_warnings(ir)]

    use_native = (mode or "native").lower() == "native"
    if use_native:
        try:
            plan = ir_to_uxp_plan(ir, target=target)
            built = _daemon_rpc("buildSequence", plan, timeout=180.0)
            if store:
                store.save_timeline_version(ir.name, ir.model_dump_json(), source="uxp_native")
            payload: dict[str, Any] = {
                **built,
                "duration_s": round(ir.duration_s, 2),
                "fps": ir.fps,
                "size": f"{ir.width}x{ir.height}",
                "fit_warnings": warns,
                "editorial_warnings": ew,
            }
            if storyboard:
                sb = visual.cut_edge_strip(ir)
                return [Image(data=visual.to_jpeg(sb, max_side=2400), format="jpeg"), json.dumps(payload, ensure_ascii=False)]
            return payload
        except Exception as exc:
            if not out_xml:
                raise RuntimeError(f"Falha na montagem nativa UXP (passe out_xml + mode='xml' para fallback offline): {exc}") from exc

    if not out_xml:
        raise ValueError("out_xml obrigatório quando mode='xml'")
    exp = write_fcp7(ir, out_xml)
    if store:
        store.save_timeline_version(ir.name, ir.model_dump_json(), xml_path=exp["path"])
    imported = None
    if import_to_premiere:
        try:
            imported = _daemon_rpc("importXml", {"path": exp["nle_path"]})
        except Exception as e:
            imported = {"error": str(e)}
    payload = {
        **exp,
        "mode": "xml",
        "fit_warnings": warns,
        "editorial_warnings": ew,
        "imported": imported,
        "artifact": {"kind": "sequence_xml", "label": ir.name, "path": exp["nle_path"]},
    }
    if storyboard:
        sb = visual.cut_edge_strip(ir)
        return [Image(data=visual.to_jpeg(sb, max_side=2400), format="jpeg"), json.dumps(payload, ensure_ascii=False)]
    return payload


@mcp.tool()
def premiere_sync_multicam(
    cameras: dict[str, Any],
    out_xml: str,
    action: str = "sync",
    xml_path: str | None = None,
    mics: dict[str, str] | None = None,
    external_audio: list[str] | None = None,
    proxies: dict[str, str] | None = None,
    labels: dict[str, str] | None = None,
    correct_drift: bool = True,
    min_hold: float = 2.0,
    max_hold: float = 12.0,
    margin_db: float = 6.0,
) -> dict[str, Any]:
    """Multicam: action='sync' (PluralEyes croma+ataques+drift) ou 'autocut' (corte automático por microfone ativo)."""
    if action == "autocut":
        if not xml_path or not mics:
            raise ValueError("autocut exige xml_path e mics")
        ir = read_fcp7(xml_path)
        new_ir, rep = autocut.apply_autocut(ir, cameras, mics, min_hold=min_hold, max_hold=max_hold, margin_db=margin_db)
        exp = write_fcp7(new_ir, out_xml)
        return {**rep, "xml": exp, "artifact": {"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]}}
    ir, rep = multicam.sync_cameras_to_ir(
        cameras, external_audio=external_audio, proxies=proxies, labels=labels, correct_drift=correct_drift
    )
    exp = write_fcp7(ir, out_xml)
    return {
        **rep,
        "xml": exp,
        "artifact": {"kind": "sequence_xml", "label": ir.name, "path": exp["nle_path"]},
    }


@mcp.tool()
def premiere_qc(
    action: str = "qc",
    xml_path: str | None = None,
    media_path: str | None = None,
    out_xml: str | None = None,
    platform: str | None = None,
    job_root: str | None = None,
    version: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """QC de timeline/master, ritmo visual, desaninhamento, RIFE e comparação. action: 'qc' | 'master' | 'pace' | 'flatten' | 'compare' | 'adopt' | 'slowmo'."""
    if action == "master":
        target = media_path or xml_path
        if not target:
            raise ValueError("media_path obrigatório para action='master'")
        return master_qc.qc_master(target, platform=platform)
    if action == "pace":
        target = media_path or xml_path
        if not target:
            raise ValueError("media_path obrigatório para action='pace'")
        pace = master_qc.visual_pace_report(target)
        pace["suggested_markers"] = [
            {"op": "add_marker", "at_s": qr["start_s"], "name": "Ritmo baixo", "comment": f"{qr['dur_s']:.1f}s parado"}
            for qr in pace["quiet_runs"][:5]
        ]
        return pace
    if not xml_path:
        if action == "qc":
            # Read live timeline natively via UXP (zero XML export!), falling back to XML only if needed
            try:
                tl = _daemon_rpc("readTimeline")
                ir = uxp_timeline_to_ir(tl)
                res = qc.qc_timeline(ir, platform=platform)
                res["editorial_warnings"] = [w.model_dump() for w in editorial_warnings(ir)]
                res["source"] = "uxp_live"
                return res
            except Exception:
                out_p = _default_export_xml_path()
                _daemon_rpc("exportXml", {"path": config.nle_path(out_p)})
                xml_path = str(out_p)
        else:
            raise ValueError("xml_path obrigatório")
    if action == "flatten":
        out = out_xml or str(Path(config.local_path(xml_path)).with_stem(Path(xml_path).stem + " (sem aninhadas)"))
        res = flatten_fcp7(xml_path, out)
        return {**res, "artifact": {"kind": "sequence_xml", "label": res["sequence"], "path": res["nle_path"]}}
    ir = read_fcp7(xml_path)
    if action == "qc":
        res = qc.qc_timeline(ir, platform=platform)
        res["editorial_warnings"] = [w.model_dump() for w in editorial_warnings(ir)]
        res["xml_path"] = config.nle_path(xml_path)
        return res
    if action == "slowmo":
        out = out_xml or str(Path(config.local_path(xml_path)).with_stem(Path(xml_path).stem + " (câmera lenta)"))
        new_ir, rep = slowmo.apply_slowmo(ir, Path(out).parent / "claudio_slowmo", dry_run=dry_run)
        if dry_run or not rep.get("slowed"):
            return rep
        exp = write_fcp7(new_ir, out)
        return {**rep, "xml": exp, "artifact": {"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]}}
    if action in ("compare", "adopt"):
        if not job_root:
            raise ValueError("job_root obrigatório para compare/adopt")
        store = JobStore(job_root)
        prev = store.get_timeline_version(version)
        if not prev:
            raise FileNotFoundError("Nenhuma versão entregue salva no JobStore")
        delivered = TimelineIR.model_validate_json(prev["ir_json"])
        if action == "compare":
            return {"compared_with_version": prev["version"], **diff_timelines(delivered, ir)}
        adopted = adopt_timeline(delivered, ir)
        v = store.save_timeline_version(adopted.name, adopted.model_dump_json(), source="nle_adopted", xml_path=xml_path)
        return {"adopted_version": v, "name": adopted.name, "clips": len(adopted.clips)}
    raise ValueError(f"action inválida: {action}")


# ───────────────────────────── 12–14. Entrega, Motion & Áudio ─────────────────────────────

@mcp.tool()
def captions(
    action: str,
    xml_path: str | None = None,
    job_root: str | None = None,
    prproj: str | None = None,
    sequence: str | None = None,
    srt_path: str | None = None,
    out_path: str | None = None,
    style: str = "social",
    accent: str = "#4ea1ff",
    position: str = "bottom",
    codec: str = "png",
    fix: dict[str, str] | None = None,
    keep: list[str] | None = None,
) -> Any:
    """Legendas completas. action: 'srt' | 'overlay' | 'mogrt' | 'read_c1' | 'proofread' | 'preview'."""
    if action == "preview":
        sample_txt = "Você sabe quanto já gastou?"
        bg = None
        if xml_path:
            ir_p = read_fcp7(xml_path)
            v0 = next((c for c in ir_p.video_clips() if c.enabled and c.path and os.path.isfile(config.local_path(c.path))), None)
            if v0:
                try:
                    bg = visual.grab(v0.path, (v0.src_in_s + v0.src_out_s) / 2.0, 480, int(v0.rotation_deg))
                except Exception:
                    bg = None
        sheet = captions_render.caption_style_preview(sample_txt, accent=accent, bg_image=bg)
        return [Image(data=visual.to_jpeg(sheet), format="jpeg"), json.dumps({"styles": list(captions_render.CAPTION_STYLES), "accent": accent})]
    if action == "read_c1":
        if not prproj or not sequence:
            raise ValueError("read_c1 exige prproj e sequence")
        cues = read_premiere_captions(prproj, sequence)
        dest = out_path or str(config.profile_folder("legendas", config.job_of(prproj)) / f"{sequence}_revisada.srt")
        p = write_srt(cues, dest)
        return {"cues": len(cues), "srt": config.nle_path(p), "sample": cues[:4], "artifact": {"kind": "srt", "label": p.name, "path": config.nle_path(p)}}
    if not xml_path:
        raise ValueError("xml_path obrigatório")
    ir = read_fcp7(xml_path)
    root = job_root or str(config.job_of(xml_path))
    store = JobStore(root)

    if action == "proofread":
        words = captions_render.timeline_words(ir, store)
        sents = cap_dsp.group_sentences(words)
        return grammar.suggest(sents, keep=keep or [])

    if action == "srt":
        dest = out_path or str(config.profile_folder("legendas", root) / f"{ir.name}.srt")
        res = captions_render.make_srt_from_ir(ir, store, dest, style=style, fix=fix)
        return {**res, "artifact": {"kind": "srt", "label": Path(dest).name, "path": res["srt"]}}

    cues = captions_render.parse_srt(srt_path) if srt_path else cap_dsp.build_cues(captions_render.timeline_words(ir, store), fps=ir.fps, duration=ir.duration_s)
    if action == "overlay":
        out_dir = out_path or str(config.profile_folder("legendas", root))
        res = captions_render.render_caption_overlay(ir, out_dir, cues=cues, style=style, accent=accent, position=position, codec=codec)
        return {**res, "artifact": {"kind": "overlay_mov", "label": Path(res["path"]).name, "path": res["nle_path"]}}
    if action == "mogrt":
        ae_res = mogrt.build_mogrt_with_ae(style, f"{ir.width}x{ir.height}", accent, position=position)
        mg = ae_res.get("mogrt") or str(mogrt.cached_mogrt_path(style, f"{ir.width}x{ir.height}", accent, position=position))
        plan_out = out_path or str(config.profile_folder("legendas", root) / f"{ir.name}.mogrt-plan.json")
        res = mogrt.build_mogrt_plan(cues, mogrt_path=mg, style=style, out_plan=plan_out)
        if ae_res.get("error"):
            res["ae_note"] = ae_res["error"]
        return {**res, "artifact": {"kind": "mogrt_plan", "label": f"MOGRT {style}", "path": res["plan"]}}
    raise ValueError(f"action inválida: {action}")


def _overlay_scale(w: int, h: int) -> int:
    """Overlays are designed on a ~1080p canvas and rendered at 2x for UHD/4K sequences."""
    return 2 if max(w, h) >= 3000 and w % 2 == 0 and h % 2 == 0 else 1


def _overlay_aspect(w: int, h: int) -> str:
    """Named aspect when it matches exactly, otherwise the sequence's own canvas ('2048x1080' for DCI 4K)."""
    for name, (aw, ah) in renderer.SIZES.items():
        if abs(w / h - aw / ah) < 0.005:
            return name
    k = _overlay_scale(w, h)
    return f"{w // k}x{h // k}"


def _live_premiere_format() -> tuple[str | None, str | None, tuple[int, int] | None]:
    """Query active Premiere sequence for real (fps, aspect, (w, h)) so overlays don't silently default to 24fps/9x16."""
    try:
        st = _daemon_rpc("getState", {"include_sequences": False}, timeout=4.0)
    except Exception:
        return None, None, None
    fps_s: str | None = None
    if st.get("fps"):
        try:
            from claudio.timeline.uxp_bridge import _fps_str
            fps_s = _fps_str(float(st["fps"]))
        except Exception:
            fps_s = str(st["fps"])
    size_t: tuple[int, int] | None = None
    ar: str | None = None
    fs = str(st.get("frame_size") or "")
    if "x" in fs:
        try:
            w, h = (int(x) for x in fs.lower().split("x", 1))
            if w > 0 and h > 0:
                size_t = (w, h)
                ar = _overlay_aspect(w, h)
        except ValueError:
            pass
    return fps_s, ar, size_t


@mcp.tool()
def overlays(
    action: str,
    out_folder: str | None = None,
    name: str = "overlay",
    code: str | None = None,
    title: str = "",
    subtitle: str = "",
    cta: str = "",
    preset: str = "territorios",
    accent: str = "#4ea1ff",
    aspect: str | None = None,
    fps: str | None = None,
    duration: float = 4.0,
    codec: str = "png",
) -> dict[str, Any]:
    """Motor próprio de overlays RGBA (herda FPS/formato da sequência ativa no Premiere). action: 'craft_rules' | 'render_html' | 'lower_third' | 'end_card' | 'kinetic'."""
    if action == "craft_rules":
        return {"craft_md": renderer.craft_reference()}
    if not out_folder:
        raise ValueError("out_folder obrigatório")
    # Always ask: even with explicit fps/aspect the sequence size decides 1080p vs 4K
    live_fps, live_ar, live_size = _live_premiere_format()
    eff_fps = fps or live_fps or "24000/1001"
    eff_ar = aspect or live_ar or "9x16"
    if action == "lower_third":
        js = (
            f"const DUR = {duration:.3f};\n"
            f"const seekLT = LowerThird(stage, {json.dumps({'title': title, 'subtitle': subtitle, 'preset': preset, 'accent': accent, 'dur': duration}, ensure_ascii=False)});\n"
            "function seek(t) { seekLT(t); }\n"
        )
    elif action == "end_card":
        js = (
            f"const DUR = {duration:.3f};\n"
            f"const seekEC = EndCard(stage, {json.dumps({'title': title, 'subtitle': subtitle, 'cta': cta, 'accent': accent, 'dur': duration}, ensure_ascii=False)});\n"
            "function seek(t) { seekEC(t); }\n"
        )
    elif action == "kinetic":
        fn_map = {"rise_line": "RiseLine", "split_word": "SplitWord", "mark_phrase": "MarkPhrase"}
        fn = fn_map.get((preset or "rise_line").lower(), "RiseLine")
        words_n = len(f"{title} {subtitle}".split())
        eff_dur = max(float(duration), round(words_n / 3.0 + 0.5, 2))
        js = (
            f"const DUR = {eff_dur:.3f};\n"
            f"const seekK = {fn}(stage, {json.dumps({'title': title, 'subtitle': subtitle, 'accent': accent, 'dur': eff_dur}, ensure_ascii=False)});\n"
            "function seek(t) { seekK(t); }\n"
        )
        duration = eff_dur
    elif action == "render_html":
        if not code:
            raise ValueError("code obrigatório para render_html")
        js = code
    else:
        raise ValueError(f"action inválida: {action}")
    # An explicit full-size canvas ('3840x2160') is already 4K: don't double it
    eff_scale = _overlay_scale(*live_size) if live_size and max(renderer.parse_aspect(eff_ar)) < 3000 else 1
    res = renderer.render_overlay(
        js, name, out_folder, ar=eff_ar, fps=eff_fps, duration=duration, codec=codec, scale=eff_scale,
    )
    return {**res, "artifact": {"kind": "overlay_mov", "label": Path(res["path"]).name, "path": res["nle_path"]}}


@mcp.tool()
def audio_tools(
    action: str,
    xml_path: str | None = None,
    out_path: str | None = None,
    job_root: str | None = None,
    normalize: bool = False,
    pace: str = "apertado",
    zoom: bool = False,
    screen: bool = False,
    text: str | None = None,
    voice: str | None = None,
    audio_path: str | None = None,
    old_words_json: str | None = None,
    new_words_json: str | None = None,
    clips: list[dict[str, Any]] | None = None,
    line: int | None = None,
    fps: str = "24000/1001",
) -> dict[str, Any]:
    """Ferramentas de áudio e locução. action: 'stereo_fix' | 'clean_speech' | 'add_sfx' | 'mono_check' | 'narration' | 'fix_line' | 'clean_narration_gaps' | 'retime_plan'."""
    if action == "mono_check":
        target = audio_path or xml_path
        if not target:
            raise ValueError("audio_path obrigatório para mono_check")
        return master_qc.mono_fold_report(target)
    if action == "narration":
        if not text or not out_path or not voice:
            raise ValueError("narration exige text, out_path (pasta) e voice")
        return voiceover.generate_elevenlabs_take(text, out_path, voice=voice)
    if action == "fix_line":
        if not audio_path or line is None:
            raise ValueError("fix_line exige audio_path e line (1-based)")
        return voiceover.fix_line(audio_path, line, new_text=text, voice=voice)
    if action == "clean_narration_gaps":
        if not audio_path:
            raise ValueError("audio_path obrigatório")
        return voiceover.clean_narration_gaps(audio_path)
    if action == "retime_plan":
        if not old_words_json or not new_words_json or not clips:
            raise ValueError("retime_plan exige old_words_json, new_words_json e clips")
        ow = json.loads(Path(config.local_path(old_words_json)).read_text(encoding="utf-8"))
        nw = json.loads(Path(config.local_path(new_words_json)).read_text(encoding="utf-8"))
        return voiceover.retime_plan(ow, nw, clips, fps=fps)

    if not xml_path:
        raise ValueError("xml_path obrigatório")
    ir = read_fcp7(xml_path)
    if action == "stereo_fix":
        new_ir, rep = stereo.apply_stereo_fix(ir, normalize=normalize)
        dest = out_path or str(Path(config.local_path(xml_path)).with_stem(Path(xml_path).stem + " (estéreo)"))
        exp = write_fcp7(new_ir, dest)
        return {**rep, "xml": exp, "artifact": {"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]}}
    if action == "clean_speech":
        store = JobStore(job_root or str(config.job_of(xml_path)))
        F = ir.fps_float
        spans = []
        for c in sorted((x for x in ir.audio_clips() if x.track_index == 1 and x.enabled), key=lambda x: x.tl_in_f):
            rec = store.get_clip_by_path(c.path)
            if not rec:
                continue
            tl_s = c.tl_in_f / F
            ws = [
                {"w": w["w"], "s": tl_s + (w["s"] - c.src_in_s), "e": tl_s + (w["e"] - c.src_in_s)}
                for w in store.get_words(rec["clip_id"], start=c.src_in_s, end=c.src_out_s)
            ]
            if ws:
                spans.append({"a": tl_s, "b": c.tl_out_f / F, "words": ws, "path": c.path, "off": c.src_in_s - tl_s})
        new_ir, rep = cleanup.apply_clean_speech(ir, spans, pace=pace, zoom=zoom, screen=screen)
        dest = out_path or str(Path(config.local_path(xml_path)).with_stem(Path(xml_path).stem + " (limpo)"))
        exp = write_fcp7(new_ir, dest)
        return {**rep, "xml": exp, "artifact": {"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]}}
    if action == "add_sfx":
        store = JobStore(job_root or str(config.job_of(xml_path)))
        words = captions_render.timeline_words(ir, store)
        dest = out_path or str(Path(config.local_path(xml_path)).with_stem(Path(xml_path).stem + " (com SFX)"))
        new_ir, rep = sfx.apply_sfx(ir, words=words, dest_dir=Path(dest).parent / "claudio_sfx")
        exp = write_fcp7(new_ir, dest)
        return {**rep, "xml": exp, "artifact": {"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]}}
    raise ValueError(f"action inválida: {action}")


# ───────────────────────────── 15–16. Conhecimento ─────────────────────────────

@mcp.tool()
def recipe(
    action: str = "list",
    name: str | None = None,
    section: str | None = None,
    markdown: str | None = None,
    folder: str | None = None,
    paths: list[str] | None = None,
    base: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Receitas editoriais em Markdown. action: 'list' | 'load' | 'save' | 'benchmark' | 'learn'."""
    if action == "list":
        return {"receitas": recipes.listing(), "pasta_do_editor": config.nle_path(recipes.user_dir())}
    if action == "load":
        if not name:
            raise ValueError("name obrigatório")
        return recipes.load(name, section=section)
    if action == "save":
        if not name or not markdown:
            raise ValueError("name e markdown obrigatórios")
        return recipes.save(name, markdown)
    if action == "benchmark":
        return bench.run_benchmark(only_recipe=name)
    if action == "learn":
        if not name or not (folder or paths):
            raise ValueError("learn exige name (cliente) e folder ou paths")
        return learn.learn_from_videos(name, folder=folder, paths=paths, base=base, overwrite=overwrite)
    raise ValueError(f"action inválida: {action}")


@mcp.tool()
def client_profile(action: str = "list", name: str | None = None, updates: dict[str, Any] | None = None, path: str | None = None) -> dict[str, Any]:
    """Perfis de cliente (vocabulário, receita padrão, pronúncia, estilo). action: 'list' | 'load' | 'save' | 'detect'."""
    if action == "list":
        return {"clients": clients.list_clients(), "folder": config.nle_path(config.clients_dir())}
    if action == "detect":
        if not path:
            raise ValueError("path obrigatório")
        return {"profile": clients.detect_client_for_path(path)}
    if action == "load":
        if not name:
            raise ValueError("name obrigatório")
        return {"profile": clients.load_client(name)}
    if action == "save":
        if not name or not updates:
            raise ValueError("name e updates obrigatórios")
        return {"profile": clients.save_client(name, updates)}
    raise ValueError(f"action inválida: {action}")


def _drop_schema_titles(o: Any) -> None:
    if isinstance(o, dict):
        for k in [k for k, v in o.items() if k == "title" and isinstance(v, str)]:
            del o[k]
        for v in o.values():
            _drop_schema_titles(v)
    elif isinstance(o, list):
        for v in o:
            _drop_schema_titles(v)


for _t in mcp._tool_manager.list_tools():
    _drop_schema_titles(_t.parameters)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
