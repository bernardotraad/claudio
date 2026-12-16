"""claudio.motion.captions_render — high-level caption pipeline (timeline words -> SRT / overlay MOV / previews)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from claudio import config
from claudio.dsp import captions as cap_dsp
from claudio.media.store import JobStore
from claudio.motion.renderer import render_overlay
from claudio.timeline.ir import TimelineIR
from claudio.timeline.prproj import write_srt


def timeline_words(ir: TimelineIR, store: JobStore, dialogue_track: int = 1) -> list[dict[str, Any]]:
    """Collect spoken words across A1 dialogue clips shifted to the sequence clock."""
    F = ir.fps_float
    words: list[dict[str, Any]] = []
    for c in sorted((x for x in ir.audio_clips() if x.track_index == dialogue_track and x.enabled), key=lambda x: x.tl_in_f):
        rec = store.get_clip(c.clip_id) if c.clip_id else store.get_clip_by_path(c.path)
        if not rec:
            continue
        tl_in_s = c.tl_in_f / F
        for w in store.get_words(rec["clip_id"], start=c.src_in_s, end=c.src_out_s):
            mid = (w["s"] + w["e"]) / 2.0
            if c.src_in_s <= mid <= c.src_out_s:
                words.append({
                    "w": w["w"],
                    "s": round(tl_in_s + (w["s"] - c.src_in_s), 3),
                    "e": round(tl_in_s + (w["e"] - c.src_in_s), 3),
                    "p": w.get("p", 1.0),
                    "clip": c.name,
                })
    return cap_dsp.amounts_at_once(cap_dsp.clean_for_reading(words))


def parse_srt(srt_path: str | Path) -> list[dict[str, Any]]:
    txt = Path(config.local_path(str(srt_path))).read_text(encoding="utf-8-sig")
    cues: list[dict[str, Any]] = []
    for block in re.split(r"\r?\n\s*\r?\n", txt.strip()):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if len(lines) < 2:
            continue
        ts_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
        if ts_idx < 0:
            continue
        m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", lines[ts_idx])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = [int(x) for x in m.groups()]
        s = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
        e = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
        text = "\n".join(lines[ts_idx + 1 :])
        cues.append({"s": round(s, 3), "e": round(e, 3), "text": text})
    return cues


def make_srt_from_ir(
    ir: TimelineIR,
    store: JobStore,
    out_srt: str | Path,
    *,
    style: str = "social",
    look: dict[str, Any] | None = None,
    fix: dict[str, str] | None = None,
) -> dict[str, Any]:
    words = timeline_words(ir, store)
    if fix:
        for w in words:
            for k, v in fix.items():
                if w["w"].lower() == k.lower():
                    w["w"] = v
        store.add_vocabulary(list(fix.values()))
    vertical = ir.height > ir.width
    max_chars, lines = cap_dsp.limits(style=style, vertical=vertical, look=look)
    cuts = sorted({c.tl_in_f / ir.fps_float for c in ir.video_clips() if c.track_index == 1 and c.tl_in_f > 0})
    cues = cap_dsp.build_cues(words, max_chars=max_chars, lines=lines, fps=ir.fps, cuts=cuts, duration=ir.duration_s)
    p = write_srt(cues, out_srt)
    return {"srt": config.nle_path(p), "cues": len(cues), "style": style, "sample": cues[:4]}


def render_caption_overlay(
    ir: TimelineIR,
    out_dir: str | Path,
    *,
    cues: list[dict[str, Any]],
    words: list[dict[str, Any]] | None = None,
    style: str = "social",
    accent: str = "#4ea1ff",
    position: str = "bottom",
    look: dict[str, Any] | None = None,
    codec: str = "png",
) -> dict[str, Any]:
    """Render styled captions to a transparent MOV matching the sequence resolution (4K drawn at 2x)."""
    scale = 2 if max(ir.width, ir.height) >= 3000 else 1
    ar = f"{ir.width // scale}x{ir.height // scale}"
    dur = max(ir.duration_s, max((c["e"] for c in cues), default=1.0))

    # Build word indices for SRT cues that don't have word_start/word_end
    ws = list(words or [])
    norm_cues = []
    for c in cues:
        if "word_start" in c and "word_end" in c and ws:
            norm_cues.append(c)
        else:
            toks = c["text"].split()
            w0 = len(ws)
            step = (c["e"] - c["s"]) / max(len(toks), 1)
            for i, tok in enumerate(toks):
                ws.append({"w": tok, "s": round(c["s"] + i * step, 3), "e": round(c["s"] + (i + 1) * step, 3)})
            norm_cues.append({**c, "word_start": w0, "word_end": max(w0, len(ws) - 1)})

    program_js = (
        f"const DUR = {dur:.3f};\n"
        f"const WORDS = {json.dumps(ws, ensure_ascii=False)};\n"
        f"const CUES = {json.dumps(norm_cues, ensure_ascii=False)};\n"
        f"const OPTS = {json.dumps({'style': style, 'accent': accent, 'position': position, 'look': look}, ensure_ascii=False)};\n"
        "const seekCap = Captions(stage, WORDS, CUES, OPTS);\n"
        "function seek(t) { seekCap(t); }\n"
    )
    safe_seq = re.sub(r"[^A-Za-z0-9_.-]+", "_", ir.name).strip("_") or "seq"
    return render_overlay(
        program_js,
        name=f"legendas_{safe_seq}_{style}",
        out_dir=out_dir,
        ar=ar,
        fps=ir.fps,
        duration=dur,
        codec=codec,
        scale=scale,
    )


CAPTION_STYLES = ("social", "bold", "clean", "karaoke", "box", "minimal")


def _hex_rgb(h: str) -> tuple[int, int, int]:
    s = h.lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def caption_style_preview(
    sample_text: str = "Você sabe quanto já gastou?",
    *,
    accent: str = "#4ea1ff",
    styles: tuple[str, ...] | list[str] = CAPTION_STYLES,
    look: dict[str, Any] | None = None,
    bg_image: Any | None = None,
) -> Any:
    """Render a side-by-side contact sheet of all caption styles so the editor picks by looking."""
    from PIL import Image, ImageDraw
    from claudio.media.visual import _font

    all_styles = list(styles) + (["marca"] if look else [])
    tw, th = 360, 220
    cols = min(3, len(all_styles))
    rows = -(-len(all_styles) // cols)
    sheet = Image.new("RGB", (cols * tw, rows * th), (18, 20, 26))
    acc_rgb = _hex_rgb(accent)

    for idx, st in enumerate(all_styles):
        if bg_image is not None:
            tile = bg_image.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
        else:
            tile = Image.new("RGB", (tw, th), (28, 34, 46))
        dr = ImageDraw.Draw(tile, "RGBA")
        # Subtle dark bottom gradient band for readability
        dr.rectangle([0, th - 105, tw, th], fill=(0, 0, 0, 120))
        # Style header pill
        dr.rectangle([10, 10, 130, 34], fill=(0, 0, 0, 185))
        dr.text((18, 15), st.upper(), fill=(255, 220, 90), font=_font(13))

        txt = sample_text.upper() if st == "bold" else sample_text
        words = txt.split()
        fnt = _font(22 if st == "bold" else 16 if st == "minimal" else 19)
        bb = dr.textbbox((0, 0), txt, font=fnt)
        w_txt, h_txt = bb[2] - bb[0], bb[3] - bb[1]
        cx, cy = tw // 2, th - 58
        x0, y0 = cx - w_txt // 2, cy - h_txt // 2

        if st == "social":
            dr.rounded_rectangle([x0 - 14, y0 - 8, x0 + w_txt + 14, y0 + h_txt + 8], radius=10, fill=(5, 8, 23, 170))
        elif st == "box":
            dr.rounded_rectangle([x0 - 16, y0 - 8, x0 + w_txt + 16, y0 + h_txt + 8], radius=8, fill=(*acc_rgb, 245))
        elif st == "minimal":
            dr.rounded_rectangle([x0 - 12, y0 - 6, x0 + w_txt + 12, y0 + h_txt + 6], radius=4, fill=(0, 0, 0, 165))
        elif st == "marca" and look:
            bg_c = _hex_rgb(str(look.get("bg") or "#0B1220"))
            dr.rounded_rectangle([x0 - 14, y0 - 8, x0 + w_txt + 14, y0 + h_txt + 8], radius=8, fill=(*bg_c, 255))

        # Draw words with highlight on middle word for social/bold/karaoke
        cur_x = x0
        hi_idx = min(len(words) - 1, max(0, len(words) // 2))
        for wi, word in enumerate(words):
            piece = word + (" " if wi + 1 < len(words) else "")
            if st == "box":
                col = (17, 17, 17)
            elif st in ("social", "bold", "karaoke") and wi == hi_idx:
                col = acc_rgb
            elif st == "karaoke" and wi > hi_idx:
                col = (145, 150, 160)
            elif st == "marca" and look:
                col = _hex_rgb(str(look.get("color") or "#FFFFFF"))
            else:
                col = (255, 255, 255)
            if st == "bold":
                for ox, oy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                    dr.text((cur_x + ox, y0 + oy), piece, fill=(0, 0, 0), font=fnt)
            dr.text((cur_x, y0), piece, fill=col, font=fnt)
            wb = dr.textbbox((0, 0), piece, font=fnt)
            cur_x += wb[2] - wb[0]

        dr.rectangle([0, 0, tw - 1, th - 1], outline=(55, 62, 76), width=1)
        sheet.paste(tile, ((idx % cols) * tw, (idx // cols) * th))
    return sheet
