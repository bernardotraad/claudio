"""claudio.dsp.music — beat tracking, bar downbeats, energy sections, music windows, dual-system audio sync, and ducking.

Fixes v1's recital bug: sync_audio now searches the FULL recorder duration via coarse 100 Hz
onset-envelope cross-correlation before refining at 8 kHz (instead of a hardcoded ±120 s cap).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from claudio import config
from claudio.media.fingerprint import content_id
from claudio.timeline.ir import AudioKeyframe, AudioSettings, TimelineClip, TimelineIR

MSR = 22050
MHOP = 512
ONSET_LAG = 0.0185
ENV_SR = 100


def decode_mono(path: str | Path, sr: int, start: float = 0.0, dur: float | None = None) -> np.ndarray:
    lp = config.local_path(str(path))
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(start, 0.0):.3f}", "-i", lp]
    if dur is not None:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]
    raw = config.run_cmd(cmd).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def _beat_track(onset: np.ndarray, fps_o: float, bpm_hint: float | None = None) -> tuple[float, np.ndarray]:
    o = onset - onset.mean()
    n = len(o)
    if n < 8:
        return 120.0, np.zeros(0, int)
    ac = np.fft.irfft(np.abs(np.fft.rfft(o, 2 * n)) ** 2)[:n]
    lags = np.arange(n)
    with np.errstate(divide="ignore"):
        bpm = 60.0 * fps_o / np.maximum(lags, 1e-9)
    center = bpm_hint or 120.0
    prior = np.exp(-0.5 * (np.log2(np.maximum(bpm, 1e-9) / center) / 0.9) ** 2)
    valid = (bpm >= 60.0) & (bpm <= 190.0)
    score = np.where(valid, ac * prior, -np.inf)
    L = float(int(np.argmax(score)))
    Li = int(L)
    if 1 <= Li < n - 1:
        a, b, c = ac[Li - 1], ac[Li], ac[Li + 1]
        L = Li + 0.5 * (a - c) / (a - 2 * b + c + 1e-12)
    period = max(L, 2.0)

    loc = onset / (onset.std() + 1e-9)
    cum = loc.copy()
    back = -np.ones(n, int)
    lo, hi = max(1, int(round(period / 2))), max(2, int(round(2 * period)))
    alpha = 100.0
    for t in range(hi, n):
        prev = np.arange(t - hi, t - lo + 1)
        pen = -alpha * np.log((t - prev) / period) ** 2
        k = int(np.argmax(cum[prev] + pen))
        cum[t] = loc[t] + cum[prev[k]] + pen[k]
        back[t] = prev[k]
    tail = np.arange(max(0, n - int(period)), n)
    t = int(tail[np.argmax(cum[tail])])
    beats = []
    while t >= 0:
        beats.append(t)
        t = int(back[t])
    beats_arr = np.array(beats[::-1], int)
    while len(beats_arr) and beats_arr[0] - period > 0:
        beats_arr = np.r_[int(round(beats_arr[0] - period)), beats_arr]
    return 60.0 * fps_o / period, beats_arr


def _refine_beats(onset: np.ndarray, bf: np.ndarray, reach: int = 2) -> np.ndarray:
    if not len(bf):
        return np.asarray(bf, float)
    ref = float(np.median([onset[f] for f in bf])) or 0.0
    out = []
    for f in bf:
        lo, hi = max(1, int(f) - reach), min(len(onset) - 2, int(f) + reach)
        if hi < lo:
            out.append(float(f))
            continue
        k = lo + int(np.argmax(onset[lo : hi + 1]))
        if onset[k] < 0.3 * ref:
            out.append(float(f))
            continue
        a, b, c = onset[k - 1], onset[k], onset[k + 1]
        den = a - 2 * b + c
        d = 0.5 * (a - c) / den if den else 0.0
        out.append(k + max(-0.5, min(0.5, d)))
    return np.array(out, float)


def music_map(path: str | Path, start: float = 0.0, end: float | None = None) -> dict[str, Any]:
    lp = config.local_path(str(path))
    cid = content_id(lp)
    cache_d = config.cache_root() / "music"
    cache_d.mkdir(parents=True, exist_ok=True)
    mp = cache_d / f"{cid}_{start:.2f}_{end or 0:.2f}.json"
    if mp.is_file():
        return json.loads(mp.read_text(encoding="utf-8"))

    x = decode_mono(lp, MSR, start, (end - start) if end else None)
    n_fft = 2048
    frames = 1 + max(0, (len(x) - n_fft) // MHOP)
    win = np.hanning(n_fft).astype(np.float32)
    S = np.empty((frames, n_fft // 2 + 1), np.float32)
    for i in range(0, frames, 2048):
        idx = np.arange(i, min(frames, i + 2048))[:, None] * MHOP + np.arange(n_fft)[None]
        S[i : i + len(idx)] = np.abs(np.fft.rfft(x[idx] * win, axis=1))
    freqs = np.fft.rfftfreq(n_fft, 1 / MSR)
    logS = np.log1p(10.0 * S)
    flux = np.maximum(np.diff(logS, axis=0), 0.0)
    onset = np.r_[0.0, flux.sum(1)]
    low = np.r_[0.0, flux[:, freqs < 180].sum(1)]
    k = max(1, int(0.4 * MSR / MHOP))
    onset = np.maximum(onset - np.convolve(onset, np.ones(k) / k, "same"), 0.0)
    fps_o = MSR / MHOP
    bpm, bf = _beat_track(onset, fps_o)
    bff = _refine_beats(onset, bf)
    beats = (bff * MHOP + n_fft / 2) / MSR + ONSET_LAG
    if len(beats) >= 8:
        bpm = 60.0 / float(np.median(np.diff(beats)))
    rms = np.sqrt((S ** 2).mean(1)) + 1e-9
    db = 20.0 * np.log10(rms)
    lowb = np.array([low[max(0, int(f) - 2) : int(f) + 3].max() for f in bf]) if len(bf) else np.zeros(0)
    phase = int(np.argmax([lowb[p::4].mean() if len(lowb[p::4]) else 0 for p in range(4)])) if len(bf) >= 8 else 0
    downbeats = beats[phase::4]

    bars = []
    for a_, b_ in zip(downbeats, list(downbeats[1:]) + [len(x) / MSR]):
        fa, fb = int(a_ * fps_o), max(int(a_ * fps_o) + 1, int(b_ * fps_o))
        bars.append([float(a_), float(b_), float(np.mean(db[fa:fb])) if fa < len(db) else -60.0])
    e = np.array([b_[2] for b_ in bars]) if bars else np.zeros(0)
    if len(e) >= 3:
        es = np.array([np.median(e[max(0, i - 1) : i + 2]) for i in range(len(e))])
        q1, q2 = np.percentile(es, [33, 66])
        lev = ["low" if v < q1 else "high" if v >= q2 else "mid" for v in es]
        for i in range(1, len(lev) - 1):
            if lev[i - 1] == lev[i + 1] != lev[i]:
                lev[i] = lev[i - 1]
    else:
        es, lev = e, ["mid"] * len(e)

    sections = []
    for (a_, b_, _), l_ in zip(bars, lev):
        if sections and sections[-1]["level"] == l_:
            sections[-1]["end"] = round(b_ + start, 3)
            sections[-1]["bars"] += 1
        else:
            sections.append({"start": round(a_ + start, 3), "end": round(b_ + start, 3), "level": l_, "bars": 1})

    drop = None
    if len(es) >= 8:
        first = next((i for i, v in enumerate(es) if v > np.median(es) - 6), 0) + 4
        rise = [(es[i : i + 2].mean() - es[i - 2 : i].mean(), i) for i in range(max(first, 2), len(es) - 1)]
        if rise:
            r, i = max(rise)
            if r > 2.5:
                drop = round(bars[i][0] + start, 3)

    med = float(np.median(e)) if len(e) else 0.0
    quiet = [[round(a_ + start, 3), round(b_ + start, 3)] for a_, b_, v in bars if v < med - 10]
    out = {
        "path": lp,
        "nle_path": config.nle_path(lp),
        "start": start,
        "duration": round(len(x) / MSR, 3),
        "bpm": round(float(bpm), 1),
        "beat_sec": round(60.0 / bpm, 4),
        "meter": "4/4 (assumed)",
        "beats": [round(float(b_) + start, 4) for b_ in beats],
        "downbeats": [round(float(b_) + start, 4) for b_ in downbeats],
        "sections": sections,
        "drop": drop,
        "quiet_bars": quiet,
    }
    mp.write_text(json.dumps(out), encoding="utf-8")
    return out


def music_windows(m: dict[str, Any], duration: float, n: int = 3) -> list[dict[str, Any]]:
    db = m["downbeats"]
    bounds = {round(s["end"], 2) for s in m["sections"]} | {round(s["start"], 2) for s in m["sections"]}
    lev = {"low": 0, "mid": 1, "high": 2}
    cands = []
    for i, a in enumerate(db):
        ends = [b for b in db[i + 1 :] if abs(b - a - duration) <= max(2 * m["beat_sec"] * 4, 0.12 * duration)]
        for b in ends:
            score = -abs(b - a - duration) / max(duration, 1e-3)
            if any(abs(b - x) < m["beat_sec"] for x in bounds):
                score += 1.0
            if any(abs(a - x) < m["beat_sec"] for x in bounds):
                score += 0.5
            if m.get("drop") and a + 0.2 * (b - a) <= m["drop"] <= a + 0.6 * (b - a):
                score += 1.5
            secs = [s for s in m["sections"] if s["start"] < b and s["end"] > a]
            score += 0.3 * float(np.mean([lev[s["level"]] for s in secs])) if secs else 0.0
            if any(q[0] <= a < q[1] for q in m["quiet_bars"]):
                score -= 1.0
            cands.append({
                "start": round(a, 3), "end": round(b, 3), "len": round(b - a, 2),
                "score": round(float(score), 2),
                "contains_drop": bool(m.get("drop") and a <= m["drop"] < b),
                "sections": [f"{s['level']} {s['start']:.1f}-{s['end']:.1f}" for s in secs],
            })
    cands.sort(key=lambda c: -c["score"])
    out: list[dict[str, Any]] = []
    for c in cands:
        if all(c["end"] <= o["start"] or c["start"] >= o["end"] or abs(c["start"] - o["start"]) > 4 * m["beat_sec"] * 4 for o in out):
            out.append(c)
        if len(out) == n:
            break
    return out


# ───────────────────────────── dual-system audio sync (unlimited recorder length!) ─────────────────────────────

def _envelope(x: np.ndarray, sr: int) -> np.ndarray:
    hop = max(1, sr // ENV_SR)
    n = len(x) // hop
    if n < 2:
        return np.zeros(2, np.float32)
    e = np.log((x[: n * hop].reshape(n, hop) ** 2).mean(1) + 1e-8)
    d = np.maximum(np.diff(e, prepend=e[:1]), 0.0)
    return ((d - d.mean()) / (d.std() + 1e-9)).astype(np.float32)


def sync_audio(video: str | Path, audio: str | Path, max_offset: float | None = None) -> dict[str, Any]:
    """Find offset so audio_time = video_time + offset_sec.

    Works on 90-minute external recorders (coarse 100 Hz envelope search across the whole file,
    followed by 8 kHz waveform refinement within ±0.2 s).
    """
    sr = 8000
    x = decode_mono(video, sr)
    y = decode_mono(audio, sr)
    if len(x) < sr or len(y) < sr:
        return {"offset_sec": 0.0, "confidence": 0.0, "reliable": False, "error": "áudio curto demais"}

    # Coarse envelope search across entire recorder (or bounded by max_offset if explicitly passed)
    ex, ey = _envelope(x, sr), _envelope(y, sr)
    n_env = 1 << int(math.ceil(math.log2(len(ex) + len(ey))))
    cc_env = np.fft.irfft(np.fft.rfft(ey, n_env) * np.conj(np.fft.rfft(ex, n_env)), n_env)
    pos_max = len(ey)
    neg_max = len(ex) - 1
    if max_offset is not None:
        lim = min(int(max_offset * ENV_SR), n_env // 2)
        cand = np.r_[cc_env[:lim], cc_env[-lim:]]
        lags = np.r_[np.arange(lim), np.arange(-lim, 0)]
    else:
        cand = np.r_[cc_env[:pos_max], cc_env[n_env - neg_max :]]
        lags = np.r_[np.arange(pos_max), np.arange(-neg_max, 0)]
    i = int(np.argmax(cand))
    coarse_s = float(lags[i]) / ENV_SR
    mask = np.abs(lags - lags[i]) > int(0.5 * ENV_SR)
    env_conf = float(cand[i] / (abs(cand[mask].max()) + 1e-9)) if mask.any() else 1.0

    # Fine 8 kHz waveform refinement around coarse_s (±0.25 s, first 45 s of clip)
    hp = lambda s: s - np.convolve(s, np.ones(16) / 16, "same")
    probe_x = hp(x[: min(len(x), 45 * sr)])
    lo = int((coarse_s - 0.25) * sr)
    hi = int((coarse_s + 0.25) * sr) + len(probe_x)
    y_start = max(0, lo)
    seg_y = hp(y[y_start : min(len(y), max(hi, y_start + len(probe_x) + 1))])

    off = coarse_s
    conf = env_conf
    polarity = False
    if len(seg_y) > len(probe_x):
        nf = 1 << int(math.ceil(math.log2(len(probe_x) + len(seg_y))))
        ccf = np.fft.irfft(np.fft.rfft(seg_y, nf) * np.conj(np.fft.rfft(probe_x, nf)), nf)[: len(seg_y)]
        fi = int(np.argmax(np.abs(ccf)))
        fmask = np.abs(np.arange(len(ccf)) - fi) > int(0.04 * sr)
        fsec = float(np.abs(ccf[fmask]).max()) if fmask.any() else 1e-9
        fconf = float(abs(ccf[fi]) / (fsec + 1e-9))
        fine_s = (y_start + fi) / sr
        if abs(fine_s - coarse_s) < 0.3 and fconf > 1.3:
            off = fine_s
            conf = max(conf, fconf)
            polarity = bool(ccf[fi] < 0)

    return {
        "offset_sec": round(off, 4),
        "confidence": round(conf, 2),
        "meaning": "audio_time = video_time + offset_sec",
        "polarity_inverted": polarity,
        "reliable": bool(conf > 1.5),
    }


def plan_ducking_keyframes(
    speech_windows: list[tuple[float, float]],
    duration_s: float,
    *,
    under_db: float = -18.0,
    gaps_db: float = -6.0,
    ends_db: float = -2.0,
    min_gap_s: float = 2.5,
    ramp_s: float = 0.35,
    fade_in_s: float = 1.0,
    fade_out_s: float = 1.5,
) -> list[AudioKeyframe]:
    """Build smooth music ducking keyframes (fade-in from 0s, duck under speech, rise in gaps >= 2.5s, fade-out)."""
    if not speech_windows:
        return [
            AudioKeyframe(time_s=0.0, db=-40.0),
            AudioKeyframe(time_s=min(fade_in_s, duration_s * 0.2), db=ends_db),
            AudioKeyframe(time_s=max(0.0, duration_s - fade_out_s), db=ends_db),
            AudioKeyframe(time_s=round(duration_s, 3), db=-40.0),
        ]

    # Merge close speech windows (gaps < min_gap_s stay ducked)
    merged: list[list[float]] = []
    for a, b in sorted(speech_windows):
        if merged and a - merged[-1][1] < min_gap_s:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    kfs: list[AudioKeyframe] = [AudioKeyframe(time_s=0.0, db=-40.0)]
    first_s = merged[0][0]
    if first_s >= 3.0:
        kfs.append(AudioKeyframe(time_s=round(min(fade_in_s, first_s - ramp_s), 3), db=ends_db))
        kfs.append(AudioKeyframe(time_s=round(max(0.0, first_s - ramp_s), 3), db=ends_db))
        kfs.append(AudioKeyframe(time_s=round(first_s, 3), db=under_db))
    else:
        kfs.append(AudioKeyframe(time_s=round(min(fade_in_s, duration_s), 3), db=under_db))

    for i, (a, b) in enumerate(merged):
        if i > 0:
            kfs.append(AudioKeyframe(time_s=round(max(0.0, a - ramp_s), 3), db=gaps_db))
            kfs.append(AudioKeyframe(time_s=round(a, 3), db=under_db))
        nxt = merged[i + 1][0] if i + 1 < len(merged) else duration_s
        if nxt - b >= min_gap_s:
            target_hi = ends_db if (i == len(merged) - 1 and duration_s - b >= 3.0) else gaps_db
            kfs.append(AudioKeyframe(time_s=round(b, 3), db=under_db))
            kfs.append(AudioKeyframe(time_s=round(min(duration_s, b + ramp_s), 3), db=target_hi))

    if duration_s > fade_out_s:
        last_db = kfs[-1].db
        fo_start = round(max(kfs[-1].time_s, duration_s - fade_out_s), 3)
        if fo_start > kfs[-1].time_s:
            kfs.append(AudioKeyframe(time_s=fo_start, db=last_db))
        kfs.append(AudioKeyframe(time_s=round(duration_s, 3), db=-40.0))
    return kfs


def build_music_plan(
    music_path: str | Path,
    duration_s: float,
    *,
    speech_ranges: list[tuple[float, float]] | None = None,
    target_under_speech_lufs: float = -30.0,
    target_open_lufs: float = -14.0,
    fade_in_s: float = 1.0,
    fade_out_s: float = 1.5,
    min_open_gap_s: float = 2.5,
) -> dict[str, Any]:
    """Plan a beat-aligned music window, loudness-calibrated levels, and ready-to-apply ducking keyframes."""
    m = music_map(music_path)
    wins = music_windows(m, duration_s, n=3)
    chosen = wins[0] if wins else {"start": (m["downbeats"] or [0.0])[0], "end": min(m["duration"], duration_s)}
    src_in = float(chosen["start"])
    src_out = min(float(m["duration"]), src_in + float(duration_s))
    needs_loop = (m["duration"] - src_in) < duration_s - 0.25

    # Estimate integrated loudness of the selected music window (RMS dBFS proxy)
    x = decode_mono(music_path, 16000, src_in, max(1.0, src_out - src_in))
    rms = float(np.sqrt(np.mean(x ** 2) + 1e-12)) if len(x) else 0.1
    est_lufs = round(20.0 * math.log10(rms + 1e-12) - 0.7, 1)

    under_db = round(max(-36.0, min(6.0, target_under_speech_lufs - est_lufs)), 1)
    open_db = round(max(-24.0, min(6.0, target_open_lufs - est_lufs)), 1)
    gaps_db = round(max(under_db + 4.0, open_db - 4.0), 1)

    norm_speech = [(float(a), float(b)) for a, b in (speech_ranges or []) if float(b) > float(a)]
    kfs = plan_ducking_keyframes(
        norm_speech,
        duration_s,
        under_db=under_db,
        gaps_db=gaps_db,
        ends_db=open_db,
        min_gap_s=min_open_gap_s,
        fade_in_s=fade_in_s,
        fade_out_s=fade_out_s,
    )
    return {
        "path": m["path"],
        "nle_path": m["nle_path"],
        "bpm": m["bpm"],
        "beat_sec": m["beat_sec"],
        "duration_s": round(float(duration_s), 3),
        "src_in_s": round(src_in, 4),
        "src_out_s": round(src_out, 4),
        "needs_loop": needs_loop,
        "estimated_music_lufs": est_lufs,
        "under_speech_db": under_db,
        "gaps_db": gaps_db,
        "open_db": open_db,
        "alternatives": wins[1:],
        "keyframes": [{"time_s": kf.time_s, "db": kf.db} for kf in kfs],
    }
