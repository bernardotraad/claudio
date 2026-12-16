"""claudio.install — UXP plugin .ccx packager and macOS LaunchAgent / Windows autostart installer."""
from __future__ import annotations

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


def package_uxp_ccx(out_ccx: str | Path | None = None) -> dict[str, Any]:
    """Build uxp-premiere/dist and package it into a standard .ccx archive for Premiere Pro 25.6+."""
    uxp_dir = repo_uxp_dir()
    dist_dir = uxp_dir / "dist"
    if not (dist_dir / "manifest.json").is_file():
        npm = shutil.which("npm")
        if not npm:
            raise RuntimeError("npm não encontrado para compilar uxp-premiere")
        config.run_cmd([npm, "--prefix", str(uxp_dir), "run", "build"])
    out = Path(out_ccx) if out_ccx else (uxp_dir / "claudio-v2-premiere.ccx")
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(dist_dir.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(dist_dir))
    return {
        "ccx": str(out),
        "manifest": str(dist_dir / "manifest.json"),
        "how_to_install": (
            f"macOS: abra {out} (duplo clique ou `open {out}`) para instalar via Creative Cloud, "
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
        cmd = ["schtasks", "/Create", "/SC", "ONLOGON", "/TN", task_name, "/TR", f'"{daemon_exe}"', "/F"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        return {"ok": r.returncode == 0, "enabled": True, "task": task_name, "output": r.stdout.strip() or r.stderr.strip()}
    return {"ok": False, "error": "Autostart suportado em macOS (LaunchAgent) e Windows (Task Scheduler)."}
