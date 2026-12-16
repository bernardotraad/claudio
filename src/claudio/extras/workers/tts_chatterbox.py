"""Chatterbox Multilingual voice-cloning worker — executed in its isolated clone venv, never imported by core Cláudio.

Usage:
  python tts_chatterbox.py <job.json>   # {"chunks": [...], "ref_audio": "...", "lang": "pt", "out_dir": "...", "seed": 1}
"""
import json
import os
import sys
import time

import perth

perth.PerthImplicitWatermarker = getattr(perth, "DummyWatermarker", None) or (
    lambda: type("NoMark", (), {"apply_watermark": lambda self, w, sample_rate=None: w})()
)

import torch  # noqa: E402
import torchaudio as ta  # noqa: E402
from chatterbox.mtl_tts import ChatterboxMultilingualTTS  # noqa: E402

with open(sys.argv[1], encoding="utf-8") as fh:
    job = json.load(fh)
t0 = time.time()
m = ChatterboxMultilingualTTS.from_pretrained(device="cuda" if torch.cuda.is_available() else "cpu")
os.makedirs(job["out_dir"], exist_ok=True)
wavs = []
for k, text in enumerate(job["chunks"]):
    torch.manual_seed(int(job.get("seed", 1)))
    w = m.generate(text, language_id=job.get("lang", "pt"), audio_prompt_path=job["ref_audio"])
    p = os.path.join(job["out_dir"], f"c{k}.wav")
    ta.save(p, w, m.sr)
    wavs.append(p)
print(json.dumps({
    "wavs": wavs,
    "sr": m.sr,
    "seconds": round(time.time() - t0, 1),
    "vram_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2) if torch.cuda.is_available() else 0,
}))
