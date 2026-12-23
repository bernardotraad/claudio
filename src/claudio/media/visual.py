"""claudio.media.visual — contact sheets, timeline strips, exact frames, reframe previews, and storyboards."""
from __future__ import annotations

import io
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from claudio import config
from claudio.media.probe import MediaInfo, probe_media
from claudio.media.store import JobStore
from claudio.timeline.ir import Reframe, TimelineIR, crop_box_from_subject


def _font(size: int = 14) -> ImageFont.ImageFont:
    for cand in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ):
        if Path(cand).is_file():
            try:
                return ImageFont.truetype(cand, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _label(img: Image.Image, lines: list[str], font: ImageFont.ImageFont) -> None:
    dr = ImageDraw.Draw(img)
    y = 2
    for ln in lines:
        if not ln:
            continue
        bb = dr.textbbox((0, 0), ln, font=font)
        dr.rectangle([0, y, bb[2] + 6, y + bb[3] + 4], fill=(0, 0, 0))
        dr.text((3, y + 1), ln, fill=(255, 230, 0), font=font)
        y += bb[3] + 5


def to_jpeg(img: Image.Image, quality: int = 82, max_side: int = 2400) -> bytes:
    if max(img.size) > max_side:
        r = max_side / max(img.size)
        img = img.resize((int(img.width * r), int(img.height * r)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _rot_vf(deg: int) -> str:
    d = deg % 360
    if d == 90:
        return "transpose=1,"
    if d == 180:
        return "transpose=1,transpose=1,"
    if d == 270:
        return "transpose=2,"
    return ""


def grab(path: str | Path, t: float, width: int = 640, user_rotation: int = 0) -> Image.Image:
    lp = config.local_path(str(path))
    raw = b""
    # Audio often outlasts the picture, and t == duration has no frame: step back to the last one
    for back in (0.0, 0.1, 0.5, 2.0):
        try:
            raw = config.run_cmd([
                "ffmpeg", "-loglevel", "error", "-ss", f"{max(t - back, 0.0):.3f}", "-i", lp,
                "-frames:v", "1", "-vf", f"{_rot_vf(user_rotation)}scale={width}:-2",
                "-pix_fmt", "rgb24", "-f", "image2pipe", "-vcodec", "ppm", "-",
            ]).stdout
        except RuntimeError:
            if back == 0.0 and t < 0.1 or not Path(lp).is_file():
                raise
        if raw or t - back <= 0:
            break
    if not raw:
        raise RuntimeError(f"sem imagem em {t:.2f}s de {Path(lp).name}")
    hdr = raw[:64].split(maxsplit=4)
    w, h = int(hdr[1]), int(hdr[2])
    off = len(b" ".join(hdr[:4])) + 1
    return Image.frombytes("RGB", (w, h), raw[off : off + w * h * 3])


def grab_many(path: str | Path, s: float, e: float, n: int, width: int = 360, user_rotation: int = 0) -> list[tuple[float, Image.Image]]:
    dur = max(e - s, 0.05)
    ts = [s + (k + 0.5) * dur / max(n, 1) for k in range(max(n, 1))]
    with ThreadPoolExecutor(min(4, len(ts))) as ex:
        ims = list(ex.map(lambda t: grab(path, t, width, user_rotation), ts))
    return list(zip(ts, ims))


def _words_at(words: list[dict[str, Any]], t: float, span: float = 1.0) -> str:
    return " ".join(w["w"] for w in words if w["s"] < t + span / 2 and w["e"] > t - span / 2)


def contact_sheet(
    info: MediaInfo,
    words: list[dict[str, Any]] | None = None,
    *,
    start: float | None = None,
    end: float | None = None,
    count: int = 12,
) -> tuple[Image.Image, list[float]]:
    clk = info.clock()
    s = 0.0 if start is None else max(0.0, start)
    e = info.duration if end is None else min(end, info.duration)
    ow, oh = info.oriented_size
    portrait = oh > ow
    cols = 6 if portrait else 4
    width = 260 if portrait else 400
    frames = grab_many(info.path, s, e, max(2, min(count, 48)), width, info.user_rotation)
    tw, th = frames[0][1].size
    rows = math.ceil(len(frames) / cols)
    font = _font(13 if width < 300 else 15)
    sheet = Image.new("RGB", (cols * tw, rows * th), (20, 20, 20))
    for k, (t, im) in enumerate(frames):
        said = _words_at(words or [], t)
        _label(im, [clk.stamp(t), (said[:38] + "…") if len(said) > 38 else said], font)
        sheet.paste(im, ((k % cols) * tw, (k // cols) * th))
    return sheet, [round(t, 2) for t, _ in frames]


def timeline_strip(
    info: MediaInfo,
    words: list[dict[str, Any]],
    rms_db: np.ndarray | None,
    silence_thr_db: float,
    cuts_sec: list[float],
    start: float,
    end: float,
    thumbs: int = 8,
    width: int = 1600,
) -> Image.Image:
    clk = info.clock()
    s, e = max(0.0, start), min(end, info.duration)
    span = max(e - s, 0.05)
    tw = width // max(thumbs, 1)
    top = grab_many(info.path, s, e, thumbs, tw, info.user_rotation) if info.has_video else []
    th = top[0][1].height if top else 0
    WH, WD = 140, 70
    H = th + WH + WD + 28
    img = Image.new("RGB", (width, H), (16, 16, 16))
    dr = ImageDraw.Draw(img)
    X = lambda t: int((t - s) / span * (width - 1))

    for k, (t, im) in enumerate(top):
        _label(im, [clk.stamp(t)], _font(11))
        img.paste(im, (k * tw, 0))

    if rms_db is not None and len(rms_db):
        y0 = th
        hop = 0.02
        for x in range(width):
            t = s + x / width * span
            a, b = int(t / hop), max(int(t / hop) + 1, int((t + span / width) / hop))
            v = float(rms_db[a:b].max()) if a < len(rms_db) else -90.0
            hgt = max(1, int((min(max(v, -60.0), 0.0) + 60.0) / 60.0 * (WH - 10)))
            col = (90, 200, 255) if v > silence_thr_db else (70, 70, 90)
            dr.line([(x, y0 + WH // 2 - hgt // 2), (x, y0 + WH // 2 + hgt // 2)], fill=col)

    for c in cuts_sec:
        if s <= c <= e:
            dr.line([(X(c), 0), (X(c), H)], fill=(255, 60, 60), width=2)

    yw = th + WH
    font = _font(13)
    for k, w in enumerate(x for x in words if x["e"] > s and x["s"] < e):
        x1, x2 = X(max(w["s"], s)), X(min(w["e"], e))
        row = k % 2
        dr.rectangle(
            [x1, yw + 4 + row * 32, max(x2, x1 + 2), yw + 30 + row * 32],
            outline=(255, 210, 0),
            fill=(60, 50, 0) if w.get("p", 1.0) > 0.6 else (90, 20, 20),
        )
        dr.text((x1 + 2, yw + 8 + row * 32), w["w"], fill=(255, 255, 255), font=font)

    return img


def frames_image(info: MediaInfo, times: list[float], words: list[dict[str, Any]] | None = None, width: int = 960) -> Image.Image:
    clk = info.clock()
    ims = []
    for t in times[:6]:
        im = grab(info.path, t, width, info.user_rotation)
        _label(im, [clk.stamp(t) + f"  frame {clk.frame(t, 'floor')}", _words_at(words or [], t, 0.6)], _font(18))
        ims.append(im)
    cols = 1 if len(ims) == 1 else 2
    w, h = ims[0].size
    out = Image.new("RGB", (w * cols, h * math.ceil(len(ims) / cols)), (0, 0, 0))
    for k, im in enumerate(ims):
        out.paste(im, ((k % cols) * w, (k // cols) * h))
    return out


def reframe_preview(info: MediaInfo, times: list[float], target_w: int, target_h: int, reframe: Reframe) -> Image.Image:
    clk = info.clock()
    ow, oh = info.oriented_size
    cx, cy, cw, ch = crop_box_from_subject(ow, oh, target_w, target_h, reframe.subject_x, reframe.subject_y, reframe.zoom)
    ims = []
    for t in times[:4]:
        im = grab(info.path, t, 640, info.user_rotation)
        sc = im.width / max(ow, 1)
        dim = Image.new("RGB", im.size, (0, 0, 0))
        mask = Image.new("L", im.size, 150)
        ImageDraw.Draw(mask).rectangle([cx * sc, cy * sc, (cx + cw) * sc, (cy + ch) * sc], fill=0)
        im = Image.composite(dim, im, mask)
        ImageDraw.Draw(im).rectangle([cx * sc, cy * sc, (cx + cw) * sc - 1, (cy + ch) * sc - 1], outline=(255, 220, 0), width=2)
        _label(im, [clk.stamp(t), f"subj=({reframe.subject_x:.2f},{reframe.subject_y:.2f}) zoom={reframe.zoom:g}"], _font(14))
        ims.append(im)
    w, h = ims[0].size
    cols = min(2, len(ims))
    out = Image.new("RGB", (w * cols, h * math.ceil(len(ims) / cols)))
    for k, im in enumerate(ims):
        out.paste(im, ((k % cols) * w, (k // cols) * h))
    return out


def storyboard_from_ir(ir: TimelineIR) -> Image.Image:
    """Visual review storyboard straight from source media (zero render required)."""
    F = ir.fps_float
    portrait = ir.height > ir.width
    tw = 220 if portrait else 300
    items = sorted(ir.video_clips(), key=lambda c: (c.tl_in_f, c.track_index))
    tiles = []
    for c in items:
        t = (c.src_in_s + c.src_out_s) / 2.0
        if c.kind == "still":
            im = Image.open(config.local_path(c.path)).convert("RGB")
        else:
            im = grab(c.path, t, 640, int(c.rotation_deg))
        im.thumbnail((tw, int(tw * ir.height / max(ir.width, 1))))
        _label(im, [f"V{c.track_index} {c.tl_in_f / F:.2f}s ({c.duration_f / F:.2f}s)", c.name[:22]], _font(12))
        tiles.append(im)
    if not tiles:
        return Image.new("RGB", (400, 120), (20, 20, 20))
    th = max(im.height for im in tiles)
    cols = min(len(tiles), 8 if portrait else 6)
    rows = math.ceil(len(tiles) / cols)
    out = Image.new("RGB", (cols * tw, rows * th), (18, 18, 18))
    for k, im in enumerate(tiles):
        out.paste(im, ((k % cols) * tw, (k // cols) * th))
    return out


def multicam_monitor(ir: TimelineIR, start: float, end: float, n: int = 6, width: int = 300) -> tuple[Image.Image, list[float]]:
    """One row per video track, one column per moment: what every angle saw at the same instant."""
    F = ir.fps_float
    end = min(end, ir.duration_s)
    if end <= start:
        raise ValueError("trecho vazio: confira start e end")
    ts = [start + (k + 0.5) * (end - start) / n for k in range(n)]
    height = int(width * 9 / 16)
    clips = [c for c in ir.video_clips() if c.path and c.kind == "video"]
    rows = []
    for tr in sorted({c.track_index for c in clips}):
        mine = [c for c in clips if c.track_index == tr]
        if not any(c.tl_in_f / F < end and c.tl_out_f / F > start for c in mine):
            continue
        row = []
        for t in ts:
            c = next((x for x in mine if x.tl_in_f <= t * F < x.tl_out_f), None)
            tile = Image.new("RGB", (width, height), (8, 8, 8))
            if c:
                im = grab(c.path, c.src_in_s + (t - c.tl_in_f / F) * c.speed, width, int(c.rotation_deg))
                im.thumbnail((width, height))
                tile.paste(im, ((width - im.width) // 2, (height - im.height) // 2))
            _label(tile, [f"V{tr} {c.name[:24] if c else 'sem imagem'}", f"{t:.1f}s"], _font(12))
            row.append(tile)
        rows.append(row)
    if not rows:
        raise ValueError("nenhum ângulo cobre esse trecho")
    out = Image.new("RGB", (width * n, height * len(rows)))
    for y, row in enumerate(rows):
        for x, im in enumerate(row):
            out.paste(im, (x * width, y * height))
    return out, [round(t, 2) for t in ts]


def cut_edge_strip(ir: TimelineIR, max_shots: int = 16) -> Image.Image:
    """Render a 3-frame Cut-Edge Strip (IN · MID · OUT) per active shot so every edit boundary can be inspected visually.

    Shows the OUT frame of shot N directly beside the IN frame of shot N+1 across rows — catches
    head-raising, camera whips, closed eyes, and jarring motion clashes before importing to Premiere.
    """
    F = ir.fps_float
    portrait = ir.height > ir.width
    tw = 180 if portrait else 240
    items = sorted((c for c in ir.video_clips() if c.enabled), key=lambda c: (c.tl_in_f, c.track_index))[:max_shots]
    if not items:
        return Image.new("RGB", (420, 120), (20, 20, 20))

    rows_imgs: list[Image.Image] = []
    target_h = int(tw * ir.height / max(ir.width, 1))
    font = _font(11)

    for idx, c in enumerate(items, 1):
        span = max(0.05, c.src_out_s - c.src_in_s)
        eps = min(0.08, span * 0.1)
        trio_ts = [
            ("IN", c.src_in_s + eps),
            ("MID", (c.src_in_s + c.src_out_s) / 2.0),
            ("OUT", max(c.src_in_s + eps, c.src_out_s - eps)),
        ]
        strip = Image.new("RGB", (tw * 3 + 12, target_h + 24), (16, 18, 22))
        dr = ImageDraw.Draw(strip)
        meta_bits = " ".join(
            str(c.meta[k]) for k in ("shot_scale", "camera_motion") if c.meta.get(k)
        )
        hdr = f"#{idx} V{c.track_index} {c.tl_in_f / F:.2f}s ({c.duration_f / F:.2f}s) · {c.name[:24]}" + (f" [{meta_bits}]" if meta_bits else "")
        dr.text((6, 4), hdr, fill=(245, 220, 90), font=font)
        for k, (tag, t) in enumerate(trio_ts):
            try:
                if c.kind == "still":
                    im = Image.open(config.local_path(c.path)).convert("RGB")
                else:
                    im = grab(c.path, t, 480, int(c.rotation_deg))
                im = im.resize((tw, target_h), Image.Resampling.LANCZOS)
            except Exception:
                im = Image.new("RGB", (tw, target_h), (40, 20, 20))
            _label(im, [f"{tag} {t:.2f}s"], font)
            strip.paste(im, (4 + k * (tw + 2), 20))
        # Red divider bar at bottom marking the cut edge into the next shot
        dr.line([(0, target_h + 23), (tw * 3 + 12, target_h + 23)], fill=(210, 60, 60), width=2)
        rows_imgs.append(strip)

    cols = 2 if len(rows_imgs) > 4 else 1
    rw, rh = rows_imgs[0].size
    nrows = math.ceil(len(rows_imgs) / cols)
    out = Image.new("RGB", (cols * rw, nrows * rh), (12, 12, 14))
    for i, r_im in enumerate(rows_imgs):
        out.paste(r_im, ((i % cols) * rw, (i // cols) * rh))
    return out
