"""claudio.extras.slowmo — RIFE optical-flow slow motion directly on TimelineIR.

Detects enabled video clips with `speed < 1.0` whose native frame rate cannot cover the sequence
frame rate without inventing frames (e.g. skips 60p at 40% on a 24p timeline). Renders ProRes 422 HQ
10-bit clips via `rife_worker.py` in the isolated GPU venv (preserving source color tags for log
footage) and places them at speed=1.0 on a new non-overlapping top video track while keeping the
original clips untouched below for A/B comparison.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from claudio import config
from claudio.extras import gpu_workers
from claudio.media.probe import probe_media
from claudio.timeline.ir import TimelineClip, TimelineIR


def _matrix(st: dict[str, Any]) -> str:
    cs = str(st.get("color_space") or "").lower()
    if cs in ("bt470bg", "smpte170m"):
        return "bt601"
    if cs.startswith("bt2020"):
        return "bt2020"
    return "bt709"


def _stream_info(path: str) -> dict[str, Any]:
    raw = config.run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,color_space,color_primaries,color_transfer,color_range",
        "-of", "json", path,
    ]).stdout
    return json.loads(raw)["streams"][0]


def _check_and_place(part: Path, dst: Path, n_out: int, procs: tuple[tuple[Any, bytes, str], ...]) -> None:
    """Only a complete file gets the final name: a cut-short one would be reused as cache for ever."""
    enc_ok = procs[1][0].returncode == 0
    got = 0
    if enc_ok and part.is_file():
        st = json.loads(config.run_cmd(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=nb_frames", "-of", "json", str(part)]).stdout)["streams"]
        got = int((st or [{}])[0].get("nb_frames") or 0)
    if got < n_out:
        # The encoder stops reading at n_out frames, so the others may legitimately end with a broken pipe
        for p, e, who in procs:
            if p.returncode:
                raise RuntimeError(f"{who} falhou: " + e.decode("utf-8", "replace").strip()[-500:])
        if not got:
            raise RuntimeError("câmera lenta falhou: nenhum quadro gerado")
    os.replace(part, dst)


def interpolate_clip(
    path: str | Path,
    src_in: float,
    n_in: int,
    factor: float,
    out_path: str | Path,
    fps_out: float,
    *,
    n_out: int | None = None,
    scale: float | None = None,
) -> dict[str, Any]:
    """Interpolate [src_in, +n_in frames) by `factor` via RIFE into ProRes 422 HQ 10-bit preserving color tags."""
    miss = gpu_workers.rife_status()
    if miss:
        raise RuntimeError(miss)
    lp = config.local_path(str(path))
    dst = Path(config.local_path(str(out_path)))
    dst.parent.mkdir(parents=True, exist_ok=True)
    st = _stream_info(lp)
    # ffmpeg stands phone footage up and the new file has no rotation tag, so work on the displayed size
    info = probe_media(lp)
    W, H = (info.width, info.height) if info.width and info.height else (int(st["width"]), int(st["height"]))
    part = dst.with_name(dst.stem + ".part" + dst.suffix)
    n_out = n_out or int(round(n_in * factor))
    m = _matrix(st)
    rng = "pc" if st.get("color_range") == "pc" else "tv"
    tags = [
        x
        for k, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"), ("color_space", "-colorspace"))
        if st.get(k) and st[k] != "unknown"
        for x in (flag, str(st[k]))
    ]
    dec = [
        "ffmpeg", "-v", "error", "-ss", f"{src_in:.4f}", "-i", lp, "-an", "-frames:v", str(n_in),
        "-vf", f"scale=in_color_matrix={m}:in_range={rng}:flags=accurate_rnd+full_chroma_int,format=rgb48le",
        "-f", "rawvideo", "-pix_fmt", "rgb48le", "-",
    ]
    py = str(gpu_workers.venv_python(gpu_workers.GPU_VENV))
    wk = [
        py, str(gpu_workers.worker_script("rife_worker.py")), str(gpu_workers.RIFE_DIR),
        str(W), str(H), repr(float(factor)), str(n_in),
    ] + ([str(scale)] if scale else [])
    enc = [
        "ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb48le", "-s", f"{W}x{H}", "-r", f"{fps_out:.6f}", "-i", "-",
        "-frames:v", str(n_out),
        "-vf", f"scale=out_color_matrix={m}:out_range={rng}:flags=accurate_rnd+full_chroma_int,format=yuv422p10le",
        "-c:v", "prores_ks", "-profile:v", "3", "-vendor", "apl0", "-color_range", rng, *tags, str(part),
    ]
    t0 = time.time()
    p1 = subprocess.Popen(dec, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p2 = subprocess.Popen(wk, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p1.stdout is not None and p2.stdout is not None
    p1.stdout.close()
    p3 = subprocess.Popen(enc, stdin=p2.stdout, stderr=subprocess.PIPE)
    p2.stdout.close()
    e3 = p3.communicate()[1]
    e2 = p2.communicate()[1]
    e1 = p1.communicate()[1]
    try:
        _check_and_place(part, dst, n_out, ((p2, e2, "RIFE"), (p3, e3, "ffmpeg (ProRes)"), (p1, e1, "ffmpeg (leitura)")))
    finally:
        part.unlink(missing_ok=True)
    return {"path": str(dst), "frames": n_out, "seconds": round(time.time() - t0, 1)}


def plan_slowmo(ir: TimelineIR, *, min_speed: float = 0.05, max_speed: float = 0.995) -> list[dict[str, Any]]:
    """Inspect TimelineIR and return every slowed video clip with required RIFE factor (or skip reason)."""
    F = ir.fps_float
    items: list[dict[str, Any]] = []
    for c in sorted(ir.video_clips(), key=lambda x: (x.tl_in_f, x.track_index)):
        if not c.enabled or c.kind != "video" or not (min_speed <= c.speed <= max_speed):
            continue
        src_fps = float(Fraction(c.src_fps)) if c.src_fps else F
        n_tl = c.duration_f
        src_used = max(0.05, c.src_out_s - c.src_in_s)
        factor = F / (src_fps * c.speed)
        row: dict[str, Any] = {
            "clip": c,
            "name": c.name,
            "path": c.path,
            "tl_s": round(c.tl_in_f / F, 2),
            "speed_pct": round(c.speed * 100.0, 1),
            "fps_src": round(src_fps, 3),
            "frames_tl": n_tl,
            "src_in": c.src_in_s,
            "src_used": src_used,
            "factor": round(factor, 3),
        }
        if factor <= 1.02:
            row["skip"] = f"já tem quadros suficientes ({src_fps:g} fps a {c.speed * 100:g}% numa seq de {F:.3f} fps)"
        items.append(row)
    return items


def apply_slowmo(
    ir: TimelineIR,
    out_dir: str | Path,
    *,
    scale: float | None = None,
    dry_run: bool = False,
) -> tuple[TimelineIR, dict[str, Any]]:
    """Generate RIFE slow-mo clips for slowed shots in `ir` and place them on new top video track(s)."""
    items = plan_slowmo(ir)
    todo = [it for it in items if not it.get("skip")]
    summary = [
        {k: it[k] for k in ("name", "tl_s", "speed_pct", "factor", "frames_tl") if k in it}
        | ({"skip": it["skip"]} if it.get("skip") else {})
        for it in items
    ]
    if not todo:
        return ir, {
            "slowed": 0,
            "clips": summary,
            "note": "Nenhum clipe em câmera lenta precisa de interpolação (deixe velocidade < 100% ou os quadros nativos já bastam).",
        }
    if dry_run:
        return ir, {
            "dry_run": True,
            "to_make": len(todo),
            "frames": sum(it["frames_tl"] for it in todo),
            "clips": summary,
            "rife_ready": gpu_workers.rife_status() is None,
        }

    miss = gpu_workers.rife_status()
    if miss:
        raise RuntimeError(miss)

    dest_dir = Path(config.local_path(str(out_dir)))
    dest_dir.mkdir(parents=True, exist_ok=True)
    F = ir.fps_float
    base_top = max((c.track_index for c in ir.video_clips()), default=0) + 1
    lanes: list[int] = []  # last tl_out_f per extra track so clips never overlap
    added: list[TimelineClip] = []
    media: list[str] = []
    spent = 0.0

    for k, it in enumerate(todo):
        orig: TimelineClip = it["clip"]
        n_in = min(int(math.ceil(it["frames_tl"] / it["factor"])) + 1, max(2, int(round(it["src_used"] * it["fps_src"])) + 1))
        stem = Path(orig.path).stem
        # Cards repeat names (C0001) and a trimmed shot needs another length: both are part of the cache key
        key = hashlib.sha1(f"{orig.path}|{it['src_in']:.4f}|{it['frames_tl']}|{it['factor']}|{ir.fps}|{scale}".encode()).hexdigest()[:8]
        dst = dest_dir / f"{stem}_{it['speed_pct']:g}pct_{key}.mov"
        if not dst.is_file():
            r = interpolate_clip(orig.path, it["src_in"], n_in, it["factor"], dst, F, n_out=it["frames_tl"], scale=scale)
            spent += r["seconds"]
        media.append(config.nle_path(dst))
        info = probe_media(dst)
        lane_idx = next((li for li, end_f in enumerate(lanes) if end_f <= orig.tl_in_f), None)
        if lane_idx is None:
            lane_idx = len(lanes)
            lanes.append(0)
        lanes[lane_idx] = orig.tl_out_f
        added.append(
            orig.model_copy(
                update={
                    "id": f"slowmo_{k + 1}",
                    "name": dst.name,
                    "path": str(dst),
                    "nle_path": config.nle_path(dst),
                    "clip_id": info.clip_id,
                    "track_index": base_top + lane_idx,
                    "src_in_s": 0.0,
                    "src_out_s": round(orig.duration_f / F, 4),
                    "src_fps": ir.fps,
                    "src_duration_s": info.duration,
                    "speed": 1.0,
                    "linked_group": None,
                    "meta": {**orig.meta, "rife_from": orig.name, "rife_factor": it["factor"]},
                }
            )
        )

    new_ir = ir.model_copy(
        update={
            "name": f"{ir.name} (câmera lenta)",
            "clips": list(ir.clips) + added,
        }
    )
    return new_ir, {
        "slowed": len(added),
        "media": media,
        "slowmo_tracks": [f"V{base_top + i}" for i in range(len(lanes))],
        "clips": summary,
        "render_s": round(spent, 1),
    }
