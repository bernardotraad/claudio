"""claudio.daemon.premiere_hub — WebSocket hub bridging the Premiere Pro UXP plugin, panel UIs, and MCP tools.

Single local hub (no port fighting, no premiere-pro-mcp bridge/proxy chain):
  - Premiere UXP plugin connects to /ws/premiere and answers typed JSON-RPC calls inside executeTransaction().
  - Panel UI connects to /ws/panel and receives live Premiere state, job progress, chat stream, and typed artifacts.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from fastapi import WebSocket


class PremiereHub:
    def __init__(self) -> None:
        self._premiere_ws: WebSocket | None = None
        self._panels: set[WebSocket] = set()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.state: dict[str, Any] = {
            "connected": False,
            "project": None,
            "sequence": None,
            "frame_size": None,
            "fps": None,
            "playhead_s": 0.0,
            "selection": [],
            "tracks": [],
            "updated_at": 0.0,
        }
        self.artifacts: list[dict[str, Any]] = []
        self.active_progress: dict[str, Any] | None = None

    @property
    def is_premiere_connected(self) -> bool:
        return self._premiere_ws is not None

    async def attach_premiere(self, ws: WebSocket) -> None:
        await ws.accept()
        self._premiere_ws = ws
        self.state["connected"] = True
        self.state["updated_at"] = time.time()
        await self.broadcast_panel({"type": "premiere_state", "state": self.state})

    async def detach_premiere(self, ws: WebSocket) -> None:
        if self._premiere_ws is ws:
            self._premiere_ws = None
            self.state["connected"] = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("Premiere UXP desconectou durante o comando"))
            self._pending.clear()
            await self.broadcast_panel({"type": "premiere_state", "state": self.state})

    async def handle_premiere_message(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "rpc_response":
            req_id = str(msg.get("id") or "")
            fut = self._pending.pop(req_id, None)
            if fut and not fut.done():
                fut.set_result(msg)
            return
        if mtype == "state":
            payload = msg.get("state") or {}
            self.state.update(payload)
            self.state["connected"] = True
            self.state["updated_at"] = time.time()
            await self.broadcast_panel({"type": "premiere_state", "state": self.state})

    async def call_premiere(self, method: str, params: dict[str, Any] | None = None, timeout: float = 60.0) -> dict[str, Any]:
        if not self._premiere_ws:
            raise ConnectionError("Plugin UXP do Cláudio não está conectado ao Premiere Pro.")
        req_id = uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._premiere_ws.send_json({"type": "rpc_request", "id": req_id, "method": method, "params": params or {}})
            resp = await asyncio.wait_for(fut, timeout=timeout)
            if not resp.get("ok", True) or resp.get("error"):
                raise RuntimeError(str(resp.get("error") or "Erro desconhecido no Premiere UXP"))
            return resp.get("result") or {}
        finally:
            self._pending.pop(req_id, None)

    async def attach_panel(self, ws: WebSocket) -> None:
        await ws.accept()
        self._panels.add(ws)
        await ws.send_json({"type": "premiere_state", "state": self.state})
        if self.active_progress:
            await ws.send_json(self.active_progress)
        if self.artifacts:
            await ws.send_json({"type": "artifacts_snapshot", "artifacts": self.artifacts[-20:]})

    def detach_panel(self, ws: WebSocket) -> None:
        self._panels.discard(ws)

    async def broadcast_panel(self, event: dict[str, Any]) -> None:
        dead = []
        for ws in list(self._panels):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._panels.discard(ws)

    async def emit_artifact(self, artifact: dict[str, Any]) -> dict[str, Any]:
        entry = {"id": uuid.uuid4().hex[:8], "created_at": time.time(), **artifact}
        self.artifacts.append(entry)
        self.artifacts = self.artifacts[-50:]
        await self.broadcast_panel({"type": "artifact", "artifact": entry})
        return entry

    async def emit_progress(
        self,
        kind: str,
        fraction: float,
        label: str,
        state: str = "running",
        title: str = "",
    ) -> None:
        ev = {
            "type": "progress",
            "kind": kind,
            "title": title,
            "fraction": round(max(0.0, min(1.0, fraction)), 3),
            "label": label,
            "state": state,
        }
        self.active_progress = ev if state == "running" else None
        await self.broadcast_panel(ev)
