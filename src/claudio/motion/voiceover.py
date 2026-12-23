"""claudio.motion.voiceover — ElevenLabs /with-timestamps narration, single-line splice fix, click cleanup, and retime_plan."""
from __future__ import annotations

import base64
import difflib
import json
import os
import re
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

from claudio import config
from claudio.media.store import normalize_pt
from claudio.media.stt import elevenlabs_key

API = "https://api.elevenlabs.io/v1"
MODEL = "eleven_multilingual_v2"
SETTINGS = {"stability": 0.45, "similarity_boost": 0.8, "style": 0.3, "use_speaker_boost": True}
BREAK_S = 0.55
SR = 48000


def add_breaks(text: str, brk: float = BREAK_S) -> str:
    text = re.sub(r"\s+", " ", text.strip())
    if not brk:
        return text
    return re.sub(r'([.!?…]["”»)]?) (?=\S)', lambda m: f'{m.group(1)} <break time="{float(brk):g}s" /> ', text)


def apply_pronunciation(text: str, pronuncia: dict[str, str] | None) -> str:
    if not pronuncia:
        return text
    out = text
    for written, spoken in sorted(pronuncia.items(), key=lambda kv: -len(kv[0])):
        out = re.sub(rf"(?<!\w){re.escape(written)}(?!\w)", lambda _, s=spoken: s, out)
    return out


def words_from_alignment(al: dict[str, Any]) -> list[dict[str, Any]]:
    words: list[dict[str, Any]] = []
    cur, s, e, tag = "", None, None, False

    def flush() -> None:
        nonlocal cur, s
        if cur and s is not None and e is not None:
            words.append({"w": cur, "s": round(float(s), 3), "e": round(float(e), 3)})
        cur, s = "", None

    for ch, a, b in zip(
        al.get("characters", []),
        al.get("character_start_times_seconds", []),
        al.get("character_end_times_seconds", []),
    ):
        if tag:
            tag = ch != ">"
            continue
        if ch == "<":
            flush()
            tag = True
        elif ch.isspace():
            flush()
        else:
            if s is None:
                s = a
            cur += ch
            e = b
    flush()
    return words


def respell_words(words: list[dict[str, Any]], script: str) -> list[dict[str, Any]]:
    """Keep spoken timings while restoring written brand spelling (e.g., 'Ink' -> 'INC')."""
    toks = script.split()
    if len(words) == len(toks):
        return [{**w, "w": t} for w, t in zip(words, toks)]
    return words


def generate_elevenlabs_take(
    text: str,
    out_folder: str | Path,
    *,
    voice: str,
    name: str = "narracao",
    speed: float = 1.0,
    sentence_break: float = BREAK_S,
    pronuncia: dict[str, str] | None = None,
) -> dict[str, Any]:
    import httpx

    key = elevenlabs_key()
    if not key:
        raise RuntimeError("Chave ElevenLabs ausente (~/.config/elevenlabs/api_key)")
    out_d = Path(config.local_path(str(out_folder)))
    out_d.mkdir(parents=True, exist_ok=True)
    spoken = add_breaks(apply_pronunciation(text, pronuncia), sentence_break)
    body = {
        "text": spoken,
        "model_id": MODEL,
        "voice_settings": {**SETTINGS, "speed": float(speed)},
    }
    r = httpx.post(
        f"{API}/text-to-speech/{voice}/with-timestamps",
        headers={"xi-api-key": key, "Content-Type": "application/json"},
        json=body,
        timeout=180.0,
    )
    r.raise_for_status()
    data = r.json()
    stem, k = name, 1
    while (out_d / f"{stem}.mp3").exists() or (out_d / f"{stem}_words.json").exists():
        k += 1  # never over a take that was already paid for and may be on the timeline
        stem = f"{name}_{k}"
    mp3 = out_d / f"{stem}.mp3"
    mp3.write_bytes(base64.b64decode(data["audio_base64"]))
    words = respell_words(words_from_alignment(data.get("alignment") or {}), text)
    wp = out_d / f"{stem}_words.json"
    meta = {"words": words, "text": text, "voice": voice, "speed": float(speed), "sentence_break": sentence_break}
    wp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return {
        "audio": config.nle_path(mp3),
        "words_json": config.nle_path(wp),
        "words": len(words),
        "chars_billed": len(spoken),
    }


def split_sentences(text: str) -> list[str]:
    return [s for s in re.split(r'(?<=[.!?…])["”»)]?\s+', re.sub(r"\s+", " ", text.strip())) if s]


def sentence_of_words(words: list[dict[str, Any]], text: str) -> list[int]:
    toks, sid = [], []
    for k, s in enumerate(split_sentences(text)):
        for t in s.split():
            toks.append(normalize_pt(t))
            sid.append(k)
    out: list[int | None] = [None] * len(words)
    sm = difflib.SequenceMatcher(None, [normalize_pt(w["w"]) for w in words], toks, autojunk=False)
    for i, j, n in sm.get_matching_blocks():
        for d in range(n):
            out[i + d] = sid[j + d]
    last = 0
    resolved: list[int] = []
    for v in out:
        last = v if v is not None else last
        resolved.append(last)
    return resolved


def _read_stereo_f32(path: str | Path) -> np.ndarray:
    raw = config.run_cmd(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "2", "-ar", str(SR), "-f", "f32le", "-"]).stdout
    return np.frombuffer(raw, np.float32).reshape(-1, 2).copy()


def _write_stereo_wav24(x: np.ndarray, path: str | Path) -> None:
    config.run_cmd(
        ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-", "-c:a", "pcm_s24le", str(path)],
        input=np.ascontiguousarray(x, np.float32).tobytes(),
    )


def _rms_db(x: np.ndarray) -> float:
    return float(20.0 * np.log10(np.sqrt(np.mean(np.square(x))) + 1e-9)) if len(x) else -120.0


def _load_words_and_meta(audio_path: Path, words_path: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any], Path]:
    wp = words_path or audio_path.with_name(audio_path.stem + "_words.json")
    raw = json.loads(wp.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        ws = [{"w": w["w"], "s": float(w["s"]), "e": float(w["e"])} for w in raw["words"]]
        return ws, raw, wp
    ws = [{"w": w["w"], "s": float(w["s"]), "e": float(w["e"])} for w in raw]
    return ws, {}, wp


def _elevenlabs_tts_raw(
    text: str,
    voice: str,
    speed: float = 1.0,
    previous_text: str | None = None,
    next_text: str | None = None,
) -> tuple[bytes, list[dict[str, Any]]]:
    import httpx

    key = elevenlabs_key()
    if not key:
        raise RuntimeError("Chave ElevenLabs ausente (~/.config/elevenlabs/api_key)")
    body: dict[str, Any] = {"text": text, "model_id": MODEL, "voice_settings": {**SETTINGS, "speed": float(speed)}}
    if previous_text:
        body["previous_text"] = previous_text
    if next_text:
        body["next_text"] = next_text
    r = httpx.post(
        f"{API}/text-to-speech/{voice}/with-timestamps",
        params={"output_format": "mp3_44100_128"},
        headers={"xi-api-key": key, "Content-Type": "application/json"},
        json=body,
        timeout=180.0,
    )
    r.raise_for_status()
    d = r.json()
    return base64.b64decode(d["audio_base64"]), words_from_alignment(d.get("alignment") or d.get("normalized_alignment") or {})


def fix_line(
    take_audio: str | Path,
    line: int,
    new_text: str | None = None,
    *,
    voice: str | None = None,
    speed: float | None = None,
    pronuncia: dict[str, str] | None = None,
    words_path: str | Path | None = None,
    generate: Any | None = None,
) -> dict[str, Any]:
    """Re-generate 1 sentence (1-based) with prev/next context, splice cleanly in pauses, shift downstream words by delta_s."""
    import tempfile

    src = Path(config.local_path(str(take_audio)))
    ws, meta, wp = _load_words_and_meta(src, Path(config.local_path(str(words_path))) if words_path else None)
    text = str(meta.get("text") or " ".join(w["w"] for w in ws))
    sents = split_sentences(text)
    k = int(line) - 1
    if not 0 <= k < len(sents):
        raise ValueError(f"line deve ser 1..{len(sents)} (o take tem {len(sents)} frases)")
    sid = sentence_of_words(ws, text)
    idx = [i for i, v in enumerate(sid) if v == k]
    if not idx:
        raise ValueError(f"nenhuma palavra da frase {line} encontrada nos tempos do take")
    i0, i1 = idx[0], idx[-1]
    use_voice = voice or meta.get("voice")
    speed = float(speed if speed is not None else meta.get("speed") or 1.0)
    if not use_voice and generate is None:
        raise ValueError("voice obrigatório (não gravado nos metadados do take)")

    new_s = re.sub(r"\s+", " ", (new_text or sents[k]).strip())
    gen = generate or _elevenlabs_tts_raw
    raw_audio, nw = gen(
        add_breaks(apply_pronunciation(new_s, pronuncia), float(meta.get("sentence_break", BREAK_S))),
        use_voice or "fake",
        float(speed),
        " ".join(sents[:k]) or None,
        " ".join(sents[k + 1 :]) or None,
    )
    nw = respell_words(nw, new_s)
    if not nw:
        raise RuntimeError("a nova frase voltou sem tempos de palavra")

    with tempfile.NamedTemporaryFile(suffix=".wav" if raw_audio[:4] == b"RIFF" else ".mp3", delete=False) as tf:
        tf.write(raw_audio)
        tmp_name = tf.name
    try:
        y = _read_stereo_f32(tmp_name)
    finally:
        os.unlink(tmp_name)

    x = _read_stereo_f32(src)
    n = len(x)
    cut_a = (ws[i0 - 1]["e"] + ws[i0]["s"]) / 2.0 if i0 > 0 else 0.0
    cut_b = (ws[i1]["e"] + ws[i1 + 1]["s"]) / 2.0 if i1 + 1 < len(ws) else n / SR
    lead, tail = ws[i0]["s"] - cut_a, cut_b - ws[i1]["e"]

    p0 = int(round((nw[0]["s"] - lead) * SR))
    p1 = int(round((nw[-1]["e"] + tail) * SR))
    piece = np.zeros((max(1, p1 - p0), 2), np.float32)
    a, b = max(0, p0), min(len(y), p1)
    if b > a:
        piece[a - p0 : b - p0] = y[a:b]

    old_v = x[int(ws[i0]["s"] * SR) : int(ws[i1]["e"] * SR)]
    new_v = y[max(0, int(nw[0]["s"] * SR)) : int(nw[-1]["e"] * SR)]
    gain = float(np.clip(_rms_db(old_v) - _rms_db(new_v), -6.0, 6.0))
    piece *= 10.0 ** (gain / 20.0)
    fade = min(int(0.01 * SR), len(piece) // 2)
    if fade:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
        piece[:fade] *= ramp
        piece[-fade:] *= ramp[::-1]

    ia, ib = int(round(cut_a * SR)), int(round(cut_b * SR))
    out = np.concatenate([x[:ia], piece, x[ib:]])
    delta = (len(piece) - (ib - ia)) / SR
    shift = cut_a + lead - nw[0]["s"]
    words = (
        ws[:i0]
        + [{"w": w["w"], "s": round(w["s"] + shift, 3), "e": round(w["e"] + shift, 3)} for w in nw]
        + [{"w": w["w"], "s": round(w["s"] + delta, 3), "e": round(w["e"] + delta, 3)} for w in ws[i1 + 1 :]]
    )

    base_stem = re.sub(r"_(fix\d+|clean)$", "", src.stem)
    k_file = 1
    while (src.parent / f"{base_stem}_fix{k_file}.wav").exists():
        k_file += 1
    dst = src.parent / f"{base_stem}_fix{k_file}.wav"
    _write_stereo_wav24(out, dst)
    sents[k] = new_s
    out_meta = {
        **meta,
        "words": words,
        "text": " ".join(sents),
        "voice": use_voice,
        "speed": speed,
        "dur": round(len(out) / SR, 3),
        "fixed": list(meta.get("fixed") or [])
        + [{"line": k + 1, "old": " ".join(w["w"] for w in ws[i0 : i1 + 1]), "new": new_s, "delta_s": round(delta, 3)}],
    }
    dw = dst.with_name(dst.stem + "_words.json")
    dw.write_text(json.dumps(out_meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return {
        "audio": config.nle_path(dst),
        "words_json": config.nle_path(dw),
        "line": k + 1,
        "old_text": " ".join(w["w"] for w in ws[i0 : i1 + 1]),
        "new_text": new_s,
        "delta_s": round(delta, 3),
        "after_s": round(cut_b, 3),
        "gain_db": round(gain, 1),
        "duration_s": round(len(out) / SR, 2),
    }


def clean_narration_gaps(
    audio_path: str | Path,
    words_path: str | Path | None = None,
    *,
    min_gap: float = 0.3,
    pad_s: float = 0.06,
) -> dict[str, Any]:
    """Silence mouth clicks ('tsc') and breaths in pauses between words without clipping soft consonants."""
    ap = Path(config.local_path(str(audio_path)))
    words, meta, wp = _load_words_and_meta(ap, Path(config.local_path(str(words_path))) if words_path else None)
    raw = config.run_cmd(["ffmpeg", "-v", "error", "-i", str(ap), "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0

    cleaned = 0
    fade_n = int(0.02 * SR)
    for w0, w1 in zip(words, words[1:]):
        gap = w1["s"] - w0["e"]
        if gap < min_gap:
            continue
        a = int((w0["e"] + pad_s) * SR)
        b = int((w1["s"] - pad_s) * SR)
        if b - a <= 2 * fade_n:
            continue
        x[a : a + fade_n] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)
        x[a + fade_n : b - fade_n] = 0.0
        x[b - fade_n : b] *= np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
        cleaned += 1

    out_wav = ap.with_name(ap.stem + "_clean.wav")
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((np.clip(x, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
    out_wp = out_wav.with_name(out_wav.stem + "_words.json")  # same timing, so fix_line works on the clean take too
    out_wp.write_text(json.dumps({**meta, "words": words}, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"audio": config.nle_path(out_wav), "words_json": config.nle_path(out_wp), "gaps_cleaned": cleaned}


def retime_plan(
    old_words: list[dict[str, Any]] | dict[str, Any],
    new_words: list[dict[str, Any]] | dict[str, Any],
    clips: list[dict[str, Any]],
    *,
    fps: str = "24000/1001",
    offset: float = 0.0,
) -> dict[str, Any]:
    """Map picture cuts from an old narration clock to a new narration clock by anchor word alignment."""
    F = float(Fraction(fps))
    snap = lambda s: round(round(s * F) / F, 4)

    old_words = old_words["words"] if isinstance(old_words, dict) else old_words
    new_words = new_words["words"] if isinstance(new_words, dict) else new_words
    old_norm = [normalize_pt(w["w"]) for w in old_words]
    new_norm = [normalize_pt(w["w"]) for w in new_words]
    sm = difflib.SequenceMatcher(None, old_norm, new_norm, autojunk=False)
    old_to_new: dict[int, int] = {}
    for i, j, n in sm.get_matching_blocks():
        for d in range(n):
            old_to_new[i + d] = j + d

    mapped = []
    for c in clips:
        st_old = float(c["start"]) + offset
        en_old = float(c["end"]) + offset
        # Find nearest word in old_words at or after st_old
        anchor_idx = next((i for i, w in enumerate(old_words) if w["e"] >= st_old and i in old_to_new), None)
        if anchor_idx is not None:
            lead = st_old - old_words[anchor_idx]["s"]
            new_s = max(0.0, new_words[old_to_new[anchor_idx]]["s"] + lead - offset)
            anchor_w = old_words[anchor_idx]["w"]
        elif old_to_new:
            # Past the last word (end card, music tail): keep the same distance from it
            last = max(old_to_new)
            new_s = max(0.0, new_words[old_to_new[last]]["e"] + st_old - old_words[last]["e"] - offset)
            anchor_w = old_words[last]["w"]
        else:
            new_s = float(c["start"])
            anchor_w = None
        if mapped:
            new_s = max(new_s, mapped[-1]["new_start"])
        mapped.append({
            **c,
            "anchor_word": anchor_w,
            "new_start": snap(new_s),
            "old_duration": round(en_old - st_old, 4),
        })

    # Compute contiguous end times (each clip extends to next clip's new_start)
    for k, m in enumerate(mapped):
        if k + 1 < len(mapped):
            m["new_end"] = mapped[k + 1]["new_start"]
        else:
            m["new_end"] = snap(m["new_start"] + m["old_duration"])
        m["new_duration"] = round(m["new_end"] - m["new_start"], 4)

    return {"fps": fps, "clips": mapped}
