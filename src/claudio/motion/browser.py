"""claudio.motion.browser — make sure overlays always find a browser that matches the installed Playwright.

Every Playwright release needs its own browser build, so upgrading the package (or skipping the
`playwright install` step) used to break overlays with "Executable doesn't exist". The matching
build is now downloaded on first use; without internet, an installed Chrome/Edge is used instead.
"""
from __future__ import annotations

import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from claudio import config

INSTALL_ARGS = ["-m", "playwright", "install", "--only-shell", "chromium"]
FALLBACK_CHANNELS = ("chrome", "msedge")
_ARGS = ["--allow-file-access-from-files"]
_lock = threading.Lock()
_ready: dict[str, Any] | None = None


def install_hint() -> str:
    return f'"{sys.executable}" {" ".join(INSTALL_ARGS)}'


def _missing(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "executable doesn't exist" in msg or "playwright install" in msg


def _probe(kwargs: dict[str, Any]) -> None:
    """Launch and close once; raises when this browser can't start."""
    from playwright.sync_api import sync_playwright  # type: ignore

    def run() -> None:
        with sync_playwright() as p:
            p.chromium.launch(**kwargs).close()

    # Playwright's sync API refuses to run on a thread that has an asyncio loop (the MCP server's does)
    with ThreadPoolExecutor(max_workers=1) as ex:
        ex.submit(run).result()


def _install() -> str | None:
    """Download the matching headless shell. Returns an error text, or None on success."""
    try:
        # Output is captured: stdout belongs to the MCP protocol when running as claudio-mcp
        r = subprocess.run(
            [sys.executable, *INSTALL_ARGS], capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=600, creationflags=config.NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return None if r.returncode == 0 else (r.stderr or r.stdout or "falha no download").strip()[-400:]


def launch_options(*, auto_install: bool = True) -> dict[str, Any]:
    """Keyword arguments for `chromium.launch()` that are known to work on this machine."""
    global _ready
    with _lock:
        if _ready is not None:
            return dict(_ready)
        try:
            import playwright  # type: ignore  # noqa: F401
        except ImportError as exc:
            raise RuntimeError("Overlays precisam do extra 'motion': rode `uv sync --extra all` na pasta do Cláudio.") from exc

        base: dict[str, Any] = {"args": list(_ARGS)}
        try:
            _probe(base)
            _ready = base
            return dict(base)
        except Exception as exc:
            if not _missing(exc):
                raise
        error = "download automático desligado"
        if auto_install:
            error = _install() or ""
            if not error:
                _probe(base)
                _ready = base
                return dict(base)
        for channel in FALLBACK_CHANNELS:
            opts = {**base, "channel": channel}
            try:
                _probe(opts)
            except Exception:
                continue
            if auto_install:
                _ready = opts
            return dict(opts)
        raise RuntimeError(f"Navegador dos overlays não instalado ({error}). Com internet, rode: {install_hint()}")


def status() -> dict[str, Any]:
    """For `claudio doctor`: reports without downloading anything."""
    try:
        opts = launch_options(auto_install=False)
    except Exception as exc:
        return {"ready": False, "detail": str(exc)}
    if opts.get("channel"):
        return {"ready": True, "browser": opts["channel"], "detail": f"O navegador do Playwright será baixado no primeiro overlay, ou rode: {install_hint()}"}
    return {"ready": True, "browser": "playwright"}
