"""claudio.dsp.multicam — PluralEyes-style multicam sync emitting canonical TimelineIR.

Ported from v1's field-validated algorithm (AnR Live #3: 31/31 clips at ±4.4 ms):
  1. Sequence mode (when cameras carry clocks): lays out each camera in recording order,
     aligns whole cameras via 12-bin chroma cross-correlation, refines each clip ±3 s,
     places external recordings (board mixes/songs in any order), and jointly solves
     all overlapping pairs via 8-band onset weighted least squares (dropping >40 ms outliers).
  2. Clip-by-clip graph fallback when cameras lack clocks.
  3. Theil-Sen clock drift measurement + soxr resampling (*_drift_corrected±X.wav).
  4. Emits a canonical TimelineIR (per-camera tracks, Premiere label colors, stereo vs dual-mono).
"""
from __future__ import annotations

import datetime as dt
import math
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

import numpy as np

from claudio import config
from claudio.dsp.music import decode_mono
from claudio.dsp.stereo import analyze_channel_layout
from claudio.media.probe import MediaInfo, list_media_files, probe_media
from claudio.timeline.ir import AudioSettings, TimelineClip, TimelineIR

SR = 8000
ENV = 100
CFPS = 5
BF_RATE = 200

LABELS = ["Cerulean", "Mango", "Forest", "Magenta", "Yellow", "Violet", "Teal", "Rose", "Tan", "Lavender", "Brown", "Purple"]
AUDIO_LABEL = "Caribbean"
PREMIERE_LABELS = set(LABELS) | {AUDIO_LABEL, "Iris", "Blue", "Green"}


def camera_labels(cams: list[str], overrides: dict[str, str] | None = None) -> dict[str, str]:
    want = {k.upper(): v for k, v in (overrides or {}).items()}
    fix = {x.lower(): x for x in PREMIERE_LABELS}
    out: dict[str, str] = {}
    for c in cams:
        v = want.get(c.upper())
        if v and v.lower() in fix:
            out[c] = fix[v.lower()]
        elif c == "AUDIO":
            out[c] = AUDIO_LABEL
    pal = [c for c in LABELS if c not in out.values()]
    for c in cams:
        if c not in out:
            out[c] = pal.pop(0) if pal else "Iris"
    return out


def _audio8k(path: str, cache_dir: Path | None = None) -> np.ndarray:
    if cache_dir:
        c8 = cache_dir / "a8k.pcm"
        if c8.is_file() and c8.stat().st_size > 1600:
            return np.fromfile(c8, np.int16).astype(np.float32) / 32768.0
        x = decode_mono(path, SR)
        cache_dir.mkdir(parents=True, exist_ok=True)
        (np.clip(x, -1.0, 1.0) * 32767).astype(np.int16).tofile(c8)
        return x
    return decode_mono(path, SR)


def envelope(x: np.ndarray) -> np.ndarray:
    hop = SR // ENV
    n = len(x) // hop
    if n < 2:
        return np.zeros(2, np.float32)
    e = np.log((x[: n * hop].reshape(n, hop) ** 2).mean(1) + 1e-8)
    d = np.maximum(np.diff(e, prepend=e[:1]), 0.0)
    return ((d - d.mean()) / (d.std() + 1e-9)).astype(np.float32)


def _hp(v: np.ndarray) -> np.ndarray:
    return v - np.convolve(v, np.ones(8) / 8, "same")


def xcorr(a: np.ndarray, b: np.ndarray) -> tuple[int, float]:
    n = 1 << int(math.ceil(math.log2(len(a) + len(b))))
    cc = np.fft.irfft(np.fft.rfft(b, n) * np.conj(np.fft.rfft(a, n)), n)
    lags = np.r_[np.arange(0, len(b)), np.arange(-len(a) + 1, 0)]
    cc = np.r_[cc[: len(b)], cc[n - len(a) + 1 :]]
    i = int(np.argmax(cc))
    m = np.ones(len(cc), bool)
    m[max(0, i - 60) : i + 60] = False
    second = float(cc[m].max()) if m.any() else 1e-9
    return int(lags[i]), float(cc[i] / (abs(second) + 1e-9))


def chroma(x: np.ndarray) -> np.ndarray:
    hop, N = SR // CFPS, 4096
    m = 1 + max(0, (len(x) - N) // hop)
    if m < 2:
        return np.zeros((0, 12), np.float32)
    freqs = np.fft.rfftfreq(N, 1 / SR)
    valid = (freqs >= 65.0) & (freqs <= 2000.0)
    bins = np.round(12.0 * np.log2(np.maximum(freqs[valid], 1e-6) / 440.0)).astype(int) % 12
    mat = np.zeros((valid.sum(), 12), np.float32)
    mat[np.arange(valid.sum()), bins] = 1.0
    win = np.hanning(N).astype(np.float32)
    out = np.zeros((m, 12), np.float32)
    for i in range(0, m, 1024):
        idx = np.arange(i, min(m, i + 1024))[:, None] * hop + np.arange(N)[None]
        S = np.abs(np.fft.rfft(x[idx] * win, axis=1))[:, valid] ** 2
        out[i : i + len(idx)] = np.log1p(S @ mat)
    out -= out.mean(axis=1, keepdims=True)
    nrm = np.linalg.norm(out, axis=1, keepdims=True)
    return np.where(nrm > 1e-6, out / (nrm + 1e-9), 0.0).astype(np.float32)


def band_onsets(x: np.ndarray) -> np.ndarray:
    hop, N = SR // BF_RATE, 512
    m = 1 + (len(x) - N) // hop
    if m < 4:
        return np.zeros((0, 8), np.float32)
    edges = np.geomspace(100, 3600, 9)
    f = np.fft.rfftfreq(N, 1 / SR)
    sel = [(f >= edges[b]) & (f < edges[b + 1]) for b in range(8)]
    win = np.hanning(N).astype(np.float32)
    out = np.zeros((m, 8), np.float32)
    for i in range(0, m, 4096):
        idx = np.arange(i, min(m, i + 4096))[:, None] * hop + np.arange(N)[None]
        S = np.abs(np.fft.rfft(x[idx] * win, axis=1)) ** 2
        for b in range(8):
            out[i : i + len(idx), b] = np.log(S[:, sel[b]].sum(1) + 1e-9)
    d = np.maximum(np.diff(out, axis=0, prepend=out[:1]), 0.0)
    return ((d - d.mean(0)) / (d.std(0) + 1e-9)).astype(np.float32)


def _lane(items: list[tuple[float, np.ndarray]], length: int, cols: int) -> np.ndarray:
    arr = np.zeros((max(length, 1), cols), np.float32)
    for t0, feat in items:
        i0 = int(round(t0 * CFPS))
        if i0 < 0:
            feat = feat[-i0:]
            i0 = 0
        if i0 >= len(arr) or not len(feat):
            continue
        L = min(len(feat), len(arr) - i0)
        arr[i0 : i0 + L] = feat[:L]
    return arr


def _chroma_mix(lanes: list[np.ndarray]) -> np.ndarray:
    s = sum(lanes)
    nrm = np.linalg.norm(s, axis=1, keepdims=True)
    return np.where(nrm > 1e-6, s / (nrm + 1e-9), 0.0).astype(np.float32)


def _chroma_search(a: np.ndarray, b: np.ndarray, min_overlap: float, k: int = 2, sep_s: float = 4.0) -> list[tuple[float, float]]:
    if not len(a) or not len(b):
        return []
    n = 1 << int(math.ceil(math.log2(len(a) + len(b))))
    cc = sum(np.fft.irfft(np.fft.rfft(b[:, j], n) * np.conj(np.fft.rfft(a[:, j], n)), n) for j in range(12))
    ma = (np.abs(a).sum(1) > 0).astype(np.float64)
    mb = (np.abs(b).sum(1) > 0).astype(np.float64)
    ov = np.fft.irfft(np.fft.rfft(mb, n) * np.conj(np.fft.rfft(ma, n)), n)
    lags = np.r_[np.arange(0, len(b)), np.arange(-len(a) + 1, 0)]
    cc = np.r_[cc[: len(b)], cc[n - len(a) + 1 :]]
    ov = np.r_[ov[: len(b)], ov[n - len(a) + 1 :]]
    score = np.where(ov >= min_overlap, cc / np.maximum(ov, 1.0), -1.0)
    out: list[tuple[int, float]] = []
    sep = int(sep_s * CFPS)
    for i in np.argsort(-score)[:4000]:
        if score[i] <= 0:
            break
        if all(abs(int(lags[i]) - l) > sep for l, _ in out):
            out.append((int(lags[i]), float(score[i])))
        if len(out) == k:
            break
    return [(l / CFPS, s) for l, s in out]


def _chroma_near(a: np.ndarray, b: np.ndarray, lag_s: float, reach_s: float) -> tuple[float, float]:
    c, r = int(round(lag_s * CFPS)), int(round(reach_s * CFPS))
    best = (lag_s, -1.0)
    for lag in range(c - r, c + r + 1):
        x0, y0 = max(0, -lag), max(0, lag)
        L = min(len(a) - x0, len(b) - y0)
        if L < CFPS * 3:
            continue
        xa, yb = a[x0 : x0 + L], b[y0 : y0 + L]
        both = (np.abs(xa).sum(1) > 0) & (np.abs(yb).sum(1) > 0)
        if both.sum() < CFPS * 3:
            continue
        v = float((xa[both] * yb[both]).sum(1).mean())
        if v > best[1]:
            best = (lag / CFPS, v)
    return best


def _pair_offset(a: dict[str, Any], b: dict[str, Any], reach_s: float = 0.4, chunk_s: float = 30.0, chunks: int = 4) -> tuple[float, float] | None:
    t0 = max(a["t0"], b["t0"]) + reach_s + 0.5
    t1 = min(a["t0"] + a["duration"], b["t0"] + b["duration"]) - reach_s - 0.5
    if t1 - t0 < 8.0:
        return None
    fa, fb, R = a["_bf"], b["_bf"], int(reach_s * BF_RATE)
    W = min(chunk_s, t1 - t0)
    starts = np.linspace(t0, t1 - W, max(1, min(chunks, int((t1 - t0) // W))))
    L = int(W * BF_RATE)
    acc = np.zeros(2 * R + 1)
    for t in starts:
        ia, ib = int((t - a["t0"]) * BF_RATE), int((t - b["t0"]) * BF_RATE)
        sa = fa[ia : ia + L]
        if len(sa) < L or ib - R < 0:
            continue
        for k in range(2 * R + 1):
            sb = fb[ib - R + k : ib - R + k + L]
            if len(sb) == L:
                acc[k] += float((sa * sb).mean())
    i = int(np.argmax(acc))
    m = np.ones(len(acc), bool)
    m[max(0, i - 10) : i + 11] = False
    peak = acc[i] / len(starts)
    second = acc[m].max() / len(starts) if m.any() else 0.0
    if peak < 0.06 or peak < 2.5 * max(second, 1e-6) or i in (0, 2 * R):
        return None
    return (i - R) / BF_RATE, peak * min(t1 - t0, 120.0)


def _refine_jointly(nodes: list[dict[str, Any]], fixed: dict[str, Any]) -> int:
    placed = [n for n in nodes if n.get("t0") is not None and len(n.get("_bf", ())) and n.get("method") != "unplaced"]
    idx = {id(n): k for k, n in enumerate(placed)}
    eqs = []
    for i, a in enumerate(placed):
        for b in placed[i + 1 :]:
            if a["cam"] == b["cam"] or (a["kind"] == "audio" and b["kind"] == "audio"):
                continue
            r = _pair_offset(a, b)
            if r:
                eqs.append((idx[id(a)], idx[id(b)], -r[0], r[1]))
    if not eqs or id(fixed) not in idx:
        return 0
    c = np.zeros(len(placed))
    for _ in range(3):
        A = np.zeros((len(eqs) + 1, len(placed)))
        y = np.zeros(len(eqs) + 1)
        for k, (i, j, d, w) in enumerate(eqs):
            s = math.sqrt(w)
            A[k, j], A[k, i], y[k] = s, -s, d * s
        A[-1, idx[id(fixed)]] = 1e3
        c = np.linalg.lstsq(A, y, rcond=None)[0]
        keep = [(i, j, d, w) for i, j, d, w in eqs if abs(c[j] - c[i] - d) <= 0.04]
        if len(keep) == len(eqs):
            break
        eqs = keep
    linked = {idx[id(fixed)]}
    grew = True
    while grew:
        grew = False
        for i, j, _, _ in eqs:
            if (i in linked) != (j in linked):
                linked |= {i, j}
                grew = True
    moved = 0
    for k, n in enumerate(placed):
        if k in linked and abs(c[k]) <= 0.4:
            n["t0"] += float(c[k])
            n["fine"] = True
            moved += 1
    return moved


def _clock_ts(info: MediaInfo) -> float | None:
    if info.creation_time:
        try:
            return dt.datetime.fromisoformat(info.creation_time.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    try:
        return os.path.getmtime(info.path) - info.duration
    except OSError:
        return None


def _confident(peaks: list[tuple[float, float]], min_score: float = 0.3, ratio: float = 1.4) -> bool:
    if not peaks or peaks[0][1] < min_score:
        return False
    return len(peaks) < 2 or peaks[0][1] >= ratio * max(peaks[1][1], 1e-6)


def _place_clip_by_clip(nodes: list[dict[str, Any]], progress: Callable[[str, float], None]) -> None:
    for k, n in enumerate(nodes):
        x = _audio8k(n["analysis_path"])
        n["_x"] = x
        n["_env"] = envelope(x)
        progress(f"audio {n['name']}", (k + 1) / len(nodes))
    ext = [n for n in nodes if n["kind"] == "audio"]
    anchor = max(ext or nodes, key=lambda n: n["duration"])
    anchor.update(t0=0.0, conf=99.0, via=None, method="anchor")
    unplaced = [n for n in nodes if n is not anchor]

    while unplaced:
        placed = [n for n in nodes if n.get("t0") is not None]
        best = None
        for u in unplaced:
            for p in placed:
                lag, r = xcorr(u["_env"], p["_env"])
                if best is None or r > best[0]:
                    best = (r, u, p, lag / ENV)
        if not best or best[0] < 1.4:
            break
        r, u, p, coarse = best
        # Fine 8 kHz waveform refinement ±60 ms
        seg_u = _hp(u["_x"][: min(len(u["_x"]), 60 * SR)])
        lo = int((coarse - 0.06) * SR)
        y0 = max(0, lo)
        seg_p = _hp(p["_x"][y0 : min(len(p["_x"]), y0 + len(seg_u) + int(0.14 * SR))])
        off = coarse
        if len(seg_p) > len(seg_u):
            fl, fr = xcorr(seg_u, seg_p)
            fine = (y0 + fl) / SR
            if abs(fine - coarse) < 0.08 and fr > 1.3:
                off = fine
        u.update(t0=p["t0"] + off, conf=round(r, 2), via=p["name"], method="áudio")
        unplaced.remove(u)
        progress("align", (len(nodes) - len(unplaced)) / len(nodes))

    for u in unplaced:
        u.update(t0=None, conf=None, via=None, method="unplaced")
    for n in nodes:
        n.pop("_x", None)
        n.pop("_env", None)


def _place_sequence(nodes: list[dict[str, Any]], progress: Callable[[str, float], None]) -> bool:
    try:
        vids = [n for n in nodes if n["kind"] == "video"]
        with ThreadPoolExecutor(3) as ex:
            futs = {ex.submit(_audio8k, n["analysis_path"]): n for n in nodes}
            for k, f in enumerate(as_completed(futs)):
                futs[f]["_x"] = f.result()
                progress(f"audio {futs[f]['name']}", (k + 1) / len(nodes) * 0.5)
        for k, n in enumerate(nodes):
            x = n.pop("_x")
            n["_chr"], n["_bf"] = chroma(x), band_onsets(x)
            n["_clk"] = _clock_ts(n["info"]) if n["kind"] == "video" else None
            progress(f"audio {n['name']}", 0.5 + (k + 1) / len(nodes) * 0.5)

        cams: dict[str, list[dict[str, Any]]] = {}
        for n in vids:
            cams.setdefault(n["cam"], []).append(n)
        lanes: dict[str, np.ndarray] = {}
        rel: dict[str, float] = {}
        for cam, ns in cams.items():
            if any(n["_clk"] is None for n in ns):
                continue
            c0 = min(n["_clk"] for n in ns)
            for n in ns:
                rel[n["path"]] = n["_clk"] - c0
            L = int(math.ceil(max(rel[n["path"]] + n["duration"] for n in ns) * CFPS)) + 1
            lanes[cam] = _lane([(rel[n["path"]], n["_chr"]) for n in ns], L, 12)
        if len(lanes) < 2:
            return False

        ref = max(lanes, key=lambda c: sum(n["duration"] for n in cams[c]))
        off = {ref: 0.0}
        while len(off) < len(lanes):
            t_lo = min(off.values())
            T = int(math.ceil((max(off[c] + len(lanes[c]) / CFPS for c in off) - t_lo) * CFPS)) + 1
            mix = _chroma_mix([_lane([(off[c] - t_lo, lanes[c])], T, 12) for c in off])
            best = None
            for c in lanes:
                if c in off:
                    continue
                pk = _chroma_search(lanes[c], mix, min_overlap=min(60 * CFPS, 0.5 * len(lanes[c])))
                if _confident(pk) and (best is None or pk[0][1] > best[1][0][1]):
                    best = (c, pk)
            if not best:
                break
            c, pk = best
            off[c] = t_lo + pk[0][0]
            progress("align", len(off) / len(lanes))
        if len(off) < 2:
            return False

        for c in off:
            for n in cams[c]:
                n.update(t0=off[c] + rel[n["path"]], via=None, conf=None, method="sequência da câmera (relógio)")

        t_lo = min(n["t0"] for c in off for n in cams[c])
        T = int(math.ceil((max(n["t0"] + n["duration"] for c in off for n in cams[c]) - t_lo) * CFPS)) + CFPS * 10
        cam_lane = {c: _lane([(n["t0"] - t_lo, n["_chr"]) for n in cams[c]], int(T), 12) for c in off}
        seq = [n for c in off for n in cams[c]]
        for k, n in enumerate(seq):
            others = _chroma_mix([cam_lane[c] for c in off if c != n["cam"]])
            lag, s = _chroma_near(n["_chr"], others, n["t0"] - t_lo, reach_s=3.0)
            if s >= 0.3:
                n.update(t0=t_lo + lag, conf=round(s, 2), method="sequência da câmera + áudio")
            progress("clips", (k + 1) / len(seq))

        mix = _chroma_mix(list(cam_lane.values()))
        rest = [n for n in nodes if n.get("t0") is None]
        for k, n in enumerate(rest):
            progress(f"songs {n['name']}", (k + 1) / max(len(rest), 1))
            if len(n["_chr"]) < CFPS * 10:
                continue
            pk = _chroma_search(n["_chr"], mix, min_overlap=0.8 * len(n["_chr"]))
            if _confident(pk):
                n.update(t0=t_lo + pk[0][0], via=None, conf=round(pk[0][1], 2), method="áudio (procurado nas câmeras)")

        for n in nodes:
            if n.get("t0") is None:
                n.update(t0=None, via=None, conf=None, method="unplaced")

        progress("fine", 0.0)
        _refine_jointly(nodes, max(cams[ref], key=lambda n: n["duration"]))
        progress("fine", 1.0)
        return True
    finally:
        for n in nodes:
            for k in ("_chr", "_bf", "_clk", "_x"):
                n.pop(k, None)


def measure_drift(clip: dict[str, Any], ref: dict[str, Any], step: float = 30.0, win: float = 12.0) -> dict[str, Any] | None:
    if clip["duration"] < 4 * step:
        return None
    a, b = _audio8k(clip["analysis_path"]), _audio8k(ref["analysis_path"])
    pts = []
    t = 5.0
    while t + win < clip["duration"] - 2:
        tb = clip["t0"] - ref["t0"] + t
        if 0 < tb < ref["duration"] - win - 1:
            sa = _hp(a[int(t * SR) : int((t + win) * SR)])
            lo = int((tb - 0.15) * SR)
            sb = _hp(b[max(0, lo) : int((tb + win + 0.15) * SR)])
            if len(sb) > len(sa) and float(np.abs(sa).mean()) > 1e-4:
                lag, r = xcorr(sa, sb)
                if r > 1.5:
                    pts.append((t, (max(0, lo) + lag) / SR - t))
        t += step
    if len(pts) < 4:
        return None
    T = np.array([p[0] for p in pts])
    O = np.array([p[1] for p in pts])
    sl = [(O[j] - O[i]) / (T[j] - T[i]) for i in range(len(T)) for j in range(i + 1, len(T)) if T[j] - T[i] > 60]
    if not sl:
        return None
    k = float(np.median(sl))
    resid = O - (np.median(O - k * T) + k * T)
    return {
        "ppm": round(k * 1e6, 2),
        "points": len(pts),
        "span_s": round(float(T[-1] - T[0]), 1),
        "residual_ms": round(float(np.median(np.abs(resid)) * 1000), 2),
    }


def drift_correct(ext: dict[str, Any], ppm: float, out_dir: str | Path | None = None) -> str:
    src = config.local_path(ext["path"])
    k = ppm * 1e-6
    d = Path(out_dir) if out_dir else (Path(src).parent / "claudio_drift_corrected")
    d.mkdir(parents=True, exist_ok=True)
    delta = ext["duration"] * (1.0 / (1.0 + k) - 1.0)
    out = d / f"{Path(src).stem}_drift_corrected{delta:+.3f}.wav"
    if not out.is_file():
        info: MediaInfo = ext["info"]
        sr = int(info.audio_rate or 48000)
        ch = max(1, min(int(info.audio_channels or 2), 8))
        config.run_cmd([
            "ffmpeg", "-v", "error", "-y", "-i", src,
            "-af", f"asetrate={sr * (1 + k):.6f},aresample={sr}:resampler=soxr:precision=28",
            "-ac", str(ch), "-c:a", "pcm_s24le", str(out),
        ])
    return str(out)


def _assign_lanes(ns: list[dict[str, Any]], dur_of: Callable[[dict[str, Any]], float]) -> list[list[dict[str, Any]]]:
    lanes: list[list[dict[str, Any]]] = []
    for n in sorted(ns, key=lambda x: x["t0"]):
        for ln in lanes:
            if ln[-1]["t0"] + dur_of(ln[-1]) <= n["t0"] + 1e-3:
                ln.append(n)
                break
        else:
            lanes.append([n])
    return lanes


def sync_cameras_to_ir(
    cameras: dict[str, str | list[str]],
    *,
    external_audio: list[str] | None = None,
    proxies: dict[str, str] | None = None,
    fps: str | None = None,
    correct_drift: bool = True,
    labels: dict[str, str] | None = None,
    sequence_name: str = "Synced Sequence",
    progress: Callable[[str, float], None] = lambda *_: None,
) -> tuple[TimelineIR, dict[str, Any]]:
    """Sync cameras + external recorders and build a validated canonical TimelineIR."""
    proxy_map = {os.path.normcase(config.local_path(k)): config.local_path(v) for k, v in (proxies or {}).items()}
    nodes: list[dict[str, Any]] = []

    def add_files(cam: str, src: str | list[str], kind: str) -> None:
        paths = [src] if isinstance(src, str) else list(src)
        files: list[str] = []
        for p in paths:
            lp = config.local_path(p)
            if os.path.isdir(lp):
                files.extend(list_media_files(lp, config.VIDEO_EXT if kind == "video" else config.AUDIO_EXT))
            elif os.path.isfile(lp):
                files.append(lp)
        for f in files:
            info = probe_media(f)
            if not info.audio_streams:
                continue
            ap = proxy_map.get(os.path.normcase(f))
            if not ap or not os.path.isfile(ap):
                ap = f
            nodes.append({
                "cam": cam, "kind": kind, "path": f, "analysis_path": ap,
                "name": info.name, "duration": info.duration, "info": info,
            })

    for cam, src in cameras.items():
        add_files(cam, src, "video")
    if external_audio:
        add_files("AUDIO", external_audio, "audio")

    if len(nodes) < 2:
        raise ValueError("São necessários pelo menos 2 arquivos com áudio para sincronizar.")

    if not _place_sequence(nodes, progress):
        _place_clip_by_clip(nodes, progress)

    placed = [n for n in nodes if n.get("t0") is not None]
    if not placed:
        raise RuntimeError("Nenhum clipe pôde ser sincronizado.")

    drift_info = None
    ext = [n for n in placed if n["kind"] == "audio"]
    if ext:
        ref = max(ext, key=lambda n: n["duration"])
        long_v = sorted((n for n in placed if n["kind"] == "video" and n["duration"] >= 240), key=lambda n: -n["duration"])[:6]
        meas = [(n["name"], n["duration"], m) for n in long_v if (m := measure_drift(n, ref))]
        if meas:
            w = np.array([d for _, d, _ in meas])
            v = np.array([m["ppm"] for _, _, m in meas])
            order = np.argsort(v)
            cw = np.cumsum(w[order])
            ppm = float(v[order][np.searchsorted(cw, cw[-1] / 2)])
            drift_info = {
                "reference": ref["name"],
                "ppm": round(ppm, 2),
                "over_recording_ms": round(ppm * 1e-6 * ref["duration"] * 1000, 1),
            }
            fr = float(Fraction(fps)) if fps else 30.0
            if correct_drift and abs(drift_info["over_recording_ms"]) > 1000.0 / fr / 2.0:
                corr_path = drift_correct(ref, ppm)
                k = ppm * 1e-6
                for n in placed:
                    if n is not ref and n["kind"] == "video":
                        n["t0"] = ref["t0"] + (n["t0"] - ref["t0"]) / (1.0 + k)
                ref["corrected_path"] = corr_path
                ref["duration_corrected"] = ref["duration"] / (1.0 + k)
                drift_info["corrected_file"] = config.nle_path(corr_path)

    t_min = min(n["t0"] for n in placed)
    for n in placed:
        n["t0"] -= t_min

    vids = [n for n in placed if n["kind"] == "video"]
    if not fps:
        rates: dict[str, float] = {}
        for n in vids:
            r = n["info"].fps or "30000/1001"
            rates[r] = rates.get(r, 0.0) + n["duration"]
        fps = max(rates, key=lambda r: rates[r]) if rates else "30000/1001"
    F = float(Fraction(fps))

    cams_order: list[str] = []
    for n in placed:
        if n["cam"] not in cams_order:
            cams_order.append(n["cam"])
    vcams = [c for c in cams_order if any(n["cam"] == c and n["kind"] == "video" for n in placed)]
    acams = vcams + [c for c in cams_order if c not in vcams]
    col_map = camera_labels(acams, labels)

    W, H = next(((n["info"].width, n["info"].height) for n in vids if n["info"].width), (1920, 1080))
    ir_clips: list[TimelineClip] = []
    v_idx = 0
    for c in vcams:
        for lane in _assign_lanes([n for n in placed if n["cam"] == c and n["kind"] == "video"], lambda n: n["duration"]):
            v_idx += 1
            for k, n in enumerate(lane, 1):
                info: MediaInfo = n["info"]
                st_f = int(round(n["t0"] * F))
                dur_f = max(1, int(round(n["duration"] * F)))
                grp = f"mc-{v_idx}-{k}"
                n["_grp"] = grp
                ir_clips.append(TimelineClip(
                    id=f"mc-v{v_idx}-{k}",
                    name=info.name,
                    path=n["path"],
                    nle_path=info.nle_path,
                    clip_id=info.clip_id,
                    kind="video",
                    track_index=v_idx,
                    tl_in_f=st_f,
                    tl_out_f=st_f + dur_f,
                    src_in_s=0.0,
                    src_out_s=round(n["duration"], 4),
                    src_fps=info.fps,
                    src_duration_s=info.duration,
                    src_width=info.width,
                    src_height=info.height,
                    raw_width=info.raw_width,
                    raw_height=info.raw_height,
                    rotation_deg=float(info.user_rotation),
                    audio_channels=info.audio_channels,
                    audio_rate=info.audio_rate or 48000,
                    start_tc=info.start_tc,
                    label_color=col_map[c],
                    linked_group=grp,
                ))

    a_idx = 0
    for c in acams:
        for lane in _assign_lanes([n for n in placed if n["cam"] == c], lambda n: n.get("duration_corrected") or n["duration"]):
            a_idx += 1
            for k, n in enumerate(lane, 1):
                info = n["info"]
                p = n.get("corrected_path") or n["path"]
                dur = float(n.get("duration_corrected") or n["duration"])
                st_f = int(round(n["t0"] * F))
                dur_f = max(1, int(round(dur * F)))
                try:
                    st_lay = analyze_channel_layout(n["analysis_path"], 0.0, min(dur, 25.0))["kind"]
                except Exception:
                    st_lay = "stereo"
                layout = "stereo" if st_lay in ("stereo", "silent") and info.audio_channels >= 2 else "dual_mono"
                ir_clips.append(TimelineClip(
                    id=f"mc-a{a_idx}-{k}",
                    name=os.path.basename(p),
                    path=p,
                    nle_path=config.nle_path(p),
                    clip_id=info.clip_id,
                    kind="audio",
                    track_index=a_idx,
                    tl_in_f=st_f,
                    tl_out_f=st_f + dur_f,
                    src_in_s=0.0,
                    src_out_s=round(dur, 4),
                    src_fps=info.fps,
                    src_duration_s=dur,
                    audio_channels=info.audio_channels or 2,
                    audio_rate=info.audio_rate or 48000,
                    audio=AudioSettings(role="dialogue", layout=layout),  # type: ignore[arg-type]
                    label_color=col_map[c],
                    linked_group=n.get("_grp"),
                ))

    ir = TimelineIR(
        name=sequence_name,
        fps=fps,
        width=W,
        height=H,
        start_tc="00:00:00:00",
        clips=ir_clips,
        metadata={"multicam": True, "labels": col_map, "drift": drift_info},
    )
    report = {
        "fps": fps,
        "placed": len(placed),
        "total": len(nodes),
        "unplaced": [n["name"] for n in nodes if n.get("t0") is None],
        "drift": drift_info,
        "labels": col_map,
        "clips": [
            {
                "cam": n["cam"], "clip": n["name"],
                "start_s": round(n["t0"], 3) if n.get("t0") is not None else None,
                "duration": round(n["duration"], 2), "method": n.get("method"),
                "confidence": n.get("conf"),
            }
            for n in sorted(nodes, key=lambda x: (x["cam"], x.get("t0") if x.get("t0") is not None else 1e12))
        ],
    }
    return ir, report
