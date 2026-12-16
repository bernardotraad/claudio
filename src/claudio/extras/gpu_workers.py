"""claudio.extras.gpu_workers — Isolated optional GPU runner for RIFE slow-mo and Kokoro/Chatterbox TTS."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from claudio import config

GPU_VENV = Path(os.path.expanduser(str(config.env("GPU_VENV", "~/.local/opt/claudio-gpu"))))
CLONE_VENV = Path(os.path.expanduser(str(config.env("CLONE_VENV", "~/.local/opt/claudio-clone"))))
RIFE_DIR = Path(os.path.expanduser(str(config.env("RIFE_DIR", "~/.local/opt/Practical-RIFE"))))
WORKERS_DIR = Path(__file__).parent / "workers"


def venv_python(venv: Path) -> Path | None:
    for cand in (venv / "bin" / "python", venv / "Scripts" / "python.exe"):
        if cand.is_file():
            return cand
    return None


def worker_script(name: str) -> Path:
    p = WORKERS_DIR / name
    if not p.is_file():
        raise FileNotFoundError(f"Worker script não encontrado: {p}")
    return p


def rife_status() -> str | None:
    """Return None if RIFE is ready to run, else a clear human-readable reason."""
    if not venv_python(GPU_VENV):
        return f"Venv GPU ausente em {GPU_VENV} (RIFE é opcional e requer PyTorch/CUDA)."
    if not (RIFE_DIR / "train_log").is_dir():
        return f"Practical-RIFE ausente em {RIFE_DIR} (defina CLAUDIO_RIFE_DIR)."
    return None


def status() -> dict[str, Any]:
    return {
        "gpu_venv": str(GPU_VENV),
        "gpu_ready": venv_python(GPU_VENV) is not None,
        "clone_venv": str(CLONE_VENV),
        "clone_ready": venv_python(CLONE_VENV) is not None,
        "rife_dir": str(RIFE_DIR),
        "rife_ready": rife_status() is None,
        "workers": sorted(p.name for p in WORKERS_DIR.glob("*.py")),
        "remote_ssh": config.env("SHARE_FROM"),
    }


def run_local_tts(
    chunks: list[str] | str,
    out_dir: str | Path,
    *,
    engine: str = "kokoro",
    voice: str = "pm_alex",
    ref_audio: str | None = None,
    lang: str | None = None,
    speed: float = 1.0,
    seed: int = 1,
) -> dict[str, Any]:
    """Invoke local Kokoro or Chatterbox in its isolated torch venv (keeps core Cláudio torch-free)."""
    venv = CLONE_VENV if engine == "chatterbox" else GPU_VENV
    py = venv_python(venv)
    if not py:
        return {"ok": False, "error": f"Venv opcional ausente em {venv} (use ElevenLabs ou configure o venv GPU)."}
    script = worker_script(f"tts_{engine}.py")
    out_p = Path(config.local_path(str(out_dir)))
    out_p.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "chunks": [chunks] if isinstance(chunks, str) else list(chunks),
        "out_dir": str(out_p),
        "speed": speed,
        "seed": seed,
    }
    if engine == "chatterbox":
        if not ref_audio:
            raise ValueError("Chatterbox exige ref_audio para clonagem de voz")
        payload["ref_audio"] = config.local_path(ref_audio)
        payload["lang"] = lang or "pt"
    else:
        payload["voice"] = voice
        payload["lang"] = lang or "p"

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(payload, tf, ensure_ascii=False)
        job_file = tf.name
    try:
        r = subprocess.run([str(py), str(script), job_file], capture_output=True, text=True, timeout=600)
        if r.returncode:
            return {"ok": False, "error": r.stderr[-500:]}
        return {"ok": True, **json.loads(r.stdout.strip().splitlines()[-1])}
    finally:
        if os.path.exists(job_file):
            os.unlink(job_file)
