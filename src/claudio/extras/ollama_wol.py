"""claudio.extras.ollama_wol — Local Ollama VLM/LLM client (RTX 3060 12GB) + Home Assistant / Magic Packet WoL.

Defaults to `gemma4:12b` with `think: false` and `num_ctx: 4096` (~8.0 GB weights + ~1.2 GB KV cache ->
fits 100% in 12 GB VRAM with zero CPU spillover). Supports instant override via `vlm_model`/`llm_model`
in `~/.config/claudio/settings.json` (e.g. `qwen3-vl:8b-instruct` when Premiere shares desktop VRAM).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from claudio import config

DEFAULT_MODEL = "gemma4:12b"
WAIT_BOOT = 300


def ollama_url() -> str | None:
    u = config.env("OLLAMA")
    return str(u).rstrip("/") if u else None


def default_model(kind: str = "vlm") -> str:
    if kind == "llm":
        return str(config.env("LLM_MODEL") or config.env("VLM_MODEL") or DEFAULT_MODEL)
    return str(config.env("VLM_MODEL") or DEFAULT_MODEL)


def _req(path: str, body: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    base = ollama_url()
    if not base:
        raise RuntimeError("CLAUDIO_OLLAMA não configurado em ~/.config/claudio/settings.json")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    with config.urlopen(req, timeout=int(timeout)) as r:
        return json.loads(r.read().decode("utf-8"))


def is_alive(timeout: float = 3.0) -> bool:
    if not ollama_url():
        return False
    try:
        return bool(_req("/api/version", timeout=timeout).get("version"))
    except Exception:
        return False


def loaded(model: str | None = None) -> bool:
    """Return True if the target model is already resident in Ollama memory."""
    target = model or default_model()
    try:
        models = _req("/api/ps", timeout=5.0).get("models") or []
        return any(m.get("name") == target or m.get("model") == target for m in models)
    except Exception:
        return False


def gpu_check(model: str | None = None) -> str | None:
    """Return None when the loaded model fits 100% in VRAM, else a clear warning string."""
    target = model or default_model()
    try:
        for m in _req("/api/ps", timeout=5.0).get("models") or []:
            if m.get("name") == target or m.get("model") == target:
                size = float(m.get("size") or 0)
                vram = float(m.get("size_vram") or 0)
                if size > 0 and vram < size * 0.98:
                    pct = round(100.0 * (1.0 - vram / size))
                    return (
                        f"{pct}% do modelo {target} vazou para a CPU/RAM "
                        "(Premiere aberto na 3060? Considere vlm_model='qwen3-vl:8b-instruct')."
                    )
    except Exception:
        pass
    return None


def _ha_token() -> str | None:
    tok = config.env("WAKE_HA_TOKEN") or os.environ.get("CLAUDIO_HA_TOKEN")
    if tok:
        return str(tok).strip()
    token_file = Path(os.path.expanduser(str(config.env("WAKE_HA_TOKEN_FILE", "~/.config/claudio/ha_token"))))
    if token_file.is_file():
        return token_file.read_text(encoding="utf-8").strip() or None
    return None


def send_magic_packet(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> None:
    raw = bytes.fromhex(mac.replace(":", "").replace("-", "").strip())
    if len(raw) != 6:
        raise ValueError(f"MAC inválido para Wake-on-LAN: {mac}")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(b"\xff" * 6 + raw * 16, (broadcast, int(port)))
    finally:
        sock.close()


def wake_desktop() -> str | None:
    """Wake the GPU desktop: Home Assistant first (works away from home via Tailscale), else LAN Magic Packet."""
    ha_url = config.env("WAKE_HA_URL")
    entity = config.env("WAKE_HA_ENTITY")
    token = _ha_token()
    if ha_url and entity and token:
        domain = str(entity).split(".", 1)[0]
        req = urllib.request.Request(
            f"{str(ha_url).rstrip('/')}/api/services/{domain}/turn_on",
            data=json.dumps({"entity_id": str(entity)}).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        with config.urlopen(req, timeout=15) as r:
            if r.status >= 400:
                raise RuntimeError(f"Home Assistant retornou HTTP {r.status}")
        return f"Home Assistant ({entity})"

    mac = config.env("WAKE_MAC")
    if mac:
        send_magic_packet(str(mac), str(config.env("WAKE_BROADCAST", "255.255.255.255")))
        return "Wake-on-LAN (Magic Packet)"
    return None


def ensure_online(
    progress: Callable[[float, str], None] = lambda *_: None,
    *,
    wait_seconds: int = WAIT_BOOT,
) -> tuple[bool, str | None]:
    """Ensure Ollama is reachable, waking the RTX 3060 desktop via HA or WoL if offline."""
    if not ollama_url():
        return False, "Ollama não configurado (defina `ollama` em ~/.config/claudio/settings.json)"
    if is_alive():
        return True, None
    try:
        how = wake_desktop()
    except Exception as e:
        return False, f"Ollama offline e falha ao acordar o desktop: {e}"
    if not how:
        return False, f"Ollama offline em {ollama_url()} (configure wake_ha_* ou wake_mac para acordar o PC)"

    t0 = time.time()
    while time.time() - t0 < wait_seconds:
        elapsed = int(time.time() - t0)
        progress(min(0.98, elapsed / max(wait_seconds, 1)), f"ligando desktop via {how}… {elapsed}s")
        if is_alive(timeout=3.0):
            return True, f"desktop acordado via {how} em {elapsed}s"
        time.sleep(5)
    return False, f"desktop acionado via {how}, mas Ollama não respondeu em {wait_seconds}s"


def wake_via_home_assistant(wait_seconds: int = WAIT_BOOT) -> dict[str, Any]:
    """Backward-compatible wrapper around `ensure_online`."""
    if is_alive():
        return {"ok": True, "already_up": True}
    ok, note = ensure_online(wait_seconds=wait_seconds)
    return {"ok": ok, "already_up": False, "note": note} if ok else {"ok": False, "error": note}


def ask(
    prompt: str,
    *,
    schema: dict[str, Any] | None = None,
    images: list[bytes] | tuple[bytes, ...] = (),
    system: str | None = None,
    model: str | None = None,
    think: bool = False,
    ctx: int = 4096,
    timeout: float = 300.0,
) -> Any:
    """Single low-temperature Ollama /api/chat call with `think: false` and safe VRAM `num_ctx`."""
    mdl = model or default_model("vlm" if images else "llm")
    msgs: list[dict[str, Any]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    user_msg: dict[str, Any] = {"role": "user", "content": prompt}
    if images:
        user_msg["images"] = [base64.b64encode(im).decode("ascii") for im in images]
    msgs.append(user_msg)

    body: dict[str, Any] = {
        "model": mdl,
        "stream": False,
        "think": think,
        "keep_alive": str(config.env("OLLAMA_KEEP_ALIVE", "2m")),
        "options": {"temperature": 0.1, "num_ctx": int(ctx)},
        "messages": msgs,
    }
    if schema is not None:
        body["format"] = schema
    raw = str((_req("/api/chat", body, timeout=timeout).get("message") or {}).get("content") or "").strip()
    if schema is not None:
        try:
            return json.loads(raw)
        except ValueError:
            return {}
    return raw


def vision_json(
    image_bytes: bytes,
    prompt: str,
    schema: dict[str, Any],
    *,
    model: str | None = None,
    ctx: int = 4096,
    timeout: float = 300.0,
) -> dict[str, Any]:
    res = ask(prompt, schema=schema, images=[image_bytes], model=model, think=False, ctx=ctx, timeout=timeout)
    return res if isinstance(res, dict) else {}


def describe_frame(image_bytes: bytes, prompt: str, model: str | None = None, think: bool = False) -> str:
    return str(ask(prompt, images=[image_bytes], model=model, think=think))


def chat_json(
    prompt: str,
    schema: dict[str, Any],
    *,
    system: str | None = None,
    model: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Structured JSON completion against Ollama (never wakes the desktop)."""
    res = ask(prompt, schema=schema, system=system, model=model or default_model("llm"), think=False, ctx=4096, timeout=timeout)
    return res if isinstance(res, dict) else {}
