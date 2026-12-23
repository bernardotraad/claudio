"""claudio.motion.renderer — Playwright RGBA overlay renderer -> PNG-in-MOV (32-bit alpha) or ProRes 4444.

Zero external repository patching: builds HTML directly from src/claudio/motion/runtime/.
Supports frame deduplication (unchanged stage DOM links previous PNG), 4K sharp 2x rendering,
and 32-bit stsd alpha header patching so Premiere Pro reads PNG-in-MOV alpha natively.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from claudio import config
from claudio.motion import browser as browser_setup

RUNTIME_DIR = Path(__file__).parent / "runtime"
SIZES = {"16x9": (1920, 1080), "9x16": (1080, 1920), "1x1": (1080, 1080), "4x5": (1080, 1350)}


def craft_reference() -> str:
    return (RUNTIME_DIR / "craft.md").read_text(encoding="utf-8")


def parse_aspect(ar: str) -> tuple[int, int]:
    a = (ar or "9x16").replace(":", "x")
    if a in SIZES:
        return SIZES[a]
    m = re.match(r"^(\d+)x(\d+)$", a)
    if m:
        return int(m.group(1)), int(m.group(2))
    raise ValueError(f"aspect inválido: {ar}")


def build_html(program_js: str, out_dir: str | Path, fonts_css: str = "") -> Path:
    d = Path(config.local_path(str(out_dir)))
    d.mkdir(parents=True, exist_ok=True)
    tpl = (RUNTIME_DIR / "runtime.html").read_text(encoding="utf-8")
    kit = (RUNTIME_DIR / "kit.js").read_text(encoding="utf-8")
    html = (
        tpl.replace("/* CLAUDIO_FONTS_CSS */", fonts_css)
        .replace("/* CLAUDIO_KIT_JS */", kit)
        .replace("/* CLAUDIO_PROGRAM_JS */", program_js.strip())
    )
    out = d / "index.html"
    out.write_text(html, encoding="utf-8")
    return out


def mark_png_mov_alpha(mov_path: str | Path) -> int:
    """Patch QuickTime stsd PNG sample depth from 24 -> 32 bits so Premiere reads RGBA transparency."""
    changed = 0
    with open(mov_path, "r+b") as fh:
        data = fh.read()
        i = data.find(b"stsd")
        while i >= 0:
            count = struct.unpack(">I", data[i + 8 : i + 12])[0]
            e = i + 12
            for _ in range(count):
                if e + 8 > len(data):
                    break
                size, kind = struct.unpack(">I", data[e : e + 4])[0], data[e + 4 : e + 8]
                depth_at = e + 8 + 6 + 2 + 16 + 4 + 4 + 4 + 4 + 2 + 32
                if kind == b"png " and depth_at + 2 <= len(data) and data[depth_at : depth_at + 2] != b"\x00\x20":
                    fh.seek(depth_at)
                    fh.write(b"\x00\x20")
                    changed += 1
                e += size
            i = data.find(b"stsd", i + 4)
    return changed


def encode_png_mov(frames_dir: Path, fps: str, out: Path) -> Path:
    f = Fraction(str(fps)).limit_denominator(1001)
    tmp = frames_dir / "_overlay.mov"
    config.run_cmd([
        "ffmpeg", "-v", "error", "-y",
        "-framerate", f"{f.numerator}/{f.denominator}",
        "-i", str(frames_dir / "%06d.png"),
        "-c:v", "copy", "-f", "mov", str(tmp),
    ])
    mark_png_mov_alpha(tmp)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(tmp), str(out))
    return out


def encode_prores4444(frames_dir: Path, fps: str, out: Path) -> Path:
    f = Fraction(str(fps)).limit_denominator(1001)
    out.parent.mkdir(parents=True, exist_ok=True)
    config.run_cmd([
        "ffmpeg", "-v", "error", "-y",
        "-framerate", f"{f.numerator}/{f.denominator}",
        "-i", str(frames_dir / "%06d.png"),
        "-c:v", "prores_ks", "-profile:v", "4444",
        "-pix_fmt", "yuva444p10le", "-alpha_bits", "16", "-vendor", "apl0",
        str(out),
    ])
    return out


def render_frames_playwright(
    html_path: Path,
    ar: str,
    fps: str,
    start: float,
    end: float,
    frames_dir: Path,
    *,
    workers: int = 3,
    scale: int = 1,
    progress: Callable[[float], None] = lambda *_: None,
) -> int:
    launch = browser_setup.launch_options()
    from playwright.sync_api import sync_playwright  # type: ignore

    W, H = parse_aspect(ar)
    fps_f = float(Fraction(str(fps)))
    n = max(1, int(round((end - start) * fps_f)))
    frames_dir.mkdir(parents=True, exist_ok=True)
    step = -(-n // max(workers, 1))
    parts = [list(range(k, min(n, k + step))) for k in range(0, n, step)]
    done = [0]

    def work(idxs: list[int]) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch)
            page = browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=scale)
            errs: list[str] = []
            page.on("pageerror", lambda e: errs.append(str(e)))
            uri = pathlib.Path(os.path.abspath(html_path)).as_uri() + f"?ar={ar.replace(':', 'x')}"
            page.goto(uri)
            try:
                page.wait_for_function("window.ready===true", timeout=45000)
            except Exception as exc:
                browser.close()
                raise RuntimeError(f"Overlay não ficou pronto ({'; '.join(errs[:3])}): {exc}") from exc
            stage = page.locator("#stage")
            prev_sig: str | None = None
            prev_png: Path | None = None
            for i in idxs:
                t = start + i / fps_f
                sig = page.evaluate(f'(window.seek({t:.6f}), document.getElementById("stage").innerHTML)')
                png = frames_dir / f"{i:06d}.png"
                if sig == prev_sig and prev_png:
                    try:
                        os.link(prev_png, png)
                    except OSError:
                        shutil.copyfile(prev_png, png)
                else:
                    stage.screenshot(path=str(png), omit_background=True, animations="disabled")
                    prev_sig, prev_png = sig, png
                done[0] += 1
                if done[0] % 15 == 0:
                    progress(done[0] / n)
            browser.close()

    with ThreadPoolExecutor(max_workers=min(workers, len(parts))) as ex:
        list(ex.map(work, [p for p in parts if p]))
    return n


def render_overlay(
    program_js: str,
    name: str,
    out_dir: str | Path,
    *,
    ar: str = "9x16",
    fps: str = "24000/1001",
    duration: float | None = None,
    codec: str = "png",
    scale: int = 1,
    fonts_css: str = "",
    progress: Callable[[float], None] = lambda *_: None,
) -> dict[str, Any]:
    """Build and render a deterministic JS overlay to transparent .mov (PNG-in-MOV or ProRes 4444)."""
    out_p = Path(config.local_path(str(out_dir)))
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "overlay"
    html = build_html(program_js, out_p / "_src" / safe, fonts_css=fonts_css)

    dur = duration
    if dur is None:
        m = re.search(r"const\s+DUR\s*=\s*([0-9.]+)", program_js)
        if not m:
            raise ValueError("program_js precisa definir `const DUR = <segundos>;` ou passar `duration`")
        dur = float(m.group(1))

    frames_dir = config.cache_root() / "overlay_frames" / f"{safe}-{os.getpid()}-{int(time.time() * 1000)}"
    try:
        n_frames = render_frames_playwright(html, ar, fps, 0.0, dur, frames_dir, scale=scale, progress=progress)
        mov = out_p / f"{safe}.mov"
        if codec == "prores":
            encode_prores4444(frames_dir, fps, mov)
            alpha_label = "ProRes 4444 (yuva444p10le)"
        else:
            encode_png_mov(frames_dir, fps, mov)
            alpha_label = "PNG in MOV (RGBA 32-bit alpha)"
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)

    W, H = parse_aspect(ar)
    return {
        "path": str(mov),
        "nle_path": config.nle_path(mov),
        "html": config.nle_path(html),
        "frames": n_frames,
        "duration_s": round(dur, 3),
        "size": f"{W * scale}x{H * scale}",
        "fps": fps,
        "alpha": alpha_label,
    }
