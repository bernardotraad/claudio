"""Kokoro-82M Brazilian Portuguese TTS worker — executed in the isolated GPU venv, never imported by core Cláudio.

Usage:
  python tts_kokoro.py <job.json>   # {"chunks": [...], "voice": "pm_alex", "lang": "p", "speed": 1.0, "out_dir": "..."}
"""
import json
import os
import sys
import time

import numpy as np
import soundfile as sf
from kokoro import KPipeline

with open(sys.argv[1], encoding="utf-8") as fh:
    job = json.load(fh)
t0 = time.time()
pipe = KPipeline(lang_code=job.get("lang", "p"), repo_id="hexgrad/Kokoro-82M")
os.makedirs(job["out_dir"], exist_ok=True)
wavs = []
for k, text in enumerate(job["chunks"]):
    a = np.concatenate([
        np.asarray(r.audio)
        for r in pipe(text, voice=job.get("voice", "pm_alex"), speed=float(job.get("speed", 1.0)))
    ])
    p = os.path.join(job["out_dir"], f"c{k}.wav")
    sf.write(p, a, 24000)
    wavs.append(p)
print(json.dumps({"wavs": wavs, "sr": 24000, "seconds": round(time.time() - t0, 1)}))
