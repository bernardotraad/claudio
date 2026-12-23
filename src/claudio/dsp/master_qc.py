"""claudio.dsp.master_qc — decoded master export QC, mono fold-down check, and visual pace analysis.

Algorithms adapted from Cinetic Studio (MIT, Leonxlnx/cinetic) for Premiere Pro / Reels / YouTube workflows:
- Rec.709 color header audit (prevents washed-out uploads on Instagram/YouTube)
- Decoded frame PTS cadence check (B-frame drops / irregular holds)
- EBU R128 integrated loudness + True Peak + 100 ms stereo-to-mono fold-down phase-loss detection
- 10 fps inner-vs-outer visual activity tracker locating stagnant/weak pacing stretches and single-frame flashes
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import subprocess
from collections import deque
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator

import numpy as np

from claudio import config
from claudio.dsp.qc import platform_rules

EXPECTED_REC709 = {
    "color_primaries": "bt709",
    "color_transfer": "bt709",
    "color_space": "bt709",
    "color_range": "tv",
}


def _tc(sec: float, fps: float = 24.0) -> str:
    f = max(0, int(round(sec * fps)))
    fi = max(1, round(fps))
    return f"{f // (fi * 3600):02d}:{f // (fi * 60) % 60:02d}:{f // fi % 60:02d}:{f % fi:02d}"


def _probe_streams(path: str) -> dict[str, Any]:
    raw = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_streams", "-show_format",
            "-of", "json", path,
        ],
        text=True,
    )
    return json.loads(raw)


def _fps_from_stream(v: dict[str, Any]) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        val = str(v.get(key) or "")
        if val and val != "0/0":
            try:
                f = float(Fraction(val))
                if 1.0 <= f <= 240.0:
                    return f
            except Exception:
                pass
    return 24.0


def check_cadence(path: str, fps: float) -> dict[str, Any]:
    """Check decoded presentation timestamps for dropped frames or irregular holds."""
    try:
        raw = subprocess.check_output(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "packet=pts_time",
                "-of", "json", path,
            ],
            text=True,
        )
        pkts = json.loads(raw).get("packets") or []
    except Exception:
        return {"frames": 0, "irregular_gaps": 0, "max_gap_frames": 1.0}

    pts = sorted(float(p["pts_time"]) for p in pkts if p.get("pts_time") is not None)
    if len(pts) < 3:
        return {"frames": len(pts), "irregular_gaps": 0, "max_gap_frames": 1.0}
    step = 1.0 / max(fps, 1.0)
    diffs = np.diff(pts)
    ratios = diffs / step
    irregular = int(np.sum((ratios > 1.6) | (ratios < 0.4)))
    worst_idx = int(np.argmax(ratios))
    return {
        "frames": len(pts),
        "irregular_gaps": irregular,
        "max_gap_frames": round(float(ratios[worst_idx]), 2),
        "worst_at_s": round(float(pts[worst_idx]), 3),
    }


def mono_fold_report(path: str, sr: int = 48000) -> dict[str, Any]:
    """Measure EBU R128 loudness, True Peak, and worst 100 ms stereo-to-mono fold-down drop."""
    lp = config.local_path(path)
    ebur = subprocess.run(
        ["ffmpeg", "-nostats", "-i", lp, "-vn", "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, check=False,
    )
    i_vals = re.findall(r"I:\s+(-?[\d.]+)\s+LUFS", ebur.stderr)
    tp_vals = re.findall(r"Peak:\s+(-?[\d.]+)\s+dBFS", ebur.stderr)
    lra_vals = re.findall(r"LRA:\s+(-?[\d.]+)\s+LU", ebur.stderr)
    lufs = float(i_vals[-1]) if i_vals else None
    true_peak_db = float(tp_vals[-1]) if tp_vals else None
    lra_lu = float(lra_vals[-1]) if lra_vals else None

    # Decode 48 kHz float32 stereo for 100 ms mono fold-down phase-cancellation measurement
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", lp, "-vn", "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True, check=False,
    ).stdout
    if not raw or len(raw) < 8 * (sr // 10):
        return {
            "has_audio": lufs is not None,
            "lufs": lufs,
            "true_peak_db": true_peak_db,
            "lra_lu": lra_lu,
            "mono_fold": None,
        }

    samples = np.frombuffer(raw, dtype=np.float32)
    n_pairs = len(samples) // 2
    stereo_arr = samples[: n_pairs * 2].reshape(-1, 2)
    block = sr // 10  # 100 ms
    n_blocks = len(stereo_arr) // block
    if n_blocks < 1:
        return {"has_audio": True, "lufs": lufs, "true_peak_db": true_peak_db, "lra_lu": lra_lu, "mono_fold": None}

    sec = stereo_arr[: n_blocks * block].reshape(n_blocks, block, 2)
    # Average per-channel power vs mono sum power ((L+R)/2)^2
    stereo_pwr = (sec ** 2).mean(axis=(1, 2))
    mono_pwr = (sec.mean(axis=2) ** 2).mean(axis=1)
    floor_pwr = max(float(stereo_pwr.max()) * 1e-4, 10 ** (-45.0 / 10.0))
    active = stereo_pwr >= floor_pwr

    if not np.any(active):
        fold = {"worst_drop_db": 0.0, "worst_at_s": 0.0, "mean_drop_db": 0.0, "active_blocks": 0}
    else:
        loss_db = 10.0 * np.log10((stereo_pwr + 1e-16) / (mono_pwr + 1e-16))
        eligible = np.where(active, loss_db, -999.0)
        worst_idx = int(np.argmax(eligible))
        fold = {
            "worst_drop_db": round(float(max(0.0, eligible[worst_idx])), 2),
            "worst_at_s": round(worst_idx * 0.1, 2),
            "mean_drop_db": round(float(max(0.0, np.mean(loss_db[active]))), 2),
            "active_blocks": int(np.sum(active)),
        }

    return {
        "has_audio": True,
        "lufs": lufs,
        "true_peak_db": true_peak_db,
        "lra_lu": lra_lu,
        "mono_fold": fold,
    }


def _display_size(v: dict[str, Any]) -> tuple[int, int]:
    """Size as played: phone footage is stored lying down with a rotation tag."""
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    rot = next((int(sd["rotation"]) for sd in v.get("side_data_list") or [] if "rotation" in sd), 0)
    return (h, w) if abs(rot) % 180 == 90 else (w, h)


def _decoded_frames(path: str, vf: str, shape: tuple[int, ...]) -> Iterator[np.ndarray]:
    size = int(np.prod(shape))
    p = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", path, "-an", "-vf", vf, "-f", "rawvideo", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, bufsize=size,
        creationflags=config.NO_WINDOW,
    )
    try:
        while len(buf := p.stdout.read(size)) == size:  # type: ignore[union-attr]
            yield np.frombuffer(buf, np.uint8).reshape(shape).astype(np.int16)
    finally:
        p.stdout.close()  # type: ignore[union-attr]
        p.kill()
        p.wait()


def flash_frames(path: str, fps: float, size: tuple[int, int]) -> list[dict[str, Any]]:
    """1 or 2 stray frames between equal ones, read at the native rate (at 10 fps most of them were never looked at)."""
    w, h = size
    out: list[dict[str, Any]] = []
    win: deque[np.ndarray] = deque(maxlen=4)
    last = -9
    for i, f in enumerate(_decoded_frames(path, f"scale={w}:{h}:flags=area,format=gray", (h, w))):
        win.append(f)
        for k in (1, 2):
            if len(win) < k + 2 or i - 1 - last <= 2:
                continue
            seq = list(win)[-(k + 2):]
            sc = min(_local_flash_score(seq[0], m, seq[-1]) for m in seq[1:-1])
            if sc > 0:
                last = i - 1
                out.append({"at_s": round((i - k) / fps, 3), "score": sc, "frames": k})
                break
    return out


def _local_flash_score(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> float:
    """Detect a single-frame transient spike where frame b diverges strongly from both a and c."""
    d_ac = float(np.mean(np.abs(a.astype(np.int16) - c.astype(np.int16))))
    d_ab = float(np.mean(np.abs(a.astype(np.int16) - b.astype(np.int16))))
    d_bc = float(np.mean(np.abs(b.astype(np.int16) - c.astype(np.int16))))
    if d_ac < 8.0 and min(d_ab, d_bc) > 22.0 and min(d_ab, d_bc) > 3.2 * (d_ac + 1.0):
        return round(min(d_ab, d_bc), 1)
    return 0.0


def visual_pace_report(
    path: str,
    *,
    fps_sample: int = 10,
    width: int = 240,
    window_s: float = 1.4,
    tail_s: float = 1.2,
) -> dict[str, Any]:
    """Measure decoded visual pace (10 fps inner-vs-outer motion) to locate stagnant stretches & flashes."""
    lp = config.local_path(path)
    meta = _probe_streams(lp)
    v = next((s for s in meta.get("streams") or [] if s.get("codec_type") == "video"), None)
    if not v:
        raise ValueError(f"Nenhum stream de vídeo encontrado em: {path}")

    vw, vh = _display_size(v)
    vw, vh = vw or 1920, vh or 1080
    dur = float(v.get("duration") or meta.get("format", {}).get("duration") or 0.0)
    tw = max(64, (width // 2) * 2)
    th = max(64, (int(round(tw * vh / max(vw, 1))) // 2) * 2)

    step_gap = max(1, int(round(0.2 * fps_sample)))  # compare 200 ms apart

    areas: list[float] = []
    centers: list[float] = []
    outers: list[float] = []
    times: list[float] = []

    y0, y1 = th // 4, th - th // 4
    x0, x1 = tw // 4, tw - tw // 4
    total_px = tw * th
    inner_px = max(1, (y1 - y0) * (x1 - x0))
    outer_px = max(1, total_px - inner_px)

    # Streamed: a 10 min master decoded at once took gigabytes of RAM
    n = 0
    recent: deque[np.ndarray] = deque(maxlen=step_gap)
    for b in _decoded_frames(lp, f"fps={fps_sample},scale={tw}:{th}:flags=area,format=rgb24", (th, tw, 3)):
        if len(recent) == step_gap:
            # Ignore small sensor grain (<= 16 code values in 8-bit RGB)
            changed = np.max(np.abs(recent[0] - b), axis=-1) > 16
            c_sum = int(changed.sum())
            in_sum = int(changed[y0:y1, x0:x1].sum())
            areas.append(c_sum / total_px)
            centers.append(in_sum / inner_px)
            outers.append((c_sum - in_sum) / outer_px)
            times.append((n - step_gap / 2.0) / fps_sample)
        recent.append(b)
        n += 1
    if n < 3:
        return {
            "duration_s": round(dur, 2),
            "samples": n,
            "median_activity": 0.0,
            "quiet_runs": [],
            "flashes": [],
            "quiet_tail_s": 0.0,
        }
    flashes = flash_frames(lp, _fps_from_stream(v), (tw // 2, max(2, th // 2)))

    area_arr = np.asarray(areas, dtype=np.float32)
    center_arr = np.asarray(centers, dtype=np.float32)
    quiet = (area_arr < 0.035) & (center_arr < 0.085)
    # Bridge isolated single-step mild excursions inside an otherwise quiet stretch
    if len(quiet) >= 3:
        quiet[1:-1] |= quiet[:-2] & quiet[2:] & (area_arr[1:-1] < 0.065)

    # Measure intentional stationary ending (quiet tail)
    quiet_tail_s = 0.0
    for q in reversed(quiet):
        if q:
            quiet_tail_s += 1.0 / fps_sample
        else:
            break

    # Find contiguous quiet runs excluding the final tail_s seconds
    cutoff_t = max(0.0, (dur or (n / fps_sample)) - tail_s)
    padded = np.r_[False, quiet, False]
    edges = np.flatnonzero(np.diff(padded))
    quiet_runs: list[dict[str, Any]] = []
    for s_idx, e_idx in zip(edges[0::2], edges[1::2]):
        s_t = round(s_idx / fps_sample, 2)
        e_t = round(min(e_idx / fps_sample, dur or (n / fps_sample)), 2)
        run_dur = round(e_t - s_t, 2)
        if run_dur >= window_s and s_t < cutoff_t:
            quiet_runs.append({
                "start_s": s_t,
                "end_s": e_t,
                "dur_s": run_dur,
                "area": round(float(area_arr[s_idx:e_idx].mean()), 4),
                "center": round(float(center_arr[s_idx:e_idx].mean()), 4),
            })

    quiet_runs.sort(key=lambda r: (-r["dur_s"], r["area"]))
    return {
        "duration_s": round(dur or (n / fps_sample), 2),
        "samples": len(areas),
        "median_activity": round(float(np.median(area_arr)) if len(area_arr) else 0.0, 4),
        "p90_activity": round(float(np.percentile(area_arr, 90)) if len(area_arr) else 0.0, 4),
        "quiet_runs": quiet_runs[:10],
        "flashes": flashes[:10],
        "quiet_tail_s": round(quiet_tail_s, 2),
    }


def qc_master(
    video_path: str,
    *,
    platform: str | None = None,
    window_s: float = 1.4,
) -> dict[str, Any]:
    """Full master/export audit: Rec.709 color tags, frame cadence, LUFS/True Peak, mono fold-down, and visual pace."""
    pf = platform_rules(platform)
    lp = config.local_path(video_path)
    if not os.path.isfile(lp):
        raise FileNotFoundError(f"Arquivo não encontrado: {video_path}")

    meta = _probe_streams(lp)
    streams = meta.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise ValueError(f"Sem stream de vídeo em: {video_path}")

    vw, vh = _display_size(v)
    fps = _fps_from_stream(v)
    dur = float(v.get("duration") or meta.get("format", {}).get("duration") or 0.0)
    codec = str(v.get("codec_name") or "")
    pix_fmt = str(v.get("pix_fmt") or "")

    issues: list[dict[str, Any]] = []

    def add(sev: str, t: float, what: str, detail: str = "") -> None:
        issues.append({"severity": sev, "tl": round(t, 3), "tc": _tc(t, fps), "issue": what, "detail": detail})

    # 1. Rec.709 color tag audit (avoids washed-out web/Instagram playback)
    color = {k: v.get(k) for k in EXPECTED_REC709}
    missing_tags = [k for k, want in EXPECTED_REC709.items() if not color.get(k) or color.get(k) == "unknown"]
    mismatch_tags = [
        f"{k}={color[k]} (esperado {want})"
        for k, want in EXPECTED_REC709.items()
        if color.get(k) and color.get(k) != "unknown" and color.get(k) != want
    ]
    if missing_tags:
        add(
            "aviso",
            0.0,
            "tags de cor Rec.709 ausentes",
            f"faltando {', '.join(missing_tags)} — Instagram/YouTube podem deixar o vídeo lavado (marque Rec.709 / 1-1-1 no export)",
        )
    elif mismatch_tags:
        add("aviso", 0.0, "espaço de cor diferente de Rec.709 web", "; ".join(mismatch_tags))

    if pix_fmt and pix_fmt not in ("yuv420p", "yuv420p10le", "nv12"):
        add("aviso", 0.0, "pix_fmt pouco compatível para web", f"{pix_fmt} (preferir yuv420p)")

    # 2. Frame cadence audit
    cad = check_cadence(lp, fps)
    if cad["irregular_gaps"] > 0 and cad["max_gap_frames"] >= 2.0:
        add(
            "aviso",
            cad.get("worst_at_s", 0.0),
            "cadência de frames irregular",
            f"{cad['irregular_gaps']} salto(s), maior intervalo {cad['max_gap_frames']} frames",
        )

    # 3. Audio loudness + True Peak + Mono fold-down (phone speaker safety)
    aud = mono_fold_report(lp)
    target_lufs = pf["lufs"] if pf else -14.0
    if not aud["has_audio"]:
        add("aviso", 0.0, "arquivo sem áudio", "verifique se o vídeo deveria ter som")
    else:
        lufs = aud["lufs"]
        tp = aud["true_peak_db"]
        if tp is not None and tp > -1.0:
            add("erro" if tp > -0.2 else "aviso", 0.0, "True Peak acima de -1.0 dBTP", f"{tp:+.1f} dBTP (risco de distorção/clipping no codec do Instagram/YouTube)")
        if lufs is not None:
            diff_lufs = lufs - target_lufs
            if abs(diff_lufs) > 2.5:
                sug = f"{-diff_lufs:+.1f} dB"
                add(
                    "aviso",
                    0.0,
                    f"loudness fora do alvo ({target_lufs:.0f} LUFS)",
                    f"medido {lufs:.1f} LUFS — ajuste sugerido de ganho: {sug}",
                )
        fold = aud.get("mono_fold")
        if fold and fold["worst_drop_db"] >= 4.0:
            add(
                "aviso",
                fold["worst_at_s"],
                "cancelamento de fase no mono (celular)",
                f"queda de -{fold['worst_drop_db']:.1f} dB ao somar L+R em mono em {fold['worst_at_s']:.1f}s — confira estéreo/microfones",
            )

    # 4. Visual pace + decoded flash frames
    pace = visual_pace_report(lp, window_s=window_s)
    for fl in pace["flashes"]:
        add("aviso", fl["at_s"], "flash frame no export", f"{fl['frames']} quadro(s) diferente(s) no meio do plano: sobra de corte ou flash de foto (score {fl['score']})")
    for qr in pace["quiet_runs"][:5]:
        add(
            "aviso",
            qr["start_s"],
            "trecho visualmente parado / ritmo baixo",
            f"{qr['start_s']:.1f}s–{qr['end_s']:.1f}s ({qr['dur_s']:.1f}s sem movimento no centro do quadro)",
        )

    # 5. Platform dimension & duration compliance
    if pf:
        if (vw, vh) != pf["size"]:
            add("erro", 0.0, f"resolução ≠ {pf['label']}", f"{vw}x{vh} (esperado {pf['size'][0]}x{pf['size'][1]})")
        if pf["max_s"] and dur > pf["max_s"]:
            add("aviso", dur, f"duração acima do limite ({pf['label']})", f"{dur:.1f}s > {pf['max_s']}s")

    issues.sort(key=lambda x: (0 if x["severity"] == "erro" else 1, x["tl"]))

    # Ready-to-apply Premiere markers for stagnant pacing stretches & flashes
    suggested_markers = [
        {"op": "add_marker", "at_s": qr["start_s"], "name": "Ritmo baixo", "comment": f"{qr['dur_s']:.1f}s parado"}
        for qr in pace["quiet_runs"][:5]
    ] + [
        {"op": "add_marker", "at_s": fl["at_s"], "name": "Flash", "comment": f"score {fl['score']}"}
        for fl in pace["flashes"][:5]
    ]

    return {
        "file": config.nle_path(lp),
        "duration_s": round(dur, 2),
        "size": f"{vw}x{vh}",
        "fps": round(fps, 3),
        "codec": codec,
        "pix_fmt": pix_fmt,
        "color": color,
        "cadence": cad,
        "audio": aud,
        "pace": pace,
        "suggested_markers": suggested_markers,
        "summary": {
            "erros": sum(1 for i in issues if i["severity"] == "erro"),
            "avisos": sum(1 for i in issues if i["severity"] == "aviso"),
        },
        "issues": issues,
    }
