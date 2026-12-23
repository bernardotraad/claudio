"""claudio.daemon.chat — Multi-provider chat orchestrator for the UXP panel with typed artifacts.

Supports 4 providers selectable directly in the Premiere Pro panel, ALL sharing the exact same 16 tools:
  1. claude  — Claude Code CLI (/login, zero extra API key) or Anthropic API fallback
  2. gemini  — Gemini CLI if installed, else Google Gemini REST API (function calling + images)
  3. openai  — Codex CLI if installed, else OpenAI Chat Completions API (function calling + images)
  4. ollama  — Local RTX 3060 Ollama (`gemma4:12b`, `qwen3.5:9b`) with native tool calling (zero credits!)

API keys (when using direct APIs) live in `~/.config/claudio/keys.json` (mode 0600, never in repo or vault)
or standard env vars (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from claudio import config
from claudio.daemon import tools_bridge
from claudio.daemon.premiere_hub import PremiereHub
from claudio.extras import ollama_wol

KEYS_PATH = config.CONFIG_DIR / "keys.json"

PROVIDER_MODELS: dict[str, list[dict[str, str]]] = {
    "claude": [
        {"id": "sonnet", "label": "Sonnet (padrão)"},
        {"id": "opus", "label": "Opus (máximo)"},
        {"id": "haiku", "label": "Haiku (rápido)"},
    ],
    "gemini": [
        {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (padrão)"},
        {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
        {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon"},
        {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen (rápido)"},
    ],
    "openai": [
        {"id": "gpt-4.1", "label": "GPT-4.1"},
        {"id": "gpt-4o", "label": "GPT-4o"},
        {"id": "o4-mini", "label": "o4-mini"},
    ],
    "ollama": [
        {"id": "gemma4:12b", "label": "gemma4:12b (3060)"},
        {"id": "qwen3.5:9b", "label": "qwen3.5:9b (3060)"},
        {"id": "qwen3-vl:8b-instruct", "label": "qwen3-vl:8b (leve)"},
    ],
}


def load_keys() -> dict[str, str]:
    try:
        if KEYS_PATH.is_file():
            d = json.loads(KEYS_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {str(k): str(v) for k, v in d.items() if v}
    except (OSError, ValueError):
        pass
    return {}


def save_keys(updates: dict[str, str | None]) -> dict[str, bool]:
    cur = load_keys()
    for k, v in updates.items():
        if k not in ("gemini_api_key", "openai_api_key", "anthropic_api_key"):
            continue
        if v is None or not str(v).strip():
            cur.pop(k, None)
        else:
            cur[k] = str(v).strip()
    KEYS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = KEYS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, KEYS_PATH)
    return {k: bool(cur.get(k)) for k in ("gemini_api_key", "openai_api_key", "anthropic_api_key")}


def get_api_key(name: str, *env_names: str) -> str | None:
    for e in env_names:
        v = os.environ.get(e)
        if v and v.strip():
            return v.strip()
    return load_keys().get(name)


def _find_cli(name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    cands: list[str | None] = [*extra_paths, shutil.which(name)]
    if config.IS_WIN:
        appdata = os.environ.get("APPDATA", "")
        localapp = os.environ.get("LOCALAPPDATA", "")
        home_bin = os.path.expanduser("~/.local/bin")
        for ext in (".exe", ".cmd", ".bat"):
            cands.append(os.path.join(home_bin, f"{name}{ext}"))
            if appdata:
                cands.append(os.path.join(appdata, "npm", f"{name}{ext}"))
            if localapp:
                cands.append(os.path.join(localapp, "Programs", name, f"{name}{ext}"))
    else:
        cands.extend([f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}", os.path.expanduser(f"~/.local/bin/{name}")])
    for cand in cands:
        if cand and os.path.isfile(str(cand)):
            return str(cand)
    return None


def _mcp_server_command() -> tuple[str, list[str]]:
    """Resolve `claudio-mcp` binary cross-platform (macOS, WSL, native Windows .exe) with `python -m` fallback."""
    exe_name = "claudio-mcp.exe" if config.IS_WIN else "claudio-mcp"
    cand = shutil.which("claudio-mcp") or os.path.join(os.path.dirname(os.sys.executable), exe_name)
    if cand and os.path.isfile(cand):
        return cand, []
    return os.sys.executable, ["-m", "claudio.daemon.mcp_server"]


def _cli_exec_argv(args: list[str], *, is_win: bool | None = None) -> list[str]:
    """On native Windows, wrap .cmd/.bat CLI shims (npm globals) via `cmd.exe /c` for create_subprocess_exec."""
    win = config.IS_WIN if is_win is None else is_win
    if win and args and str(args[0]).lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", *args]
    return list(args)


async def _spawn_cli(args: list[str], *, cwd: str | None = None, use_stdin: bool = False):
    argv = _cli_exec_argv(args)
    kw: dict[str, Any] = {
        "cwd": cwd if (cwd and os.path.isdir(cwd)) else None,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "limit": 64 * 1024 * 1024,
    }
    if use_stdin:
        kw["stdin"] = asyncio.subprocess.PIPE
    if config.NO_WINDOW:
        kw["creationflags"] = config.NO_WINDOW
    return await asyncio.create_subprocess_exec(*argv, **kw)


def _find_claude_exe() -> str | None:
    env_c = config.env("CLAUDE")
    return _find_cli("claude", (str(env_c),) if env_c else ())


def _find_agy_exe() -> str | None:
    env_a = config.env("AGY")
    extras: list[str] = [str(env_a)] if env_a else []
    if config.IS_WIN:
        localapp = os.environ.get("LOCALAPPDATA", "")
        if localapp:
            extras.append(os.path.join(localapp, "agy", "bin", "agy.exe"))
    return _find_cli("agy", tuple(extras))


def providers_status() -> dict[str, Any]:
    """Live availability of all 4 providers (never exposes raw API keys)."""
    claude_cli = _find_claude_exe()
    anth_key = bool(get_api_key("anthropic_api_key", "ANTHROPIC_API_KEY"))
    agy_cli = _find_agy_exe()
    gem_key = bool(get_api_key("gemini_api_key", "GEMINI_API_KEY", "GOOGLE_API_KEY"))
    codex_cli = _find_cli("codex")
    oai_key = bool(get_api_key("openai_api_key", "OPENAI_API_KEY"))
    ol_url = ollama_wol.ollama_url()
    ol_alive = ollama_wol.is_alive(timeout=1.5) if ol_url else False

    return {
        "providers": [
            {
                "id": "claude",
                "label": "Claude",
                "ready": bool(claude_cli or anth_key),
                "auth": "login" if claude_cli else ("api_key" if anth_key else "missing"),
                "mode": "Claude Code (/login)" if claude_cli else ("Anthropic API" if anth_key else "instale claude CLI"),
                "install_hint": "claude /login",
                "models": PROVIDER_MODELS["claude"],
            },
            {
                "id": "gemini",
                "label": "Gemini (Antigravity)",
                "ready": bool(agy_cli or gem_key),
                "auth": "login" if agy_cli else ("api_key" if gem_key else "missing"),
                "mode": "Antigravity CLI (conta Google)" if agy_cli else ("Gemini API" if gem_key else "sem agy CLI"),
                "install_hint": "curl -fsSL https://antigravity.google/cli/install.sh | bash && agy",
                "models": PROVIDER_MODELS["gemini"],
            },
            {
                "id": "openai",
                "label": "ChatGPT",
                "ready": bool(codex_cli or oai_key),
                "auth": "login" if codex_cli else ("api_key" if oai_key else "missing"),
                "mode": "Codex CLI (conta ChatGPT)" if codex_cli else ("OpenAI API" if oai_key else "sem CLI (npm i -g @openai/codex)"),
                "install_hint": "npm i -g @openai/codex && codex login",
                "models": PROVIDER_MODELS["openai"],
            },
            {
                "id": "ollama",
                "label": "Ollama 3060",
                "ready": bool(ol_url),
                "alive": ol_alive,
                "auth": "local",
                "mode": "RTX 3060 online" if ol_alive else ("RTX 3060 dormindo (WoL)" if ol_url else "sem Ollama"),
                "install_hint": "Tailscale + Ollama",
                "models": PROVIDER_MODELS["ollama"],
            },
        ],
        "keys_set": {
            "gemini_api_key": gem_key,
            "openai_api_key": oai_key,
            "anthropic_api_key": anth_key,
        },
        "ollama_alive": ol_alive,
        "active_provider": str(config.env("CHAT_PROVIDER", "claude")),
        "active_model": str(config.env("CHAT_MODEL", "sonnet")),
    }


def _write_lean_mcp_config() -> Path:
    cmd, args = _mcp_server_command()
    cfg = {"mcpServers": {"claudio": {"command": cmd, "args": args}}}
    p = Path(tempfile.gettempdir()) / "claudio-v2-panel-mcp.json"
    p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return p


def _extract_typed_artifacts(tool_result_content: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    items = tool_result_content if isinstance(tool_result_content, list) else [tool_result_content]
    for item in items:
        raw = item.get("text") if isinstance(item, dict) else (item if isinstance(item, str) else None)
        if not raw or not raw.strip().startswith("{"):
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            if isinstance(obj.get("artifact"), dict):
                found.append(obj["artifact"])
            if isinstance(obj.get("artifacts"), list):
                found.extend(a for a in obj["artifacts"] if isinstance(a, dict))
    return found


def _tool_label(name: str, args: dict[str, Any] | None = None) -> str:
    short = str(name or "").replace("mcp__claudio__", "")
    a = args or {}
    act = a.get("action") or a.get("view") or a.get("kind") or ""
    labels = {
        "premiere_state": "Lendo estado do Premiere",
        "premiere_ops": "Aplicando edição no Premiere",
        "premiere_build_sequence": "Montando sequência",
        "premiere_sync_multicam": "Sincronizando multicam",
        "premiere_qc": "Rodando QC da sequência",
        "media_index": "Indexando/decupando mídia",
        "media_search": "Buscando no projeto",
        "media_inspect": "Inspecionando imagem",
        "analyze_takes": "Analisando takes de fala",
        "analyze_broll": "Selecionando b-roll limpo",
        "analyze_music": "Analisando trilha/batida",
        "captions": "Processando legendas",
        "overlays": "Renderizando overlay",
        "audio_tools": "Processando áudio",
        "recipe": "Carregando receita",
        "client_profile": "Lendo perfil do cliente",
    }
    base = labels.get(short, short)
    return f"{base} ({act})" if act else base


class ChatSession:
    def __init__(self, hub: PremiereHub) -> None:
        self.hub = hub
        self.session_id: str | None = None
        self.agy_conversation_id: str | None = None
        self.provider: str = str(config.env("CHAT_PROVIDER", "claude"))
        self.model: str = str(config.env("CHAT_MODEL", "sonnet"))
        self._proc: asyncio.subprocess.Process | None = None
        self._cancel_event: asyncio.Event | None = None
        self.history: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.project_path: str | None = None
        self._active_xml: str | None = None

    @staticmethod
    def _chat_file(project_path: str | None) -> Path:
        if project_path:
            p = Path(config.local_path(project_path))
            if p.parent.is_dir():
                return p.with_suffix(".claudio-chat.json")
        return config.cache_root() / "default-chat.json"

    def _save_state(self) -> None:
        fp = self._chat_file(self.project_path)
        payload = {
            "version": 2,
            "project": self.project_path,
            "session_id": self.session_id,
            "agy_conversation_id": self.agy_conversation_id,
            "provider": self.provider,
            "model": self.model,
            "history": self.history[-60:],
            "events": self.events[-120:],
        }
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            tmp = fp.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, fp)
        except OSError:
            pass

    def _record_event(self, ev: dict[str, Any]) -> None:
        # Avoid bloating JSON with giant raw base64 images (>450KB)
        if ev.get("kind") == "image" and len(str(ev.get("data") or "")) > 450_000:
            return
        self.events.append(ev)
        if len(self.events) > 120:
            self.events = self.events[-120:]
        self._save_state()

    def load_for_project(self, project_path: str | None) -> dict[str, Any]:
        """Load persisted chat history + Claude session_id for `project_path`."""
        norm = config.local_path(project_path) if project_path else None
        if norm != self.project_path:
            self.project_path = norm
            self.session_id = None
            self.agy_conversation_id = None
            self.history = []
            self.events = []
            fp = self._chat_file(norm)
            if fp.is_file():
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self.session_id = data.get("session_id")
                        self.agy_conversation_id = data.get("agy_conversation_id")
                        self.history = list(data.get("history") or [])
                        self.events = list(data.get("events") or [])
                except (OSError, ValueError):
                    pass
        return {
            "project": self.project_path,
            "session_id": self.session_id,
            "events": self.events,
            "chat_file": str(self._chat_file(self.project_path)),
        }

    def reset(self, project_path: str | None = None) -> None:
        if project_path is not None:
            self.project_path = config.local_path(project_path) if project_path else None
        self.session_id = None
        self.agy_conversation_id = None
        self.history.clear()
        self.events.clear()
        self._save_state()

    async def stop(self) -> None:
        if self._cancel_event:
            self._cancel_event.set()
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            await self.hub.broadcast_panel({"type": "chat_meta", "text": "parado pelo editor"})
            await self.hub.broadcast_panel({"type": "chat_done", "is_error": True})

    async def _refresh_active_xml(self) -> str | None:
        """Read a live native timeline summary via UXP (zero XML files!) or fall back to XML only if unsupported."""
        st = self.hub.state
        proj, seq = st.get("project"), st.get("sequence")
        if not (self.hub.is_premiere_connected and proj and seq):
            return None
        try:
            tl = await self.hub.call_premiere("readTimeline", {}, timeout=15.0)
            clips = tl.get("clips") or []
            v_n = sum(1 for c in clips if c.get("kind") == "video")
            a_n = sum(1 for c in clips if c.get("kind") == "audio")
            self._live_timeline_note = f"clips_ao_vivo={v_n}V/{a_n}A (use premiere_state(include_clips=True) ou premiere_build_sequence(mode='native'))"
            return None
        except Exception:
            self._live_timeline_note = None
            return None

    def _compact_context(self) -> str:
        st = self.hub.state
        proj = st.get("project") or "-"
        seq = st.get("sequence") or "-"
        sz = st.get("frame_size") or "-"
        ph = f"{float(st.get('playhead_s') or 0):.2f}s"
        sel = len(st.get("selection") or [])
        live_bit = f" | {self._live_timeline_note}" if getattr(self, "_live_timeline_note", None) else ""
        return (
            f"[Premiere ao vivo] projeto={proj} | seq={seq} ({sz}) | playhead={ph} | sel={sel}{live_bit}\n"
            f"(Monte direto no Premiere com premiere_build_sequence(mode='native') SEM XML para não duplicar clipes; use premiere_state(include_clips=True) para ler a timeline. "
            f"No modo nativo UXP, clipes verticais já vêm em pé da câmera -> rotation_deg=0 e só escala se 4K em timeline 1080p [50%]; clipes horizontais em timeline vertical 9:16 levam rotation_deg=90 + escala [50% em 4K→1080p, 100% em 1080p].)\n"
        )

    async def _run_tool_and_emit(self, name: str, args: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
        short = name.replace("mcp__claudio__", "")
        lbl = _tool_label(short, args)
        t0 = time.monotonic()
        await self.hub.broadcast_panel({"type": "chat_tool_start", "tool": short, "label": lbl})
        await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": lbl})
        out_txt, artifacts, images = await asyncio.to_thread(tools_bridge.execute_tool, short, args)
        dur_s = round(time.monotonic() - t0, 1)
        self._record_event({"kind": "tool", "label": lbl, "duration_s": dur_s})
        for art in artifacts:
            await self.hub.emit_artifact(art)
            self._record_event({"kind": "artifact", "artifact": art})
        for img in images:
            await self.hub.broadcast_panel({"type": "chat_image", "media_type": img["media_type"], "data": img["data"]})
            self._record_event({"kind": "image", "media_type": img["media_type"], "data": img["data"]})
        await self.hub.broadcast_panel({"type": "chat_tool_done", "duration_s": dur_s})
        await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": f"{self.provider}/{self.model} · analisando resultado…"})
        return out_txt, images

    async def send(
        self,
        text: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        job_root: str | None = None,
        project_path: str | None = None,
    ) -> dict[str, Any]:
        if self._proc and self._proc.returncode is None:
            return {"ok": False, "error": "Já existe uma resposta em andamento."}
        proj = project_path or self.hub.state.get("project")
        if proj:
            self.load_for_project(str(proj))
        prov = (provider or self.provider or "claude").strip().lower()
        mdl = model or self.model or PROVIDER_MODELS.get(prov, [{"id": "sonnet"}])[0]["id"]
        self.provider, self.model = prov, mdl
        try:
            config.set_setting("chat_provider", prov)
            config.set_setting("chat_model", mdl)
        except OSError:
            pass
        self._cancel_event = asyncio.Event()
        self.history.append({"role": "user", "text": text})
        self._record_event({"kind": "user", "text": text})
        await self.hub.broadcast_panel({"type": "chat_user", "text": text})
        self._active_xml = await self._refresh_active_xml()
        await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": f"{prov}/{mdl} · pensando…"})

        try:
            if prov == "gemini":
                if _find_agy_exe():
                    return await self._send_agy_cli(text, mdl, job_root)
                return await self._send_gemini(text, mdl)
            if prov == "openai":
                if _find_cli("codex"):
                    return await self._send_codex_cli(text, mdl, job_root)
                return await self._send_openai(text, mdl)
            if prov == "ollama":
                return await self._send_ollama(text, mdl)
            # claude (default)
            backend = str(config.env("CHAT_BACKEND", "claude_code")).strip().lower()
            if backend == "anthropic" or not _find_claude_exe():
                return await self._send_anthropic(text, mdl)
            return await self._send_claude_code(text, mdl, job_root)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            await self.hub.broadcast_panel({"type": "chat_assistant", "text": f"Erro ({prov}/{mdl}): {err}"})
            await self.hub.broadcast_panel({"type": "chat_done", "is_error": True})
            return {"ok": False, "error": err}
        finally:
            self._cancel_event = None
            await self.hub.broadcast_panel({"type": "activity", "state": "done", "label": ""})

    # ── 1. Claude Code CLI (/login) ──

    async def _send_claude_code(self, text: str, model: str, job_root: str | None) -> dict[str, Any]:
        mcp_cfg = _write_lean_mcp_config()
        exe = _find_claude_exe() or "claude"
        args = [
            exe, "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--model", model,
            "--strict-mcp-config",
            "--mcp-config", str(mcp_cfg),
            "--allowedTools", "mcp__claudio,Read,Glob,Grep",
            "--disallowedTools", "Bash,PowerShell,Edit,Write,NotebookEdit",
            "--tools", "Read,Glob,Grep,ToolSearch",
        ]
        if self.session_id:
            args.extend(["--resume", self.session_id])
        prompt = self._compact_context() + text
        cwd = config.local_path(job_root) if job_root else (
            str(config.job_of(self.hub.state["project"])) if self.hub.state.get("project") else os.path.expanduser("~")
        )
        self._proc = await _spawn_cli(args, cwd=cwd, use_stdin=True)
        assert self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(prompt.encode("utf-8"))
        await self._proc.stdin.drain()
        self._proc.stdin.close()

        reply_chunks: list[str] = []
        cost_usd = None
        async for raw_line in self._proc.stdout:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("session_id"):
                self.session_id = ev["session_id"]
            etype = ev.get("type")
            if etype == "assistant":
                for b in (ev.get("message") or {}).get("content") or []:
                    if b.get("type") == "text" and b.get("text"):
                        reply_chunks.append(b["text"])
                        self._record_event({"kind": "assistant", "text": b["text"]})
                        await self.hub.broadcast_panel({"type": "chat_assistant", "text": b["text"]})
                    elif b.get("type") == "tool_use":
                        name = str(b.get("name", "")).replace("mcp__claudio__", "")
                        lbl = _tool_label(name, b.get("input") if isinstance(b.get("input"), dict) else None)
                        self._record_event({"kind": "tool", "label": lbl})
                        await self.hub.broadcast_panel({"type": "chat_tool_start", "tool": name, "label": lbl})
                        await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": lbl})
            elif etype == "user":
                for r in (ev.get("message") or {}).get("content") or []:
                    if r.get("type") != "tool_result":
                        continue
                    for art in _extract_typed_artifacts(r.get("content")):
                        await self.hub.emit_artifact(art)
                        self._record_event({"kind": "artifact", "artifact": art})
                    for c in (r.get("content") if isinstance(r.get("content"), list) else []):
                        if isinstance(c, dict) and c.get("type") == "image" and (c.get("source") or {}).get("data"):
                            mt = c["source"].get("media_type", "image/jpeg")
                            dt = c["source"]["data"]
                            self._record_event({"kind": "image", "media_type": mt, "data": dt})
                            await self.hub.broadcast_panel({"type": "chat_image", "media_type": mt, "data": dt})
                await self.hub.broadcast_panel({"type": "chat_tool_done"})
                await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": f"claude/{model} · analisando resultado…"})
            elif etype == "result":
                cost_usd = ev.get("total_cost_usd")
                self._save_state()
                await self.hub.broadcast_panel({
                    "type": "chat_done",
                    "duration_ms": ev.get("duration_ms"),
                    "cost_usd": cost_usd,
                    "is_error": bool(ev.get("is_error")),
                })

        rc = await self._proc.wait()
        self._proc = None
        full_reply = "\n".join(reply_chunks)
        if full_reply:
            self.history.append({"role": "assistant", "text": full_reply})
            self._save_state()
        return {"ok": rc == 0, "reply": full_reply, "session_id": self.session_id, "cost_usd": cost_usd}

    # ── 2a. Google Antigravity CLI (`agy` — conta Google, Gemini 4 Neon/Carbon/Hydrogen, sem API key!) ──

    async def _send_agy_cli(self, text: str, model: str, job_root: str | None) -> dict[str, Any]:
        exe = _find_agy_exe() or "agy"
        cwd = config.local_path(job_root) if job_root else (
            str(config.job_of(self.hub.state["project"])) if self.hub.state.get("project") else os.path.expanduser("~")
        )
        prompt = (
            self._compact_context()
            + "(No Antigravity CLI, use o servidor MCP `claudio-v2` via call_mcp_tool para operar o Premiere e o índice.)\n"
            + text
        )
        args = [
            exe, "-p", prompt,
            "--output-format", "stream-json",
            "--model", model,
        ]
        if str(config.env("AGY_SKIP_PERMISSIONS", "0")).strip().lower() in ("1", "true", "yes"):
            args.append("--dangerously-skip-permissions")
        else:
            args.extend(["--mode", str(config.env("AGY_MODE", "auto"))])
        if self.agy_conversation_id:
            args.extend(["--conversation", self.agy_conversation_id])

        self._proc = await _spawn_cli(args, cwd=cwd)
        assert self._proc.stdout
        step_texts: dict[int, list[str]] = {}
        emitted_chunks: list[str] = []
        active_tool_steps: set[int] = set()
        status_ok = True
        err_msg: str | None = None

        async for raw_line in self._proc.stdout:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            etype = str(ev.get("event") or "").lower()
            if ev.get("conversation_id"):
                self.agy_conversation_id = str(ev["conversation_id"])

            if etype == "step_update":
                su = ev.get("step_update") or {}
                if su.get("conversation_id"):
                    self.agy_conversation_id = str(su["conversation_id"])
                stype = str(su.get("step_type") or "").lower()
                sstate = str(su.get("state") or "").upper()
                sidx = int(su.get("step_index") or 0)

                if stype == "tool":
                    tinfo = su.get("tool_info") or {}
                    raw_name = str(su.get("tool_name") or tinfo.get("name") or "")
                    params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), dict) else None
                    if raw_name == "call_mcp_tool" and params and params.get("ToolName"):
                        short = str(params["ToolName"])
                        tool_args = params.get("Arguments") if isinstance(params.get("Arguments"), dict) else None
                    else:
                        short = raw_name.replace("claudio-v2__", "").replace("mcp__claudio__", "").replace("claudio__", "")
                        tool_args = params
                    lbl = _tool_label(short or "tool", tool_args)
                    if sstate == "ACTIVE" and sidx not in active_tool_steps:
                        active_tool_steps.add(sidx)
                        self._record_event({"kind": "tool", "label": lbl})
                        await self.hub.broadcast_panel({"type": "chat_tool_start", "tool": short, "label": lbl})
                        await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": lbl})
                    elif sstate == "DONE":
                        if sidx not in active_tool_steps:
                            active_tool_steps.add(sidx)
                            self._record_event({"kind": "tool", "label": lbl})
                            await self.hub.broadcast_panel({"type": "chat_tool_start", "tool": short, "label": lbl})
                        out = tinfo.get("output")
                        if out:
                            for art in _extract_typed_artifacts(out):
                                await self.hub.emit_artifact(art)
                                self._record_event({"kind": "artifact", "artifact": art})
                        dur_s = su.get("duration_seconds")
                        await self.hub.broadcast_panel({"type": "chat_tool_done", "duration_s": round(float(dur_s), 1) if dur_s is not None else None})
                        await self.hub.broadcast_panel({"type": "activity", "state": "running", "label": f"gemini/{model} · analisando resultado…"})

                elif stype == "agent_response":
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        step_texts.setdefault(sidx, []).append(delta)
                    if sstate == "DONE":
                        chunk = "".join(step_texts.pop(sidx, [])).strip()
                        if chunk:
                            emitted_chunks.append(chunk)
                            self._record_event({"kind": "assistant", "text": chunk})
                            await self.hub.broadcast_panel({"type": "chat_assistant", "text": chunk})

            elif etype == "result":
                res_obj = ev.get("result") or {}
                if res_obj.get("conversation_id"):
                    self.agy_conversation_id = str(res_obj["conversation_id"])
                status_ok = str(res_obj.get("status") or "SUCCESS").upper() == "SUCCESS"
                if res_obj.get("error"):
                    err_msg = str(res_obj["error"])
                # Fallback if final text arrived only in result.response
                resp_txt = str(res_obj.get("response") or "").strip()
                if resp_txt and not emitted_chunks:
                    emitted_chunks.append(resp_txt)
                    self._record_event({"kind": "assistant", "text": resp_txt})
                    await self.hub.broadcast_panel({"type": "chat_assistant", "text": resp_txt})

        stderr_txt = ""
        if self._proc.stderr:
            stderr_txt = (await self._proc.stderr.read()).decode("utf-8", "replace").strip()
        rc = await self._proc.wait()
        self._proc = None

        full_reply = "\n".join(emitted_chunks).strip()
        if not full_reply and (rc != 0 or not status_ok):
            msg = err_msg or stderr_txt[:300] or f"agy saiu com código {rc}"
            await self.hub.broadcast_panel({"type": "chat_assistant", "text": f"Erro (gemini/{model}): {msg}"})
        if full_reply:
            self.history.append({"role": "assistant", "text": full_reply})
            self._save_state()
        ok = rc == 0 and status_ok
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": not ok})
        return {"ok": ok, "reply": full_reply, "provider": "gemini", "model": model, "conversation_id": self.agy_conversation_id}

    # ── 2b. Google Gemini API (fallback se preferir GEMINI_API_KEY) ──

    async def _send_gemini(self, text: str, model: str) -> dict[str, Any]:
        key = get_api_key("gemini_api_key", "GEMINI_API_KEY", "GOOGLE_API_KEY")
        if not key:
            raise RuntimeError(
                "Gemini CLI não instalado (sem API key: rode `npm i -g @google/gemini-cli && gemini` para logar com sua conta Google) "
                "e GEMINI_API_KEY não configurada."
            )
        contents: list[dict[str, Any]] = []
        for h in self.history[-16:]:
            role = "model" if h["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": h["text"]}]})
        tools = tools_bridge.gemini_tools()
        sys_txt = tools_bridge.system_prompt(self._compact_context())

        reply_parts: list[str] = []
        async with httpx.AsyncClient(timeout=180.0) as client:
            for _step in range(10):
                if self._cancel_event and self._cancel_event.is_set():
                    break
                r = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    params={"key": key},
                    json={
                        "systemInstruction": {"parts": [{"text": sys_txt}]},
                        "contents": contents,
                        "tools": tools,
                    },
                )
                if r.status_code != 200:
                    raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
                data = r.json()
                parts = (((data.get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
                contents.append({"role": "model", "parts": parts})

                fcalls = [p["functionCall"] for p in parts if "functionCall" in p]
                for p in parts:
                    if p.get("text"):
                        reply_parts.append(p["text"])
                        await self.hub.broadcast_panel({"type": "chat_assistant", "text": p["text"]})
                if not fcalls:
                    break

                resp_parts: list[dict[str, Any]] = []
                for fc in fcalls:
                    out_txt, imgs = await self._run_tool_and_emit(fc["name"], fc.get("args") or {})
                    resp_parts.append({"functionResponse": {"name": fc["name"], "response": {"result": out_txt}}})
                    for im in imgs:
                        resp_parts.append({"inlineData": {"mimeType": im["media_type"], "data": im["data"]}})
                contents.append({"role": "user", "parts": resp_parts})

        full_reply = "\n".join(reply_parts)
        if full_reply:
            self.history.append({"role": "assistant", "text": full_reply})
            self._record_event({"kind": "assistant", "text": full_reply})
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": False})
        return {"ok": True, "reply": full_reply, "provider": "gemini", "model": model}

    # ── 3a. OpenAI Codex CLI (conta ChatGPT Plus/Pro — sem API key!) ──

    async def _send_codex_cli(self, text: str, model: str, job_root: str | None) -> dict[str, Any]:
        exe = _find_cli("codex") or "codex"
        mcp_cmd, mcp_args = _mcp_server_command()
        cwd = config.local_path(job_root) if job_root else (
            str(config.job_of(self.hub.state["project"])) if self.hub.state.get("project") else os.path.expanduser("~")
        )
        prompt = self._compact_context() + text
        args = [
            exe, "exec",
            "--json",
            "-m", model,
            "-c", f"mcp_servers.claudio.command={json.dumps(mcp_cmd)}",
        ]
        if mcp_args:
            args.extend(["-c", f"mcp_servers.claudio.args={json.dumps(mcp_args)}"])
        args.append(prompt)
        self._proc = await _spawn_cli(args, cwd=cwd)
        assert self._proc.stdout
        reply_chunks: list[str] = []
        async for raw_line in self._proc.stdout:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            itype = str(item.get("type") or ev.get("type") or "").lower()
            if itype in ("agent_message", "assistant_message", "message") and (item.get("text") or ev.get("text")):
                txt = str(item.get("text") or ev.get("text"))
                reply_chunks.append(txt)
                await self.hub.broadcast_panel({"type": "chat_assistant", "text": txt})
            elif "mcp" in itype or "tool" in itype:
                tname = str(item.get("tool") or item.get("name") or ev.get("name") or "").replace("mcp__claudio__", "")
                if tname and ev.get("type", "").endswith("started"):
                    await self.hub.broadcast_panel({"type": "chat_tool_start", "tool": tname})
                res_payload = item.get("result") or item.get("output") or ev.get("result")
                if res_payload:
                    for art in _extract_typed_artifacts(res_payload):
                        await self.hub.emit_artifact(art)
                    await self.hub.broadcast_panel({"type": "chat_tool_done"})

        rc = await self._proc.wait()
        self._proc = None
        full_reply = "\n".join(reply_chunks).strip()
        if full_reply:
            self.history.append({"role": "assistant", "text": full_reply})
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": rc != 0})
        return {"ok": rc == 0, "reply": full_reply, "provider": "openai", "model": model}

    # ── 3b. OpenAI / ChatGPT API (fallback se preferir OPENAI_API_KEY) ──

    async def _send_openai(self, text: str, model: str) -> dict[str, Any]:
        key = get_api_key("openai_api_key", "OPENAI_API_KEY")
        if not key:
            raise RuntimeError(
                "Codex CLI não instalado (sem API key: rode `npm i -g @openai/codex && codex login` para logar com sua conta ChatGPT) "
                "e OPENAI_API_KEY não configurada."
            )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": tools_bridge.system_prompt(self._compact_context())},
            *[{"role": m["role"], "content": m["text"]} for m in self.history[-16:]],
        ]
        tools = tools_bridge.openai_tools()
        reply_parts: list[str] = []

        async with httpx.AsyncClient(timeout=180.0) as client:
            for _step in range(10):
                if self._cancel_event and self._cancel_event.is_set():
                    break
                r = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={"model": model, "messages": messages, "tools": tools},
                )
                if r.status_code != 200:
                    raise RuntimeError(f"OpenAI HTTP {r.status_code}: {r.text[:300]}")
                msg = (r.json().get("choices") or [{}])[0].get("message") or {}
                messages.append(msg)
                if msg.get("content"):
                    reply_parts.append(msg["content"])
                    await self.hub.broadcast_panel({"type": "chat_assistant", "text": msg["content"]})
                tcalls = msg.get("tool_calls") or []
                if not tcalls:
                    break
                extra_imgs: list[dict[str, Any]] = []
                for tc in tcalls:
                    fn = tc.get("function") or {}
                    try:
                        fargs = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        fargs = {}
                    out_txt, imgs = await self._run_tool_and_emit(fn.get("name", ""), fargs)
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out_txt})
                    for im in imgs:
                        extra_imgs.append({"type": "image_url", "image_url": {"url": f"data:{im['media_type']};base64,{im['data']}"}})
                if extra_imgs:
                    messages.append({"role": "user", "content": [{"type": "text", "text": "Imagens retornadas pela ferramenta:"}, *extra_imgs]})

        full_reply = "\n".join(reply_parts)
        if full_reply:
            self.history.append({"role": "assistant", "text": full_reply})
            self._record_event({"kind": "assistant", "text": full_reply})
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": False})
        return {"ok": True, "reply": full_reply, "provider": "openai", "model": model}

    # ── 4. Local Ollama (RTX 3060 — zero credits, native tool calling + WoL) ──

    async def _send_ollama(self, text: str, model: str) -> dict[str, Any]:
        base = ollama_wol.ollama_url()
        if not base:
            raise RuntimeError("Ollama não configurado em ~/.config/claudio/settings.json.")
        if not ollama_wol.is_alive(timeout=2.0):
            loop = asyncio.get_running_loop()
            ok, note = await asyncio.to_thread(
                ollama_wol.ensure_online,
                lambda f, ln: asyncio.run_coroutine_threadsafe(self.hub.emit_progress("ollama", f, ln), loop),
            )
            await self.hub.emit_progress("ollama", 1.0, note or "pronto", state="done")
            if not ok:
                raise RuntimeError(note or "Ollama offline")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": tools_bridge.system_prompt(self._compact_context())},
            *[{"role": m["role"], "content": m["text"]} for m in self.history[-12:]],
        ]
        tools = tools_bridge.openai_tools()
        reply_parts: list[str] = []

        async with httpx.AsyncClient(timeout=300.0) as client:
            for _step in range(8):
                if self._cancel_event and self._cancel_event.is_set():
                    break
                r = await client.post(
                    f"{base}/api/chat",
                    json={
                        "model": model,
                        "stream": False,
                        "think": False,
                        "keep_alive": str(config.env("OLLAMA_KEEP_ALIVE", "2m")),
                        "options": {"temperature": 0.2, "num_ctx": 8192},
                        "messages": messages,
                        "tools": tools,
                    },
                )
                if r.status_code != 200:
                    raise RuntimeError(f"Ollama HTTP {r.status_code}: {r.text[:300]}")
                msg = r.json().get("message") or {}
                messages.append(msg)
                if msg.get("content"):
                    reply_parts.append(msg["content"])
                    await self.hub.broadcast_panel({"type": "chat_assistant", "text": msg["content"]})
                tcalls = msg.get("tool_calls") or []
                if not tcalls:
                    break
                for tc in tcalls:
                    fn = tc.get("function") or {}
                    fargs = fn.get("arguments") or {}
                    if isinstance(fargs, str):
                        try:
                            fargs = json.loads(fargs)
                        except ValueError:
                            fargs = {}
                    out_txt, imgs = await self._run_tool_and_emit(fn.get("name", ""), fargs)
                    messages.append({"role": "tool", "content": out_txt})
                    if imgs:
                        messages.append({
                            "role": "user",
                            "content": "Analise estas imagens retornadas pela ferramenta.",
                            "images": [im["data"] for im in imgs[:2]],
                        })

        full_reply = "\n".join(reply_parts)
        if full_reply:
            self.history.append({"role": "assistant", "text": full_reply})
            self._record_event({"kind": "assistant", "text": full_reply})
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": False})
        return {"ok": True, "reply": full_reply, "provider": "ollama", "model": model}

    # ── Fallback: direct Anthropic API ──

    async def _send_anthropic(self, text: str, model: str) -> dict[str, Any]:
        key = get_api_key("anthropic_api_key", "ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("Claude Code CLI não encontrado e ANTHROPIC_API_KEY ausente.")
        import anthropic  # type: ignore

        client = anthropic.AsyncAnthropic(api_key=key)
        mdl_map = {"haiku": "claude-haiku-4-5", "sonnet": "claude-sonnet-4-5", "opus": "claude-opus-4-5"}
        msgs = [{"role": m["role"], "content": m["text"]} for m in self.history[-20:]]
        resp = await client.messages.create(
            model=mdl_map.get(model, model),
            max_tokens=2048,
            system=tools_bridge.system_prompt(self._compact_context()),
            messages=msgs,  # type: ignore[arg-type]
        )
        reply = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        self.history.append({"role": "assistant", "text": reply})
        await self.hub.broadcast_panel({"type": "chat_assistant", "text": reply})
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": False})
        return {"ok": True, "reply": reply}
