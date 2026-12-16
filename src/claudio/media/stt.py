"""claudio.media.stt — Speech-to-Text (ElevenLabs Scribe v2 + mlx-whisper + faster-whisper) + voice-energy alignment."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import numpy as np

from claudio import config


def elevenlabs_key() -> str | None:
    k = os.environ.get("ELEVENLABS_API_KEY")
    if k:
        return k.strip()
    p = Path(os.path.expanduser("~/.config/elevenlabs/api_key"))
    if p.is_file():
        t = p.read_text(encoding="utf-8").strip()
        if t:
            return t
    return None


def stt_engine() -> str:
    want = str(config.env("STT", "elevenlabs")).strip().lower()
    if want == "elevenlabs" and elevenlabs_key():
        return "elevenlabs"
    return "whisper"


def align_words_to_voice(
    words: list[dict[str, Any]],
    rms_db: np.ndarray,
    hop: float = 0.02,
    silence_thr_db: float = -40.0,
) -> list[dict[str, Any]]:
    """Refine word starts/ends against measured RMS voice energy (v1 index v9 calibration).

    - After a pause, delays a premature word start until voice crosses silence_thr_db.
    - Extends a premature word end while strong voice (peak >= thr + 12 dB) continues,
      never past the next word's start.
    """
    if not words or not len(rms_db):
        return words
    out = [dict(w) for w in words]
    n_rms = len(rms_db)

    for i, w in enumerate(out):
        prev_e = out[i - 1]["e"] if i > 0 else -1.0
        next_s = out[i + 1]["s"] if i + 1 < len(out) else (n_rms * hop)
        # Delay start after pause if Whisper entered during silence
        if w["s"] - prev_e >= 0.25:
            a = max(0, int(w["s"] / hop))
            b = min(n_rms, int(min(w["e"], w["s"] + 0.4) / hop))
            while a < b and rms_db[a] < silence_thr_db:
                a += 1
            if a < b:
                w["s"] = round(max(w["s"], a * hop), 3)
        # Extend end if firm voice continues
        ia = max(0, int(w["s"] / hop))
        ib = min(n_rms, int(w["e"] / hop) + 1)
        if ib > ia and float(rms_db[ia:ib].max()) >= silence_thr_db + 12.0:
            lim = min(n_rms, int(min(next_s, w["e"] + 0.25) / hop))
            cur = ib
            while cur < lim and rms_db[cur] >= silence_thr_db + 3.0:
                cur += 1
            if cur > ib:
                w["e"] = round(min(next_s, cur * hop), 3)
    return out


def words_in_range(
    words: list[dict[str, Any]],
    start_s: float,
    end_s: float,
    rms_db: np.ndarray | None = None,
    hop: float = 0.02,
    silence_thr_db: float = -40.0,
) -> list[dict[str, Any]]:
    """Return words belonging to [start_s, end_s), checking boundary words for real voice inside the cut."""
    out = []
    for w in words:
        mid = (w["s"] + w["e"]) / 2.0
        if not (start_s <= mid <= end_s):
            continue
        if rms_db is not None and len(rms_db) and (w["s"] < start_s + 0.25 or w["e"] > end_s - 0.25):
            a = max(0, int(max(w["s"], start_s) / hop))
            b = min(len(rms_db), int(min(w["e"], end_s) / hop) + 1)
            if b > a and float(rms_db[a:b].max()) < silence_thr_db:
                continue
        out.append(w)
    return out


def transcribe_scribe(audio_path: str | Path, language: str = "pt") -> dict[str, Any]:
    """Transcribe via ElevenLabs Scribe v2 API with word timestamps."""
    import httpx

    key = elevenlabs_key()
    if not key:
        raise RuntimeError("Chave ElevenLabs ausente (~/.config/elevenlabs/api_key)")
    model_id = str(config.env("SCRIBE_MODEL", "scribe_v2"))
    lang_code = "por" if language.startswith("pt") else language
    with open(audio_path, "rb") as fh:
        r = httpx.post(
            "https://api.elevenlabs.io/v1/speech-to-text",
            headers={"xi-api-key": key},
            data={"model_id": model_id, "language_code": lang_code, "timestamps_granularity": "word"},
            files={"file": (Path(audio_path).name, fh, "audio/wav")},
            timeout=300.0,
        )
    r.raise_for_status()
    data = r.json()
    words = [
        {
            "w": item["text"].strip(),
            "s": round(float(item["start"]), 3),
            "e": round(float(item["end"]), 3),
            "p": round(float(item.get("logprob", 0.0)) + 1.0, 3) if "logprob" in item else 0.95,
            "speaker": item.get("speaker_id"),
        }
        for item in data.get("words", [])
        if item.get("type", "word") == "word" and item.get("text", "").strip()
    ]
    return {"engine": "elevenlabs", "language": language, "text": data.get("text", ""), "words": words}


def transcribe_whisper(audio_path: str | Path, language: str = "pt", vocabulary: str | None = None) -> dict[str, Any]:
    """Local transcription: mlx-whisper on Apple Silicon, faster-whisper (batched CUDA/CPU) elsewhere."""
    model_name = str(config.env("WHISPER", "large-v3-turbo"))
    prompt = f"Termos e nomes corretos: {vocabulary}." if vocabulary else None

    if config.IS_MAC:
        try:
            import mlx_whisper  # type: ignore

            repo = str(config.env("MLX_MODEL", f"mlx-community/whisper-{model_name}"))
            res = mlx_whisper.transcribe(
                str(audio_path),
                path_or_hf_repo=repo,
                language=language,
                word_timestamps=True,
                initial_prompt=prompt,
            )
            words = [
                {
                    "w": w["word"].strip(),
                    "s": round(float(w["start"]), 3),
                    "e": round(float(w["end"]), 3),
                    "p": round(float(w.get("probability", 0.9)), 3),
                }
                for seg in res.get("segments", [])
                for w in seg.get("words", [])
                if w.get("word", "").strip()
            ]
            return {"engine": "whisper-mlx", "language": res.get("language", language), "text": res.get("text", ""), "words": words}
        except ImportError:
            pass

    from faster_whisper import BatchedInferencePipeline, WhisperModel  # type: ignore

    device = "cuda" if str(config.env("GPU", "1")) != "0" and not config.IS_MAC else "cpu"
    compute = "float16" if device == "cuda" else "int8"
    try:
        model = WhisperModel(model_name, device=device, compute_type=compute)
    except Exception:
        model = WhisperModel(model_name, device="cpu", compute_type="int8")

    batch = int(config.env("WHISPER_BATCH", "8"))
    if batch > 1:
        pipe = BatchedInferencePipeline(model=model)
        segs, info = pipe.transcribe(str(audio_path), language=language, word_timestamps=True, batch_size=batch, initial_prompt=prompt)
    else:
        segs, info = model.transcribe(str(audio_path), language=language, word_timestamps=True, vad_filter=True, initial_prompt=prompt)

    words = []
    texts = []
    for seg in segs:
        texts.append(seg.text.strip())
        for w in seg.words or []:
            if w.word.strip():
                words.append({"w": w.word.strip(), "s": round(float(w.start), 3), "e": round(float(w.end), 3), "p": round(float(w.probability), 3)})
    return {"engine": "whisper", "language": getattr(info, "language", language), "text": " ".join(texts), "words": words}


def transcribe(
    audio_path: str | Path,
    *,
    language: str = "pt",
    vocabulary: str | None = None,
    engine: str | None = None,
) -> dict[str, Any]:
    """Run Scribe first (when enabled & key present) with automatic fallback to local Whisper."""
    chosen = engine or stt_engine()
    if chosen == "elevenlabs":
        try:
            return transcribe_scribe(audio_path, language=language)
        except Exception as e:
            fb = transcribe_whisper(audio_path, language=language, vocabulary=vocabulary)
            fb["stt_error"] = str(e)[:200]
            return fb
    return transcribe_whisper(audio_path, language=language, vocabulary=vocabulary)
