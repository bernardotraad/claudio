"""claudio.extras.ollama_wol — Optional local Ollama VLM/grammar client + Home Assistant Wake-on-LAN."""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

from claudio import config


def ollama_url() -> str | None:
    u = config.env("OLLAMA")
    return str(u).rstrip("/") if u else None


def is_alive(timeout: float = 3.0) -> bool:
    base = ollama_url()
    if not base:
        return False
    try:
        with config.urlopen(f"{base}/api/tags", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def wake_via_home_assistant(wait_seconds: int = 300) -> dict[str, Any]:
    """Turn on the remote GPU desktop via Home Assistant switch entity and wait for Ollama."""
    if is_alive():
        return {"ok": True, "already_up": True}
    ha_url = config.env("WAKE_HA_URL")
    entity = config.env("WAKE_HA_ENTITY")
    token_file = Path(os.path.expanduser("~/.config/claudio/ha_token"))
    token = os.environ.get("CLAUDIO_HA_TOKEN") or (token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else None)
    if not (ha_url and entity and token):
        return {"ok": False, "error": "WAKE_HA_URL, WAKE_HA_ENTITY ou ~/.config/claudio/ha_token não configurados."}

    req = urllib.request.Request(
        f"{str(ha_url).rstrip('/')}/api/services/switch/turn_on",
        data=json.dumps({"entity_id": entity}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with config.urlopen(req, timeout=15) as r:
        if r.status >= 400:
            return {"ok": False, "error": f"Home Assistant retornou HTTP {r.status}"}

    t0 = time.time()
    while time.time() - t0 < wait_seconds:
        if is_alive(timeout=3.0):
            return {"ok": True, "already_up": False, "waited_s": round(time.time() - t0, 1)}
        time.sleep(4)
    return {"ok": False, "error": f"Desktop não respondeu no Ollama em {wait_seconds}s"}


def describe_frame(image_bytes: bytes, prompt: str, model: str | None = None, think: bool = False) -> str:
    base = ollama_url()
    if not base:
        raise RuntimeError("CLAUDIO_OLLAMA não configurado")
    mdl = model or str(config.env("VLM_MODEL", "qwen3-vl:8b-instruct"))
    payload = {
        "model": mdl,
        "stream": False,
        "think": think,
        "messages": [{
            "role": "user",
            "content": prompt,
            "images": [base64.b64encode(image_bytes).decode("ascii")],
        }],
    }
    req = urllib.request.Request(
        f"{base}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with config.urlopen(req, timeout=300) as r:
        data = json.loads(r.read().decode("utf-8"))
    return str((data.get("message") or {}).get("content") or "").strip()


def chat_json(
    prompt: str,
    schema: dict[str, Any],
    *,
    system: str | None = None,
    model: str | None = None,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Structured JSON completion against the configured Ollama server (never wakes remote host)."""
    base = ollama_url()
    if not base:
        raise RuntimeError("CLAUDIO_OLLAMA não configurado")
    mdl = model or str(config.env("LLM_MODEL", "qwen3:8b"))
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": mdl,
        "stream": False,
        "think": False,
        "format": schema,
        "options": {"temperature": 0.1},
        "messages": messages,
    }
    req = urllib.request.Request(
        f"{base}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with config.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    raw = str((data.get("message") or {}).get("content") or "{}").strip()
    try:
        return json.loads(raw)
    except ValueError:
        return {}
