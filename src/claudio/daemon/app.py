"""claudio.daemon.app — Unified hot FastAPI + WebSocket daemon (127.0.0.1:7788).

Serves:
  - /ws/premiere        UXP Premiere Pro DOM bridge
  - /ws/panel           UXP Panel UI (live state, progress, chat, typed artifacts)
  - /api/state          Live Premiere state + active profile + jobs
  - /api/premiere/rpc   Internal RPC endpoint used by the stdio MCP server
  - /api/search         Instant FTS5 + logs search (zero cold start!)
  - /api/actions/{act}  Deterministic zero-AI panel actions
  - /api/chat/*         Integrated chat with typed artifact events
"""
from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from claudio import __version__, config
from claudio.daemon.chat import ChatSession, providers_status, save_keys
from claudio.daemon.premiere_hub import PremiereHub
from claudio.dsp import autocut, cleanup, multicam, qc, sfx, stereo
from claudio.knowledge import recipes
from claudio.media import clip_search, describe, indexer
from claudio.media.store import JobStore
from claudio.motion import captions_render
from claudio.timeline.fcp7 import flatten_fcp7, read_fcp7, write_fcp7
from claudio.timeline import native
from claudio.timeline.uxp_bridge import uxp_timeline_to_ir
from claudio.timeline.validate import editorial_warnings


class RpcBody(BaseModel):
    method: str
    params: dict[str, Any] = {}
    timeout: float = 60.0


class SearchBody(BaseModel):
    job_root: str
    query: str
    kind: str = "all"
    limit: int = 20


class ChatSendBody(BaseModel):
    text: str
    provider: str | None = None
    model: str | None = None
    job_root: str | None = None
    project: str | None = None


class KeysBody(BaseModel):
    gemini_api_key: str | None = None
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None


class ProviderSelectBody(BaseModel):
    provider: str
    model: str


def _origin_allowed(origin: str | None) -> bool:
    """Allow native UXP/local clients and reject cross-site browser origins (CSWSH/CSRF protection)."""
    if not origin:
        return True
    o = origin.strip().lower()
    if o in ("null", "file://") or o.startswith("uxp://"):
        return True
    if o.startswith(("http://127.0.0.1:", "http://localhost:")) or o in ("http://127.0.0.1", "http://localhost"):
        return True
    return False


def _extract_token(headers: Any, query_params: Any) -> str:
    tok = headers.get("x-claudio-token")
    if tok:
        return str(tok).strip()
    auth = headers.get("authorization")
    if auth and str(auth).lower().startswith("bearer "):
        return str(auth)[7:].strip()
    q = query_params.get("token")
    return str(q).strip() if q else ""


def create_app(*, auth_token: str | None = None, require_auth: bool = True) -> FastAPI:
    app = FastAPI(title="Cláudio v2 Daemon", version=__version__)
    hub = PremiereHub()
    chat = ChatSession(hub)
    expected_token = (auth_token if auth_token is not None else config.ensure_daemon_token()) if require_auth else ""
    app.state.hub = hub
    app.state.chat = chat
    app.state.auth_token = expected_token

    @app.middleware("http")
    async def security_guard(request: Request, call_next):
        origin = request.headers.get("origin")
        if not _origin_allowed(origin):
            return JSONResponse({"detail": "Origin não autorizada"}, status_code=403)
        if require_auth and request.url.path.startswith("/api/"):
            supplied = _extract_token(request.headers, request.query_params)
            if not supplied or not secrets.compare_digest(supplied, expected_token):
                return JSONResponse(
                    {"detail": "Token do daemon ausente ou inválido (X-Claudio-Token)"},
                    status_code=401,
                )
        return await call_next(request)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "premiere_connected": hub.is_premiere_connected,
            "sequence": hub.state.get("sequence"),
        }

    @app.get("/api/state")
    async def get_state() -> dict[str, Any]:
        return {
            "premiere": hub.state,
            "profile": config.load_profile().model_dump(),
            "recipes": recipes.listing(),
            "artifacts": hub.artifacts[-20:],
            "providers": await asyncio.to_thread(providers_status),
        }

    @app.get("/api/providers")
    async def api_providers() -> dict[str, Any]:
        return await asyncio.to_thread(providers_status)

    @app.post("/api/providers/keys")
    async def api_save_keys(body: KeysBody) -> dict[str, Any]:
        saved = save_keys(body.model_dump(exclude_unset=True))
        return {"ok": True, "keys_set": saved, **(await asyncio.to_thread(providers_status))}

    @app.post("/api/providers/select")
    async def api_select_provider(body: ProviderSelectBody) -> dict[str, Any]:
        config.set_setting("chat_provider", body.provider.strip().lower())
        config.set_setting("chat_model", body.model.strip())
        chat.provider = body.provider.strip().lower()
        chat.model = body.model.strip()
        return {"ok": True, "active_provider": chat.provider, "active_model": chat.model}

    async def _check_ws_security(ws: WebSocket) -> bool:
        if not _origin_allowed(ws.headers.get("origin")):
            await ws.close(code=4403, reason="Origin bloqueada")
            return False
        if require_auth:
            supplied = _extract_token(ws.headers, ws.query_params)
            if not supplied or not secrets.compare_digest(supplied, expected_token):
                await ws.close(code=4401, reason="Token inválido")
                return False
        return True

    @app.websocket("/ws/premiere")
    async def ws_premiere(ws: WebSocket) -> None:
        if not await _check_ws_security(ws):
            return
        await hub.attach_premiere(ws)
        try:
            while True:
                msg = await ws.receive_json()
                await hub.handle_premiere_message(msg)
        except WebSocketDisconnect:
            pass
        finally:
            await hub.detach_premiere(ws)

    @app.websocket("/ws/panel")
    async def ws_panel(ws: WebSocket) -> None:
        if not await _check_ws_security(ws):
            return
        await hub.attach_panel(ws)
        try:
            while True:
                msg = await ws.receive_json()
                if msg.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        finally:
            hub.detach_panel(ws)

    @app.post("/api/premiere/rpc")
    async def premiere_rpc(body: RpcBody) -> dict[str, Any]:
        try:
            result = await hub.call_premiere(body.method, body.params, timeout=body.timeout)
            return {"ok": True, "result": result}
        except ConnectionError as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/search")
    async def api_search(body: SearchBody) -> dict[str, Any]:
        store = JobStore(body.job_root)
        if body.kind == "visual":
            hits = await asyncio.to_thread(clip_search.search_visual, store, body.query, body.limit)
            return {"query": body.query, "visual": hits}
        out: dict[str, Any] = {"query": body.query}
        if body.kind in ("all", "speech"):
            out["speech"] = store.search_speech(body.query, limit=body.limit)
        if body.kind in ("all", "logs"):
            out["logs"] = store.search_logs(body.query, limit=body.limit)
        return out

    async def _ensure_xml(xml_path: str | None) -> str:
        if not xml_path:
            raise HTTPException(400, "xml_path obrigatório")
        lp = Path(config.local_path(xml_path))
        if not lp.is_file():
            lp.parent.mkdir(parents=True, exist_ok=True)
            if hub.is_premiere_connected:
                await hub.call_premiere("exportXml", {"path": str(lp)}, timeout=30.0)
                for _ in range(10):
                    if lp.is_file() and lp.stat().st_size > 0:
                        break
                    await asyncio.sleep(0.15)
        if not lp.is_file():
            raise HTTPException(400, f"XML não encontrado após exportação: {lp}")
        return str(lp)

    @app.post("/api/actions/{action}")
    async def api_action(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        job_root = payload.get("job_root") or (
            str(config.job_of(hub.state["project"])) if hub.state.get("project") else None
        )

        ACTION_TITLES = {
            "index": "Analisando brutos",
            "describe": "Decupando na RTX 3060",
            "qc": "QC antes de exportar",
            "stereo": "Corrigindo estéreo",
            "sfx": "Aplicando SFX nos cortes",
            "flatten": "Desaninhando sequência",
            "clean_speech": "Limpando falas e pausas",
            "captions_srt": "Gerando legendas SRT",
            "multicam_sync": "Sincronizando multicam",
            "autocut": "Corte automático multicam",
        }
        act_title = ACTION_TITLES.get(action, action)
        loop_ = asyncio.get_running_loop()

        def _call(method: str, params: dict[str, Any] | None = None, timeout: float = 60.0) -> dict[str, Any]:
            """Premiere RPC for code running in a worker thread."""
            return asyncio.run_coroutine_threadsafe(hub.call_premiere(method, params or {}, timeout=timeout), loop_).result()

        def _beside_project(name: str) -> Path:
            return Path(config.local_path(str(hub.state["project"]))).parent / name

        live = not payload.get("xml_path")

        async def _step(frac: float, detail: str, state: str = "running") -> None:
            await hub.emit_progress(action, frac, detail, state=state, title=act_title)

        try:
            if action == "index":
                if not job_root:
                    raise HTTPException(400, "job_root obrigatório")
                folder = payload.get("folder") or str(config.raw_folder_of(job_root))
                store = JobStore(job_root)
                loop = asyncio.get_running_loop()
                await _step(0.01, f"Varrendo arquivos de mídia em {Path(folder).name}…")

                def _prog(stage: str, frac: float, label: str) -> None:
                    asyncio.run_coroutine_threadsafe(
                        hub.emit_progress("index", frac, label, title=act_title), loop
                    )

                res = await asyncio.to_thread(
                    indexer.index_folder,
                    folder, store,
                    language=payload.get("language"),
                    vocabulary=payload.get("vocabulary"),
                    skip_stt=bool(payload.get("skip_stt", False)),
                    sidecars=bool(payload.get("sidecars", False)),
                    progress=_prog,
                )
                await _step(1.0, f"{res['indexed']}/{res['total']} clipes indexados", state="done")
                return {"ok": True, **res}

            if action == "describe":
                if not job_root:
                    raise HTTPException(400, "job_root obrigatório")
                store = JobStore(job_root)
                loop = asyncio.get_running_loop()
                await _step(0.02, "Verificando desktop RTX 3060 / Wake-on-LAN…")

                def _dprog(frac: float, label: str) -> None:
                    asyncio.run_coroutine_threadsafe(
                        hub.emit_progress("describe", frac, label, title=act_title), loop
                    )

                res = await asyncio.to_thread(
                    describe.describe_job,
                    store,
                    model=payload.get("model"),
                    wake=bool(payload.get("wake", True)),
                    force=bool(payload.get("force", False)),
                    progress=_dprog,
                )
                await _step(1.0, f"{res.get('clips_curated', 0)} clipes decupados", state="done")
                return res

            if live and action in ("stereo", "sfx", "flatten", "clean_speech", "multicam_sync", "autocut"):
                if not hub.is_premiere_connected:
                    raise HTTPException(503, "Premiere desconectado: abra o painel do Cláudio no Premiere.")
                if action in ("sfx", "clean_speech") and not (job_root and hub.state.get("project")):
                    raise HTTPException(400, "Salve o projeto no Premiere antes.")
                await _step(0.2, "Trabalhando direto na sequência aberta…")
                store = JobStore(job_root) if job_root else None
                if action == "stereo":
                    res = await asyncio.to_thread(native.stereo_fix, _call, normalize=bool(payload.get("normalize", False)))
                elif action == "sfx":
                    res = await asyncio.to_thread(native.add_sfx, _call, store, _beside_project("claudio_sfx"))
                elif action == "flatten":
                    res = await asyncio.to_thread(native.flatten, _call)
                elif action == "clean_speech":
                    assert store is not None
                    res = await asyncio.to_thread(native.clean_speech, _call, store, pace=payload.get("pace", "apertado"), zoom=bool(payload.get("zoom", False)))
                elif action == "autocut":
                    if not payload.get("cameras") or not payload.get("mics"):
                        raise HTTPException(400, "cameras e mics obrigatórios")
                    res = await asyncio.to_thread(
                        native.auto_cut, _call, payload["cameras"], payload["mics"], min_hold=float(payload.get("min_hold", 2.0)),
                        max_hold=float(payload.get("max_hold", 12.0)), margin_db=float(payload.get("margin_db", 6.0)))
                else:
                    ir, rep = await asyncio.to_thread(
                        multicam.sync_cameras_to_ir, payload.get("cameras") or {}, external_audio=payload.get("external_audio"),
                        proxies=payload.get("proxies"), labels=payload.get("labels"))
                    res = {**rep, **await asyncio.to_thread(native.build, _call, ir, target="new")}
                ok = res.get("ok", True) is not False
                await _step(1.0 if ok else 0.0, "Pronto no Premiere" if ok else "Terminou com avisos: confira", state="done" if ok else "error")
                return {**res, "ok": ok, "native": True}

            if action == "qc":
                ir = None
                if not payload.get("xml_path") and hub.is_premiere_connected:
                    await _step(0.25, "Lendo timeline ativa direto do Premiere (sem XML)…")
                    try:
                        tl = await hub.call_premiere("readTimeline", {}, timeout=30.0)
                        ir = uxp_timeline_to_ir(tl)
                    except Exception:
                        ir = None
                if ir is None:
                    await _step(0.20, "Exportando XML da sequência ativa no Premiere…")
                    xml = await _ensure_xml(payload.get("xml_path"))
                    await _step(0.45, "Lendo clipes, trilhas e transições da timeline…")
                    ir = read_fcp7(xml)
                await _step(0.70, "Checando buracos, áudio, voz abafada e gramática de corte…")
                rep = await asyncio.to_thread(qc.qc_timeline, ir, platform=payload.get("platform"))
                ew = [w.model_dump() for w in editorial_warnings(ir)]
                rep["editorial_warnings"] = ew
                lines = [
                    f"**QC — {rep['timeline']}** (`{rep['size']}` · `{rep['fps']}` · {rep['duration_s']}s)",
                    f"- **{rep['summary']['erros']} erro(s)** · **{rep['summary']['avisos']} aviso(s)** · **{len(ew)} dica(s) de edição**",
                ]
                for it in rep.get("issues", []):
                    tag = "ERRO" if it.get("severity") == "erro" else "aviso"
                    lines.append(f"- `{it.get('tc', '')}` **{tag}** — {it.get('issue')}: {it.get('detail')}")
                for w in ew:
                    lines.append(f"- `{w.get('track', 'V1')}` *edição* — {w.get('message')}")
                report_txt = "\n".join(lines)
                if hub.state.get("project"):
                    chat.load_for_project(str(hub.state["project"]))
                chat._record_event({"kind": "assistant", "text": report_txt})
                await hub.broadcast_panel({"type": "chat_assistant", "text": report_txt})
                await _step(1.0, f"{rep['summary']['erros']} erro(s) · {rep['summary']['avisos']} aviso(s)", state="done")
                return {"ok": True, **rep}

            if action == "stereo":
                await _step(0.15, "Exportando XML da sequência ativa…")
                xml = await _ensure_xml(payload.get("xml_path"))
                await _step(0.45, "Medindo canais L/R e correlação de fase de cada clipe…")
                ir = read_fcp7(xml)
                new_ir, rep = await asyncio.to_thread(stereo.apply_stereo_fix, ir, normalize=bool(payload.get("normalize", False)))
                await _step(0.85, "Gravando nova sequência com áudio estéreo corrigido…")
                out = Path(config.local_path(xml)).with_stem(Path(xml).stem + " (estéreo)")
                exp = write_fcp7(new_ir, out)
                art = await hub.emit_artifact({"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]})
                await _step(1.0, "Sequência estéreo pronta", state="done")
                return {"ok": True, **rep, "xml": exp, "artifact": art}

            if action == "sfx":
                await _step(0.15, "Exportando XML da sequência ativa…")
                xml = await _ensure_xml(payload.get("xml_path"))
                await _step(0.45, "Detectando entradas de b-roll e ataques reais de SFX…")
                ir = read_fcp7(xml)
                out = Path(config.local_path(xml)).with_stem(Path(xml).stem + " (com SFX)")
                words = captions_render.timeline_words(ir, JobStore(job_root)) if job_root else None
                new_ir, rep = await asyncio.to_thread(sfx.apply_sfx, ir, words=words, dest_dir=out.parent / "claudio_sfx")
                await _step(0.85, "Gravando nova sequência com trilha de SFX alinhada…")
                exp = write_fcp7(new_ir, out)
                art = await hub.emit_artifact({"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]})
                await _step(1.0, f"{rep.get('placed', 0)} SFX posicionados", state="done")
                return {"ok": True, **rep, "xml": exp, "artifact": art}

            if action == "flatten":
                await _step(0.20, "Exportando XML da sequência ativa…")
                xml = await _ensure_xml(payload.get("xml_path"))
                await _step(0.60, "Desaninhando nested sequences preservando efeitos e velocidade…")
                out = Path(config.local_path(xml)).with_stem(Path(xml).stem + " (sem aninhadas)")
                res = await asyncio.to_thread(flatten_fcp7, xml, out)
                art = await hub.emit_artifact({"kind": "sequence_xml", "label": res["sequence"], "path": res["nle_path"]})
                await _step(1.0, "Sequência desaninhada pronta", state="done")
                return {"ok": True, **res, "artifact": art}

            if action == "clean_speech":
                await _step(0.15, "Exportando XML da sequência ativa…")
                xml = await _ensure_xml(payload.get("xml_path"))
                if not job_root:
                    raise HTTPException(400, "job_root obrigatório")
                await _step(0.40, "Mapeando transcrição, pausas e retakes em A1…")
                ir = read_fcp7(xml)
                spans = cleanup.speech_spans(ir, JobStore(job_root))
                await _step(0.75, "Aplicando cortes de pausa, crossfades e marcadores…")
                new_ir, rep = await asyncio.to_thread(
                    cleanup.apply_clean_speech, ir, spans, pace=payload.get("pace", "apertado"), zoom=bool(payload.get("zoom", False))
                )
                out = Path(config.local_path(xml)).with_stem(Path(xml).stem + " (limpo)")
                exp = write_fcp7(new_ir, out)
                art = await hub.emit_artifact({"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]})
                await _step(1.0, "Falas limpas com sucesso", state="done")
                return {"ok": True, **rep, "xml": exp, "artifact": art}

            if action == "captions_srt":
                if not job_root:
                    raise HTTPException(400, "job_root obrigatório")
                ir = None
                if not payload.get("xml_path") and hub.is_premiere_connected:
                    await _step(0.20, "Lendo timeline ativa direto do Premiere (sem XML)…")
                    try:
                        tl = await hub.call_premiere("readTimeline", {}, timeout=30.0)
                        ir = uxp_timeline_to_ir(tl)
                    except Exception:
                        ir = None
                if ir is None:
                    await _step(0.15, "Exportando XML da sequência ativa…")
                    xml = await _ensure_xml(payload.get("xml_path"))
                    ir = read_fcp7(xml)
                await _step(0.55, "Alinhando palavras da timeline em blocos de legenda…")
                store = JobStore(job_root)
                out_srt = config.profile_folder("legendas", job_root) / f"{ir.name}.srt"
                res = await asyncio.to_thread(captions_render.make_srt_from_ir, ir, store, out_srt, style=payload.get("style", "social"))
                art = await hub.emit_artifact({"kind": "srt", "label": out_srt.name, "path": res["srt"]})
                await _step(1.0, f"SRT pronto ({res.get('cues', 0)} blocos)", state="done")
                return {"ok": True, **res, "artifact": art}

            if action == "multicam_sync":
                cams = payload.get("cameras") or {}
                await _step(0.20, f"Sincronizando {len(cams)} câmera(s) por croma, ataques e drift…")
                ir, rep = await asyncio.to_thread(
                    multicam.sync_cameras_to_ir,
                    cams,
                    external_audio=payload.get("external_audio"),
                    proxies=payload.get("proxies"),
                    labels=payload.get("labels"),
                )
                await _step(0.85, "Gravando XML multicam sincronizado…")
                out = payload.get("out_xml") or str(config.profile_folder("projeto", job_root or ".") / "claudio_sync.xml")
                exp = write_fcp7(ir, out)
                art = await hub.emit_artifact({"kind": "sequence_xml", "label": ir.name, "path": exp["nle_path"]})
                await _step(1.0, "Multicam sincronizado", state="done")
                return {"ok": True, **rep, "xml": exp, "artifact": art}

            if action == "autocut":
                xml = payload.get("xml_path")
                cameras = payload.get("cameras") or {}
                mics = payload.get("mics") or {}
                if not xml or not cameras or not mics:
                    raise HTTPException(400, "xml_path, cameras e mics obrigatórios")
                await _step(0.30, "Analisando microfone ativo por trecho…")
                ir = read_fcp7(xml)
                new_ir, rep = await asyncio.to_thread(
                    autocut.apply_autocut,
                    ir,
                    cameras,
                    mics,
                    min_hold=float(payload.get("min_hold", 2.0)),
                    max_hold=float(payload.get("max_hold", 12.0)),
                    margin_db=float(payload.get("margin_db", 6.0)),
                )
                await _step(0.85, "Gravando sequência com corte automático…")
                out = Path(config.local_path(xml)).with_stem(Path(xml).stem + " (corte automático)")
                exp = write_fcp7(new_ir, out)
                art = await hub.emit_artifact({"kind": "sequence_xml", "label": new_ir.name, "path": exp["nle_path"]})
                await _step(1.0, "Corte automático pronto", state="done")
                return {"ok": True, **rep, "xml": exp, "artifact": art}
        except Exception as exc:
            await _step(0.0, f"Erro: {exc}", state="error")
            raise

        if action == "open_in_source":
            res = await hub.call_premiere("openInSource", payload)
            return {"ok": True, **res}

        if action == "apply_artifact":
            kind = payload.get("kind")
            path = payload.get("path")
            if kind == "sequence_xml":
                res = await hub.call_premiere("importXml", {"path": path})
            elif kind == "overlay_mov":
                res = await hub.call_premiere("placeOverlay", {"path": path, "at_s": payload.get("at_s", 0.0)})
            elif kind == "srt":
                res = await hub.call_premiere("addCaptionTrack", {"path": path})
            elif kind == "mogrt_plan":
                plan_file = Path(config.local_path(str(path)))
                if not plan_file.is_file():
                    raise HTTPException(404, f"Plano de MOGRT não encontrado: {plan_file.name}")
                plan = json.loads(plan_file.read_text(encoding="utf-8"))
                res = await hub.call_premiere("placeMogrts", {"plan": plan}, timeout=300.0)
            else:
                raise HTTPException(400, f"Tipo de artefato desconhecido: {kind}")
            # The plugin's own verdict wins: "ok" here used to hide a failed placement
            return {**res, "ok": res.get("ok", True) is not False}

        raise HTTPException(404, f"Ação desconhecida: {action}")

    @app.get("/api/chat/history")
    async def chat_history(project: str | None = None) -> dict[str, Any]:
        proj = project or hub.state.get("project")
        return chat.load_for_project(str(proj) if proj else None)

    @app.post("/api/chat/send")
    async def chat_send(body: ChatSendBody) -> dict[str, Any]:
        return await chat.send(
            body.text,
            provider=body.provider,
            model=body.model,
            job_root=body.job_root,
            project_path=body.project,
        )

    @app.post("/api/chat/reset")
    async def chat_reset(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        proj = (payload or {}).get("project") or hub.state.get("project")
        chat.reset(str(proj) if proj else None)
        await hub.broadcast_panel({"type": "chat_reset"})
        return {"ok": True}

    @app.post("/api/chat/stop")
    async def chat_stop() -> dict[str, Any]:
        await chat.stop()
        return {"ok": True}

    return app


app = create_app()


def main() -> None:
    import uvicorn

    port = int(config.env("PORT", "7788"))
    uvicorn.run("claudio.daemon.app:app", host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
