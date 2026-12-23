"""claudio.dsp.qc — pre-export visual, audio, spectral voice, and delivery platform QC on TimelineIR."""
from __future__ import annotations

import os
import subprocess
from typing import Any

import numpy as np

from claudio import config
from claudio.media.probe import probe_media
from claudio.timeline.ir import TimelineIR

MUFFLED_DB = -26.0
PLATFORMS: dict[str, dict[str, Any]] = {
    "reels": {"size": (1080, 1920), "max_s": 90, "lufs": -14.0, "label": "Instagram Reels"},
    "tiktok": {"size": (1080, 1920), "max_s": 600, "lufs": -14.0, "label": "TikTok"},
    "shorts": {"size": (1080, 1920), "max_s": 60, "lufs": -14.0, "label": "YouTube Shorts"},
    "feed": {"size": (1080, 1350), "max_s": 60, "lufs": -14.0, "label": "Feed 4:5"},
    "youtube": {"size": (1920, 1080), "max_s": None, "lufs": -14.0, "label": "YouTube 16:9"},
    "youtube4k": {"size": (3840, 2160), "max_s": None, "lufs": -14.0, "label": "YouTube 4K"},
    "podcast": {"size": (1920, 1080), "max_s": None, "lufs": -16.0, "label": "Podcast"},
    "tv": {"size": (1920, 1080), "max_s": None, "lufs": -23.0, "label": "TV Broadcast"},
}


def platform_rules(platform: str | None) -> dict[str, Any] | None:
    """Delivery rules by name. A typo must fail loudly: skipping the check looked like an approval."""
    if not platform:
        return None
    key = platform.strip().lower()
    if key not in PLATFORMS:
        raise ValueError(f"plataforma desconhecida: {platform} (use {', '.join(PLATFORMS)})")
    return PLATFORMS[key]


def _tc(sec: float, fps: float) -> str:
    f = int(round(sec * fps))
    fi = max(1, round(fps))
    return f"{f // (fi * 3600):02d}:{f // (fi * 60) % 60:02d}:{f // fi % 60:02d}:{f % fi:02d}"


def voice_spectral_report(path: str, s: float, e: float, sr: int = 48000) -> dict[str, Any] | None:
    lp = config.local_path(path)
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-ss", f"{max(s, 0.0):.3f}", "-t", f"{min(max(e - s, 0.5), 25.0):.3f}",
            "-i", lp, "-vn", "-ac", "2", "-ar", str(sr), "-f", "s16le", "-",
        ],
        capture_output=True,
    ).stdout
    if not raw:
        return None
    x = np.frombuffer(raw, np.int16)[: (len(raw) // 4) * 2].astype(np.float32) / 32768.0
    L, R = x[0::2], x[1::2]
    if len(L) < sr // 2:
        return None
    m = (L + R) / 2.0
    spec = np.abs(np.fft.rfft(m * np.hanning(len(m)))) ** 2
    fr = np.fft.rfftfreq(len(m), 1 / sr)
    tot = float(spec[fr > 80].sum()) + 1e-12
    band = lambda lo, hi=sr: float(10.0 * np.log10(spec[(fr >= lo) & (fr < hi)].sum() / tot + 1e-12))
    lv = lambda v: float(20.0 * np.log10(np.sqrt(np.mean(v ** 2)) + 1e-9))
    both = lv(L) > -45.0 and lv(R) > -45.0
    corr = float(np.corrcoef(L, R)[0, 1]) if both else None
    peak = float(20.0 * np.log10(np.abs(m).max() + 1e-9))
    return {
        "below_300_db": round(band(80, 300), 1),
        "above_3k_db": round(band(3000), 1),
        "above_6k_db": round(band(6000), 1),
        "lr_corr": round(corr, 2) if corr is not None else None,
        "left_db": round(lv(L), 1),
        "right_db": round(lv(R), 1),
        "rms_db": round(lv(m), 1),
        "peak_db": round(peak, 1),
    }


def qc_timeline(ir: TimelineIR, platform: str | None = None, check_audio_files: bool = True) -> dict[str, Any]:
    """Inspect a TimelineIR for editorial, technical, voice spectral, and delivery platform issues."""
    pf = platform_rules(platform)
    F = ir.fps_float
    issues: list[dict[str, Any]] = []

    def add(sev: str, t: float, what: str, detail: str = "") -> None:
        issues.append({"severity": sev, "tl": round(t, 3), "tc": _tc(t, F), "issue": what, "detail": detail})

    vids = ir.video_clips()
    auds = ir.audio_clips()

    # Overlaps per track
    by_track: dict[str, list] = {}
    for c in ir.clips:
        key = f"{'A' if c.kind == 'audio' else 'V'}{c.track_index}"
        by_track.setdefault(key, []).append(c)
    for tr, items in by_track.items():
        items.sort(key=lambda c: c.tl_in_f)
        for a, b in zip(items, items[1:]):
            if b.tl_in_f < a.tl_out_f:
                add("erro", b.tl_in_f / F, f"clipes sobrepostos em {tr}", f"{a.name} / {b.name}")

    # Black gaps
    v1 = sorted((c for c in vids if c.track_index == 1 and c.enabled), key=lambda c: c.tl_in_f)
    if v1 and v1[0].tl_in_f > 0:
        add("aviso", 0.0, "preto no começo (V1 vazia)", f"{v1[0].tl_in_f / F:.2f}s")
    # an adjustment layer has no picture of its own, so it never hides a hole
    covered = sorted((c.tl_in_f, c.tl_out_f) for c in vids if c.enabled and not c.meta.get("adjustment_layer"))
    end = 0
    for s, e in covered:
        if s > end and end > 0:
            add("erro", end / F, "buraco na imagem (preto)", f"{(s - end) / F:.2f}s sem vídeo")
        end = max(end, e)

    # Per-clip checks
    for c in ir.clips:
        if c.kind in ("video", "still") and 0 < c.duration_f <= 3:
            add("erro", c.tl_in_f / F, "flash frame", f"{c.name}: {c.duration_f} frame(s)")
        if not c.enabled:
            add("aviso", c.tl_in_f / F, "clipe desativado", f"{'A' if c.kind == 'audio' else 'V'}{c.track_index} {c.name}")
        if c.path and not os.path.exists(c.path):
            add("erro", c.tl_in_f / F, "mídia offline", config.nle_path(c.path))
        elif c.path and c.kind != "still":
            dur = c.src_duration_s
            if dur is None:
                try:
                    dur = probe_media(c.path).duration
                except Exception:
                    dur = None
            if dur is not None and c.src_out_s > dur + 1.5 / F:
                add("erro", c.tl_in_f / F, "clipe passa do fim da mídia", f"{c.name}: out {c.src_out_s:.2f}s > {dur:.2f}s")

    # Duplicate takes & uncovered jump cuts
    en_v = [c for c in vids if c.enabled and c.path and c.kind == "video"]
    # Group repeats: a grain/texture loop is ONE finding, not one per pair of copies
    groups: list[list] = []
    for c in sorted(en_v, key=lambda x: x.tl_in_f):
        for g in groups:
            a = g[0]
            ov = min(a.src_out_s, c.src_out_s) - max(a.src_in_s, c.src_in_s)
            if a.path == c.path and ov > 0.5 * min(a.src_out_s - a.src_in_s, c.src_out_s - c.src_in_s):
                g.append(c)
                break
        else:
            groups.append([c])
    for g in groups:
        if len(g) < 2:
            continue
        at = [f"{c.tl_in_f / F:.1f}s" for c in g]
        if len(g) == 2:
            add("aviso", g[1].tl_in_f / F, "mesmo trecho usado duas vezes", f"{g[0].name} em {at[0]} e {at[1]}")
        else:
            more = f" e mais {len(at) - 5}" if len(at) > 5 else ""
            add("aviso", g[1].tl_in_f / F, f"mesmo trecho usado {len(g)} vezes", f"{g[0].name} em {', '.join(at[:5])}{more}")

    for a, b in zip(v1, v1[1:]):
        if a.path and a.path == b.path and b.tl_in_f == a.tl_out_f and 0 < (b.src_in_s - a.src_out_s) < 1.0:
            covered_broll = any(c.track_index >= 2 and c.enabled and c.tl_in_f <= b.tl_in_f < c.tl_out_f for c in vids)
            if not covered_broll:
                add("aviso", b.tl_in_f / F, "jump cut descoberto", f"{a.name}: pula {b.src_in_s - a.src_out_s:.2f}s")

    # Spectral voice & audio checks
    a1 = sorted((c for c in auds if c.track_index == 1 and c.enabled and c.path), key=lambda c: c.tl_in_f)
    if check_audio_files:
        seen_paths: set[str] = set()
        levels: list[tuple[str, float, float]] = []
        for c in a1:
            if not os.path.exists(c.path):
                continue
            r = voice_spectral_report(c.path, c.src_in_s, c.src_out_s)
            if not r:
                continue
            eff_db = r["rms_db"] + c.audio.gain_db
            levels.append((c.name, c.tl_in_f / F, eff_db))
            if r["peak_db"] > -0.5:
                add("aviso", c.tl_in_f / F, "áudio estourando na fonte", f"{c.name}: pico {r['peak_db']} dBFS")
            if c.path not in seen_paths:
                seen_paths.add(c.path)
                if r["above_3k_db"] < MUFFLED_DB:
                    add("aviso", c.tl_in_f / F, "voz abafada", f"{c.name}: >3kHz = {r['above_3k_db']} dB (EQ: HPF 80Hz, -3dB@250Hz, +3dB@3.5kHz)")
                if r["lr_corr"] is not None and r["lr_corr"] < 0.5:
                    add("aviso", c.tl_in_f / F, "dois microfones diferentes em L/R", f"{c.name}: corr={r['lr_corr']} — use stereo_fix")
            if c.audio.gain_db >= 6.0 and r["rms_db"] < -50.0:
                add("aviso", c.tl_in_f / F, "clipe quase mudo com ganho alto", f"{c.name}: {r['rms_db']} dBFS + {c.audio.gain_db:+.1f} dB")
        for (na, _, la), (nb, tb, lb) in zip(levels, levels[1:]):
            if abs(la - lb) > 6.0:
                add("aviso", tb, "salto de volume entre falas", f"{na} {la:.0f} dB → {nb} {lb:.0f} dB")

    # Delivery platform checks
    if pf:
        if (ir.width, ir.height) != pf["size"]:
            add("erro", 0.0, f"formato ≠ {pf['label']}", f"{ir.width}x{ir.height} (esperado {pf['size'][0]}x{pf['size'][1]})")
        if pf["max_s"] and ir.duration_s > pf["max_s"]:
            add("aviso", ir.duration_s, f"duração acima do limite ({pf['label']})", f"{ir.duration_s:.1f}s > {pf['max_s']}s")

    issues.sort(key=lambda x: (0 if x["severity"] == "erro" else 1, x["tl"]))
    return {
        "timeline": ir.name,
        "duration_s": round(ir.duration_s, 2),
        "fps": ir.fps,
        "size": f"{ir.width}x{ir.height}",
        "summary": {
            "erros": sum(1 for i in issues if i["severity"] == "erro"),
            "avisos": sum(1 for i in issues if i["severity"] == "aviso"),
        },
        "issues": issues,
    }
