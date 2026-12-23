"""claudio.config — editor profile, settings, platform paths, and safe subprocess/HTTP helpers.

Reads ~/.config/claudio/perfil.json (workspace conventions: folder names, NLE, vault/clients)
and ~/.config/claudio/settings.json (runtime toggles), with CLAUDIO_* environment overrides.
Never hardcodes personal folder names in the engine.
"""
from __future__ import annotations

import json
import os
import platform
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
IS_WSL = sys.platform.startswith("linux") and "microsoft" in platform.uname().release.lower()
DISTRO = os.environ.get("WSL_DISTRO_NAME", "Ubuntu")

if IS_MAC:
    # Premiere / Claude Desktop launched from Dock receive a minimal PATH without Homebrew
    _parts = os.environ.get("PATH", "").split(os.pathsep)
    _extra = [d for d in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")) if d not in _parts]
    if _extra:
        os.environ["PATH"] = os.pathsep.join(_extra + _parts)

CONFIG_DIR = Path(os.path.expanduser("~/.config/claudio"))
SETTINGS_PATH = CONFIG_DIR / "settings.json"
PROFILE_PATH = CONFIG_DIR / "perfil.json"
DAEMON_TOKEN_PATH = CONFIG_DIR / "daemon.token"
CACHE_DIR = Path(os.path.expanduser(os.environ.get("CLAUDIO_CACHE", "~/.cache/claudio-v2")))


_EPHEMERAL_TOKEN: str | None = None


def ensure_daemon_token() -> str:
    """Return the shared local daemon token (env override or auto-generated 0600 file in ~/.config/claudio/)."""
    global _EPHEMERAL_TOKEN
    env_tok = os.environ.get("CLAUDIO_DAEMON_TOKEN", "").strip()
    if env_tok:
        return env_tok
    path = Path(os.environ.get("CLAUDIO_DAEMON_TOKEN_FILE", str(DAEMON_TOKEN_PATH)))
    try:
        if path.is_file():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
    except OSError:
        pass
    if _EPHEMERAL_TOKEN is None:
        _EPHEMERAL_TOKEN = secrets.token_urlsafe(24)
    token = _EPHEMERAL_TOKEN
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".token.tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
        os.replace(tmp, path)
    except OSError:
        pass
    return token

VIDEO_EXT = {
    ".mp4", ".mov", ".mxf", ".mkv", ".avi", ".m4v", ".mts", ".m2ts",
    ".webm", ".braw", ".crm", ".r3d", ".mpg",
}
AUDIO_EXT = {
    ".wav", ".mp3", ".m4a", ".aif", ".aiff", ".flac", ".bwf", ".ogg",
    ".aac", ".mpeg", ".mpga", ".opus", ".oga", ".wma", ".m4b", ".caf",
}
STILL_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".psd", ".bmp", ".gif", ".webp"}
MEDIA_EXT = VIDEO_EXT | AUDIO_EXT

PROXY_ONLY_DIRS = {"proxies", "proxy", "proxys"}
INTERNAL_DIRS = {
    "cache", "_claudio", "_decupa",
    "claudio_drift_corrected", "decupa_drift_corrected", "pluraleyes_drift_corrected",
}
PROXY_DIRS = PROXY_ONLY_DIRS | INTERNAL_DIRS
DEFAULT_RAW_NAMES = ("brutos", "BRUTOS", "VIDEOS", "VÍDEOS", "RAW", "FOOTAGE", "MATERIAL", "CARTOES", "CARTÕES")


class FolderLayout(BaseModel):
    brutos: str = "brutos"
    audio: str = "brutos/audio"
    fotos: str = "brutos/fotos"
    projeto: str = "projeto"
    trilhas: str = "trilhas"
    legendas: str = "legendas"
    overlays: str = "projeto/claudio_overlays"
    backups: str = "claudio_backups"


class EditorProfile(BaseModel):
    idioma: str = "pt"
    nle: str = "premiere"
    pastas: FolderLayout = Field(default_factory=FolderLayout)
    vault: str | None = None
    clientes: str | None = None
    regras: list[str] = Field(default_factory=lambda: [
        "nunca aninhar sequências",
        "mídia nova em trilha nova",
        "render só com autorização explícita",
    ])


# ───────────────────────────── settings & env ─────────────────────────────

def _read_json(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def env(name: str, default: Any = None) -> Any:
    """Resolve CLAUDIO_<NAME> env var, then ~/.config/claudio/settings.json[<name>], then default."""
    v = os.environ.get(f"CLAUDIO_{name.upper()}")
    if v is not None:
        return v
    settings = _read_json(Path(os.environ.get("CLAUDIO_SETTINGS", str(SETTINGS_PATH))))
    val = settings.get(name.lower())
    return default if val is None else val


def set_setting(name: str, value: Any) -> dict[str, Any]:
    path = Path(os.environ.get("CLAUDIO_SETTINGS", str(SETTINGS_PATH)))
    cur = _read_json(path)
    if value is None:
        cur.pop(name.lower(), None)
    else:
        cur[name.lower()] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cur, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return cur


def load_profile() -> EditorProfile:
    p = Path(os.path.expanduser(os.environ.get("CLAUDIO_PROFILE", str(PROFILE_PATH))))
    raw = _read_json(p)
    return EditorProfile.model_validate(raw)


def profile_folder(kind: str, job_root: str | Path) -> Path:
    prof = load_profile()
    rel = getattr(prof.pastas, kind, kind)
    return Path(local_path(str(job_root))).joinpath(*rel.split("/"))


def slug(name: str) -> str:
    """'Café do Zé' -> 'cafe-do-ze' (one key for the same name with or without accents, spaces or NFD)."""
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9_-]+", "-", s).strip("-")


def job_of(path: str | Path) -> Path:
    """Resolve the job root from a .prproj or subfolder inside the job."""
    p = Path(local_path(str(path)))
    # A folder called "Dr. Fulano" or "01. Casamento" has a "suffix" too: what is on disk wins
    d = p if p.is_dir() else p.parent if p.is_file() or p.suffix else p
    prof = load_profile()
    proj_leaf = prof.pastas.projeto.split("/")[-1].lower()
    if d.name.startswith("#") or d.name.lower() == proj_leaf:
        return d.parent
    return d


def raw_folder_of(job_root: str | Path) -> Path:
    root = Path(local_path(str(job_root)))
    prof = load_profile()
    pref = root.joinpath(*prof.pastas.brutos.split("/"))
    if pref.is_dir():
        return pref
    if root.is_dir():
        dirs = {e.name.lower(): e for e in root.iterdir() if e.is_dir()}
        for cand in (prof.pastas.brutos.split("/")[0], *DEFAULT_RAW_NAMES):
            if cand.lower() in dirs:
                return dirs[cand.lower()]
    return root


def skip_dir(name: str) -> bool:
    low = name.lower()
    if name.startswith((".", "#", "_")):
        return True
    if low in PROXY_DIRS:
        return True
    prof = load_profile()
    work_roots = {
        prof.pastas.projeto.split("/")[0].lower(),
        prof.pastas.trilhas.split("/")[0].lower(),
        prof.pastas.legendas.split("/")[0].lower(),
        prof.pastas.backups.split("/")[0].lower(),
    }
    return low in work_roots


def clients_dir() -> Path:
    override = env("CLIENTS")
    if override:
        return Path(local_path(os.path.expanduser(str(override))))
    prof = load_profile()
    if prof.clientes:
        return Path(local_path(os.path.expanduser(prof.clientes)))
    vault = env("VAULT") or prof.vault
    if vault:
        return Path(local_path(os.path.expanduser(str(vault)))) / "trabalho" / "clientes"
    return Path(os.path.expanduser("~/Documents/Claudio/clientes"))


def cache_root() -> Path:
    d = Path(os.path.expanduser(str(env("CACHE", str(CACHE_DIR)))))
    d.mkdir(parents=True, exist_ok=True)
    return d


cache_dir = cache_root


# ───────────────────────────── cross-platform paths ─────────────────────────────

def match_unicode(p: str) -> str:
    """Resolve NFC/NFD Unicode mismatches (files created on macOS accessed via normalized paths)."""
    if os.path.exists(p) or p.isascii():
        return p
    head, parts = p, []
    while not os.path.exists(head):
        head, tail = os.path.split(head)
        if not tail:
            return p
        parts.append(tail)
    for name in reversed(parts):
        want = unicodedata.normalize("NFC", name)
        try:
            hit = next((x for x in os.listdir(head) if unicodedata.normalize("NFC", x) == want), None)
        except OSError:
            return p
        if hit is None:
            return p
        head = os.path.join(head, hit)
    return head


def boot_volume_path(p: str) -> str:
    """Normalize macOS '/Volumes/Macintosh HD/Users/...' back to '/Users/...'."""
    m = re.match(r"^/Volumes/[^/]+(/.*)$", p)
    if m and IS_MAC and os.path.realpath(p[: len(p) - len(m.group(1))]) == "/":
        return m.group(1)
    return p


def local_path(p: str | Path) -> str:
    """Translate NLE/Windows/file:// paths into a local filesystem path."""
    s = str(p).strip().strip('"')
    if s.startswith("file:"):
        s = urllib.parse.unquote(re.sub(r"^file:(//localhost(?=/)|//(?=/)|//(?=[A-Za-z]:)|//(?=wsl))?", "", s))
        m = re.match(r"^/*wsl(?:\.localhost|\$)/[^/]+(/.*)$", s, re.I)
        if m:
            return m.group(1) if IS_WSL else "\\\\" + s.lstrip("/").replace("/", "\\")
        if re.match(r"^/?[A-Za-z]:[\\/]", s):
            return local_path(s.lstrip("/"))
        if IS_WIN and re.match(r"^/[A-Za-z]:", s):
            s = s[1:]
    if IS_WSL:
        m = re.match(r"^\\\\wsl(?:\.localhost|\$)\\[^\\]+(\\.*)$", s, re.I)
        if m:
            return match_unicode(m.group(1).replace("\\", "/"))
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", s)
        if m:
            return match_unicode(f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/"))
    s = boot_volume_path(os.path.abspath(os.path.expanduser(s)))
    return match_unicode(s)


def nle_path(p: str | Path) -> str:
    """Convert local path to the path format Premiere Pro expects on the host OS."""
    s = str(p)
    if not IS_WSL:
        return s
    m = re.match(r"^/mnt/([a-z])/(.*)$", s)
    if m:
        return f"{m.group(1).upper()}:\\" + m.group(2).replace("/", "\\")
    return f"\\\\wsl.localhost\\{DISTRO}" + s.replace("/", "\\")


def file_url(p: str | Path) -> str:
    """Build an FCP7 XML <pathurl> properly percent-encoded (handles #, spaces, accents)."""
    w = nle_path(p)
    if w.startswith("\\\\"):
        return "file:" + urllib.parse.quote(w.replace("\\", "/"))
    if re.match(r"^[A-Za-z]:\\", w):
        return "file://localhost/" + urllib.parse.quote(w.replace("\\", "/"), safe="/:")
    return "file://localhost" + urllib.parse.quote(w, safe="/")


def is_proxy(path: str | Path) -> bool:
    parts = [p.lower() for p in re.split(r"[\\/]", str(path))]
    return any(p in PROXY_DIRS for p in parts[:-1]) or re.search(r"_proxy\.[a-z0-9]+$", parts[-1]) is not None


# ───────────────────────────── subprocess & HTTPS ─────────────────────────────

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0


def run_cmd(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
    """Run an external binary (ffmpeg/ffprobe/etc.) raising with stderr tail on failure."""
    if NO_WINDOW:
        kw.setdefault("creationflags", NO_WINDOW)
    r = subprocess.run(cmd, capture_output=True, **kw)
    if r.returncode:
        err = (r.stderr.decode("utf-8", "replace") if isinstance(r.stderr, bytes) else str(r.stderr or ""))
        tail = " | ".join(err.strip().splitlines()[-3:])
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed ({r.returncode}): {tail}")
    return r


def urlopen(url: str | urllib.request.Request, timeout: int = 120):
    """urllib.request.urlopen using system certificates via truststore (fixes uv/python.org on macOS)."""
    ctx = None
    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        pass
    return urllib.request.urlopen(url, timeout=timeout, context=ctx)


def download_file(url: str, dest: str | Path, timeout: int = 180) -> Path:
    dest_p = Path(dest)
    dest_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_p.with_suffix(dest_p.suffix + ".part")
    try:
        with urlopen(url, timeout=timeout) as r, open(tmp, "wb") as fh:
            shutil.copyfileobj(r, fh)
        os.replace(tmp, dest_p)
        return dest_p
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise
