"""claudio.daemon.chat — Chat orchestrator for the UXP panel with typed artifacts (zero regex on Markdown).

Default backend: Claude Code CLI (`claude -p --output-format stream-json --strict-mcp-config <only claudio-v2>`)
so Bernardo reuses his existing /login subscription with ~4k tool tokens instead of ~120k.
Optional backend: direct Anthropic Python SDK when CLAUDIO_CHAT_BACKEND=anthropic.

Crucially, artifacts (sequence XMLs, alpha MOV overlays, SRTs, MOGRT plans, ducking plans) are
captured structurally from tool_result JSON payloads and pushed as typed WebSocket events!
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from claudio import config
from claudio.daemon.premiere_hub import PremiereHub


def _find_claude_exe() -> str:
    for cand in (
        config.env("CLAUDE"),
        os.path.expanduser("~/.local/bin/claude"),
        os.path.expanduser("~/.local/bin/claude.exe"),
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
        shutil.which("claude"),
    ):
        if cand and os.path.isfile(str(cand)):
            return str(cand)
    return "claude"


def _write_lean_mcp_config() -> Path:
    """Create a strict MCP config loading ONLY claudio-v2 (never the 445-tool premiere-pro-mcp)."""
    exe = shutil.which("claudio-mcp") or os.path.join(os.path.dirname(os.sys.executable), "claudio-mcp")
    cfg = {"mcpServers": {"claudio": {"command": exe, "args": []}}}
    p = Path(tempfile.gettempdir()) / "claudio-v2-panel-mcp.json"
    p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return p


def _extract_typed_artifacts(tool_result_content: Any) -> list[dict[str, Any]]:
    """Extract structured `artifact` objects directly from tool JSON outputs (zero regex)."""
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


class ChatSession:
    def __init__(self, hub: PremiereHub) -> None:
        self.hub = hub
        self.session_id: str | None = None
        self.model: str = str(config.env("CHAT_MODEL", "sonnet"))
        self._proc: asyncio.subprocess.Process | None = None
        self.history: list[dict[str, Any]] = []

    def reset(self) -> None:
        self.session_id = None
        self.history.clear()

    async def stop(self) -> None:
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            await self.hub.broadcast_panel({"type": "chat_meta", "text": "parado pelo editor"})

    def _compact_context(self) -> str:
        """Compact 4-line live state header (never a 15-rule essay repeated every turn)."""
        st = self.hub.state
        proj = st.get("project") or "-"
        seq = st.get("sequence") or "-"
        sz = st.get("frame_size") or "-"
        ph = f"{float(st.get('playhead_s') or 0):.2f}s"
        sel = len(st.get("selection") or [])
        return f"[Premiere ao vivo] projeto={proj} | seq={seq} ({sz}) | playhead={ph} | sel={sel}\n"

    async def send(self, text: str, model: str | None = None, job_root: str | None = None) -> dict[str, Any]:
        if self._proc and self._proc.returncode is None:
            return {"ok": False, "error": "Já existe uma resposta em andamento."}
        mdl = model or self.model
        self.model = mdl
        self.history.append({"role": "user", "text": text})
        await self.hub.broadcast_panel({"type": "chat_user", "text": text})

        backend = str(config.env("CHAT_BACKEND", "claude_code")).strip().lower()
        if backend == "anthropic":
            return await self._send_anthropic(text, mdl)
        return await self._send_claude_code(text, mdl, job_root)

    async def _send_claude_code(self, text: str, model: str, job_root: str | None) -> dict[str, Any]:
        mcp_cfg = _write_lean_mcp_config()
        args = [
            _find_claude_exe(),
            "-p",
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
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd if os.path.isdir(cwd) else None,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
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
                        await self.hub.broadcast_panel({"type": "chat_assistant", "text": b["text"]})
                    elif b.get("type") == "tool_use":
                        name = str(b.get("name", "")).replace("mcp__claudio__", "")
                        await self.hub.broadcast_panel({"type": "chat_tool_start", "tool": name})
            elif etype == "user":
                for r in (ev.get("message") or {}).get("content") or []:
                    if r.get("type") != "tool_result":
                        continue
                    for art in _extract_typed_artifacts(r.get("content")):
                        await self.hub.emit_artifact(art)
                    for c in (r.get("content") if isinstance(r.get("content"), list) else []):
                        if isinstance(c, dict) and c.get("type") == "image" and (c.get("source") or {}).get("data"):
                            await self.hub.broadcast_panel({
                                "type": "chat_image",
                                "media_type": c["source"].get("media_type", "image/jpeg"),
                                "data": c["source"]["data"],
                            })
                await self.hub.broadcast_panel({"type": "chat_tool_done"})
            elif etype == "result":
                cost_usd = ev.get("total_cost_usd")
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
        return {"ok": rc == 0, "reply": full_reply, "session_id": self.session_id, "cost_usd": cost_usd}

    async def _send_anthropic(self, text: str, model: str) -> dict[str, Any]:
        """Optional direct Anthropic API backend (requires `claudio[anthropic]` + ANTHROPIC_API_KEY)."""
        import anthropic  # type: ignore

        client = anthropic.AsyncAnthropic()
        mdl_map = {"haiku": "claude-haiku-4-5", "sonnet": "claude-sonnet-4-5", "opus": "claude-opus-4-5"}
        msgs = [{"role": m["role"], "content": m["text"]} for m in self.history[-20:]]
        resp = await client.messages.create(
            model=mdl_map.get(model, model),
            max_tokens=2048,
            system="Você é o Cláudio v2, assistente de edição no Premiere Pro. Seja direto e objetivo.\n" + self._compact_context(),
            messages=msgs,  # type: ignore[arg-type]
        )
        reply = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        self.history.append({"role": "assistant", "text": reply})
        await self.hub.broadcast_panel({"type": "chat_assistant", "text": reply})
        await self.hub.broadcast_panel({"type": "chat_done", "is_error": False})
        return {"ok": True, "reply": reply}
