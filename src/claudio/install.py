"""claudio.install — UXP plugin .ccx packager and macOS LaunchAgent / Windows autostart installer."""
from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

from claudio import config

LAUNCHAGENT_LABEL = "com.bernardotraad.claudio.daemon"


def repo_uxp_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "uxp-premiere"


def package_uxp_ccx(out_ccx: str | Path | None = None, rebuild: bool = False) -> dict[str, Any]:
    """Build uxp-premiere/dist and package it into an Adobe UPIA-compatible .ccx archive (ZIP_STORED, <pluginId>/ root)."""
    uxp_dir = repo_uxp_dir()
    dist_dir = uxp_dir / "dist"
    built = dist_dir / "manifest.json"
    sources = [f for f in (*uxp_dir.glob("*.*"), *(uxp_dir / "src").rglob("*")) if f.is_file() and f.suffix != ".ccx"]
    # A dist older than the sources used to be packaged as if it were current
    stale = not built.is_file() or max(f.stat().st_mtime for f in sources) > built.stat().st_mtime
    if rebuild or stale:
        npm = shutil.which("npm")
        if not npm:
            raise RuntimeError("npm não encontrado para compilar uxp-premiere")
        config.run_cmd([npm, "--prefix", str(uxp_dir), "run", "build"])
    manifest = json.loads((dist_dir / "manifest.json").read_text(encoding="utf-8"))
    plugin_id = str(manifest["id"]).strip()
    out = Path(out_ccx) if out_ccx else (uxp_dir / "claudio-v2-premiere.ccx")
    out.parent.mkdir(parents=True, exist_ok=True)

    # Bake the machine's local shared daemon token into dist/token.json (gitignored, local-only)
    # so the Premiere UXP panel authenticates automatically against 127.0.0.1:7788 with zero copy-paste.
    token_path = dist_dir / "token.json"
    token_path.write_text(json.dumps({"token": config.ensure_daemon_token()}, indent=2) + "\n", encoding="utf-8")

    prefix = f"{plugin_id}/"
    files = sorted(f for f in dist_dir.rglob("*") if f.is_file() and not f.name.startswith("."))
    dirs = {prefix}
    for f in files:
        rel_parts = f.relative_to(dist_dir).as_posix().split("/")
        for k in range(1, len(rel_parts)):
            dirs.add(prefix + "/".join(rel_parts[:k]) + "/")

    entries: list[tuple[str, bytes | None]] = [(d, None) for d in dirs] + [
        (prefix + f.relative_to(dist_dir).as_posix(), f.read_bytes()) for f in files
    ]
    entries.sort(key=lambda item: item[0])

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for arcname, data in entries:
            zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            zi.create_system = 3  # Unix
            zi.compress_type = zipfile.ZIP_STORED
            if data is None:
                zi.external_attr = (0o040755 << 16) | 0x10
                zf.writestr(zi, b"")
            else:
                zi.external_attr = (0o100644 << 16) | 0x20
                zf.writestr(zi, data)

    return {
        "ccx": str(out),
        "plugin_id": plugin_id,
        "manifest": str(dist_dir / "manifest.json"),
        "how_to_install": (
            f"macOS / Windows: abra {out} (duplo clique) para instalar via Creative Cloud, "
            f"ou carregue {dist_dir / 'manifest.json'} no Adobe UXP Developer Tool."
        ),
    }


def install_autostart(enable: bool = True) -> dict[str, Any]:
    """Install/remove login autostart for `claudio daemon` (macOS LaunchAgent or Windows Scheduled Task)."""
    daemon_exe = shutil.which("claudio-daemon") or os.path.join(os.path.dirname(sys.executable), "claudio-daemon")
    if config.IS_MAC:
        plist_path = Path(os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCHAGENT_LABEL}.plist"))
        if not enable:
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
            plist_path.unlink(missing_ok=True)
            return {"ok": True, "enabled": False, "plist": str(plist_path)}
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        log_path = str(config.cache_root() / "daemon.log")
        plist = {
            "Label": LAUNCHAGENT_LABEL,
            "ProgramArguments": [daemon_exe],
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": log_path,
            "StandardErrorPath": log_path,
            "EnvironmentVariables": {"PATH": f"/opt/homebrew/bin:/usr/local/bin:{os.path.expanduser('~/.local/bin')}:/usr/bin:/bin"},
        }
        with open(plist_path, "wb") as fh:
            plistlib.dump(plist, fh)
        return {
            "ok": True,
            "enabled": True,
            "plist": str(plist_path),
            "activate_cmd": f"launchctl load -w {plist_path}",
        }
    if config.IS_WIN:
        task_name = "ClaudioV2Daemon"
        if not enable:
            subprocess.run(["schtasks", "/Delete", "/TN", task_name, "/F"], capture_output=True)
            return {"ok": True, "enabled": False, "task": task_name}
        # Prefer pythonw.exe so the daemon runs silently in the background with no console window on logon
        pyw = Path(sys.executable).with_name("pythonw.exe")
        if pyw.is_file():
            tr = f'"{pyw}" -m claudio.daemon.app'
        else:
            win_exe = shutil.which("claudio-daemon") or str(Path(sys.executable).with_name("claudio-daemon.exe"))
            tr = f'"{win_exe}"'
        cmd = ["schtasks", "/Create", "/SC", "ONLOGON", "/TN", task_name, "/TR", tr, "/F"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        return {"ok": r.returncode == 0, "enabled": True, "task": task_name, "command": tr, "output": r.stdout.strip() or r.stderr.strip()}
    return {"ok": False, "error": "Autostart suportado em macOS (LaunchAgent) e Windows (Task Scheduler)."}
