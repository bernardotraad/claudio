"""claudio.media.probe — typed ffprobe metadata, timecode clock, rotation, color/log detection, and proxy discovery."""
from __future__ import annotations

import json
import math
import os
import re
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from pydantic import BaseModel, Field

from claudio import config
from claudio.media.fingerprint import content_id


# ───────────────────────────── Timecode & Clock ─────────────────────────────

def tc_to_frames(tc: str, fps_int: int, drop: bool) -> int:
    h, m, s, f = [int(x) for x in re.split(r"[:;.]", tc)]
    if not drop:
        return ((h * 60 + m) * 60 + s) * fps_int + f
    d = 2 if fps_int == 30 else 4
    tm = h * 60 + m
    return ((h * 3600 + m * 60 + s) * fps_int + f) - d * (tm - tm // 10)


def frames_to_tc(n: int, fps_int: int, drop: bool) -> str:
    if not drop:
        f = n % fps_int
        s = n // fps_int
        return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}:{f:02d}"
    d = 2 if fps_int == 30 else 4
    per10 = fps_int * 600 - d * 9
    per1 = fps_int * 60 - d
    q, r = divmod(n, per10)
    n += d * 9 * q + (d * ((r - d) // per1) if r > d else 0)
    f = n % fps_int
    s = n // fps_int
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d};{f:02d}"


class Clock:
    """Exact seconds <-> frames <-> source timecode converter using Fraction fps."""

    def __init__(self, fps: str | Fraction | float, start_tc: str | None = None):
        self.fps = Fraction(fps) if not isinstance(fps, Fraction) else fps
        self.fps_int = round(float(self.fps))
        self.ntsc = self.fps.denominator == 1001
        self.drop = ";" in (start_tc or "")
        self.start = tc_to_frames(start_tc, self.fps_int, self.drop) if start_tc else 0

    def frame(self, sec: float, mode: str = "round") -> int:
        x = sec * float(self.fps)
        if mode == "floor":
            return int(math.floor(x + 1e-6))
        if mode == "ceil":
            return int(math.ceil(x - 1e-6))
        return int(round(x))

    def sec(self, frame: int) -> float:
        return frame / float(self.fps)

    def tc(self, frame: int) -> str:
        return frames_to_tc(self.start + frame, self.fps_int, self.drop)

    def stamp(self, sec: float) -> str:
        return f"{self.tc(self.frame(sec, 'floor'))}  {sec:7.2f}s"


# ───────────────────────────── MediaInfo Model ─────────────────────────────

class ColorProfile(BaseModel):
    camera: str | None = None
    profile: str = "Rec.709"
    log: bool = False
    source: str = "metadata"
    confidence: str = "média"
    pix_fmt: str | None = None
    transfer_tag: str | None = None
    primaries_tag: str | None = None
    note: str = ""
    stats: dict[str, float] = Field(default_factory=dict)


class MediaInfo(BaseModel):
    clip_id: str
    path: str
    nle_path: str
    name: str
    size_bytes: int
    mtime_ns: int
    duration: float = 0.0
    has_video: bool = False
    is_still: bool = False
    fps: str | None = None            # Rational string e.g. "24000/1001"
    fps_float: float | None = None
    frames: int = 0
    width: int = 0                    # Displayed width after container rotation
    height: int = 0                   # Displayed height after container rotation
    raw_width: int = 0                # Encoded stream width before container rotation
    raw_height: int = 0               # Encoded stream height before container rotation
    codec: str | None = None
    pix_fmt: str | None = None
    rotation: int = 0                 # Container metadata rotation (degrees)
    user_rotation: int = 0            # Manual override (0, 90, 180, 270)
    vfr: bool = False
    start_tc: str | None = None
    creation_time: str | None = None
    audio_streams: int = 0
    audio_channels: int = 0
    audio_rate: int | None = None
    color: ColorProfile | None = None

    @property
    def fps_fraction(self) -> Fraction:
        return Fraction(self.fps or "30/1")

    @property
    def oriented_size(self) -> tuple[int, int]:
        """Displayed (width, height) after both container rotation and user_rotation."""
        w, h = self.width, self.height
        if abs(self.user_rotation) % 180 == 90:
            return h, w
        return w, h

    def clock(self) -> Clock:
        return Clock(self.fps_fraction, self.start_tc)


# ───────────────────────────── Probing ─────────────────────────────

_CAM_PATTERNS = [
    (rb'<Device manufacturer="([^"]+)" modelName="([^"]+)"', lambda m: f"{m.group(1).decode()} {m.group(2).decode()}"),
    (rb"(Canon EOS [A-Z0-9][A-Z0-9 ]{0,12})", lambda m: m.group(1).decode().strip()),
    (rb"(Canon EOS C[0-9]{2,3})", lambda m: m.group(1).decode()),
    (rb"(Blackmagic [A-Za-z0-9 ]{3,30}Camera[A-Za-z0-9 ]{0,12})", lambda m: m.group(1).decode().strip()),
    (rb"(DJI [A-Za-z0-9 ]{2,20})", lambda m: m.group(1).decode().strip()),
    (rb"(GoPro ?[A-Za-z0-9 ]{0,12})", lambda m: m.group(1).decode().strip()),
    (rb"(Panasonic|DC-[A-Z]{1,3}[0-9]{1,4}[A-Z]?)", lambda m: m.group(1).decode()),
    (rb"(NIKON Z ?[0-9a-z]{1,4}|NIKON [A-Z0-9]{2,6})", lambda m: m.group(1).decode()),
    (rb"(FUJIFILM [A-Z0-9-]{2,10})", lambda m: m.group(1).decode()),
]

LOG_BY_BRAND = {
    "sony": "S-Log3 (ou S-Log2)",
    "canon": "C-Log3 (ou C-Log)",
    "blackmagic": "Blackmagic Film / Gen 5",
    "panasonic": "V-Log",
    "nikon": "N-Log",
    "fujifilm": "F-Log",
    "dji": "D-Log",
    "apple": "Apple Log",
    "gopro": "Protune flat",
}


def probe_still(path: str | Path, cid: str | None = None) -> MediaInfo:
    lp = config.local_path(path)
    st = os.stat(lp)
    with Image.open(lp) as im:
        w, h = im.size
    return MediaInfo(
        clip_id=cid or content_id(lp),
        path=lp,
        nle_path=config.nle_path(lp),
        name=os.path.basename(lp),
        size_bytes=st.st_size,
        mtime_ns=st.st_mtime_ns,
        duration=0.0,
        has_video=True,
        is_still=True,
        width=w,
        height=h,
        raw_width=w,
        raw_height=h,
    )


def probe_media(path: str | Path, cid: str | None = None) -> MediaInfo:
    """Probe any video, audio, or still file into a validated MediaInfo."""
    lp = config.local_path(path)
    if not os.path.isfile(lp):
        raise FileNotFoundError(lp)
    ext = os.path.splitext(lp)[1].lower()
    if ext in config.STILL_EXT:
        return probe_still(lp, cid=cid)

    st = os.stat(lp)
    j = json.loads(
        config.run_cmd(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", lp]).stdout
    )
    streams = j.get("streams", [])
    fmt = j.get("format", {})
    v = next((s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    tags = [fmt.get("tags", {})] + [s.get("tags", {}) for s in streams]

    start_tc = next((t[k] for t in tags for k in t if k.lower() == "timecode"), None)
    creation_time = next((t[k] for t in tags for k in t if k.lower() == "creation_time"), None)

    info_kw: dict[str, Any] = {
        "clip_id": cid or content_id(lp),
        "path": lp,
        "nle_path": config.nle_path(lp),
        "name": os.path.basename(lp),
        "size_bytes": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "duration": float(fmt.get("duration") or 0.0),
        "has_video": bool(v),
        "start_tc": start_tc,
        "creation_time": creation_time,
        "audio_streams": len(auds),
        "audio_channels": sum(int(a.get("channels", 0)) for a in auds),
        "audio_rate": int(auds[0]["sample_rate"]) if auds and auds[0].get("sample_rate") else None,
    }

    if v:
        fr = v.get("r_frame_rate") or v.get("avg_frame_rate")
        afr = v.get("avg_frame_rate")
        fps = Fraction(fr) if fr and fr != "0/0" else Fraction(afr or "30/1")
        if afr and afr != "0/0" and abs(float(Fraction(afr)) - float(fps)) > 0.5:
            fps = Fraction(afr)  # VFR phone footage
        fps = fps.limit_denominator(1001)
        rot = 0
        for sd in v.get("side_data_list", []):
            if "rotation" in sd:
                rot = int(sd["rotation"])
        rot = int(v.get("tags", {}).get("rotate", rot))
        raw_w, raw_h = int(v["width"]), int(v["height"])
        w, h = (raw_h, raw_w) if abs(rot) % 180 == 90 else (raw_w, raw_h)
        dur = float(v["duration"]) if v.get("duration") else info_kw["duration"]
        info_kw.update(
            fps=f"{fps.numerator}/{fps.denominator}",
            fps_float=round(float(fps), 3),
            width=w,
            height=h,
            raw_width=raw_w,
            raw_height=raw_h,
            codec=v.get("codec_name"),
            pix_fmt=v.get("pix_fmt"),
            rotation=rot,
            vfr=bool(afr and v.get("r_frame_rate") and afr != v.get("r_frame_rate")),
            duration=dur,
            frames=int(round(dur * float(fps))),
        )
    return MediaInfo(**info_kw)


def detect_camera(path: str | Path) -> str | None:
    lp = config.local_path(path)
    tags: dict[str, str] = {}
    try:
        j = json.loads(
            config.run_cmd(
                ["ffprobe", "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", lp]
            ).stdout
        )
        for t in [j.get("format", {}).get("tags", {})] + [s.get("tags", {}) for s in j.get("streams", [])]:
            for k, v in t.items():
                tags[k.lower()] = str(v)
    except Exception:
        pass
    for k in ("com.apple.quicktime.model", "model", "com.android.model"):
        if tags.get(k, "").strip():
            mk = tags.get("com.apple.quicktime.make") or tags.get("make") or ""
            return f"{mk} {tags[k]}".strip()
    try:
        sz = os.path.getsize(lp)
        with open(lp, "rb") as fh:
            b = fh.read(4_000_000)
            if sz > 8_000_000:
                fh.seek(sz - 4_000_000)
                b += fh.read()
        for pat, fmt in _CAM_PATTERNS:
            m = re.search(pat, b)
            if m:
                return fmt(m)
    except OSError:
        pass
    return None


def detect_color_profile(info: MediaInfo, sample_frames: list[Image.Image] | None = None) -> ColorProfile:
    """Identify log vs Rec.709 / HDR so flat log footage is never treated as a defect."""
    lp = info.path
    cam = detect_camera(lp)
    transfer_tag = primaries_tag = None
    try:
        j = json.loads(
            config.run_cmd([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=color_transfer,color_primaries,color_space,pix_fmt",
                "-of", "json", lp,
            ]).stdout
        )["streams"][0]
        transfer_tag = j.get("color_transfer")
        primaries_tag = j.get("color_primaries")
    except Exception:
        pass

    profile_name: str | None = None
    source = "metadata"
    confidence = "alta"

    try:
        with open(lp, "rb") as fh:
            head = fh.read(4_000_000)
        g = re.search(rb'CaptureGammaEquation value="([^"]+)"', head)
        if g:
            profile_name = g.group(1).decode("utf-8", "replace")
    except OSError:
        pass

    if not profile_name:
        if transfer_tag == "arib-std-b67":
            profile_name = "HLG (HDR)"
        elif transfer_tag == "smpte2084":
            profile_name = "PQ / HDR10"

    stats: dict[str, float] = {}
    if sample_frames:
        a = np.concatenate([np.asarray(im.convert("RGB"), np.float32).reshape(-1, 3) / 255.0 for im in sample_frames])
        Y = a @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        mx, mn = a.max(1), a.min(1)
        S = np.where(mx > 0.05, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
        stats = {
            "black_floor": round(float(np.percentile(Y, 0.5)), 3),
            "p2": round(float(np.percentile(Y, 2.0)), 3),
            "white_p99_5": round(float(np.percentile(Y, 99.5)), 3),
            "saturation_p95": round(float(np.percentile(S, 95.0)), 3),
        }
        if not profile_name:
            source = "imagem"
            if stats["white_p99_5"] - stats["black_floor"] < 0.12:
                profile_name, confidence = "indefinido (imagem quase uniforme)", "baixa"
            else:
                hard = stats["p2"] - stats["black_floor"] < 0.02
                brand = next((k for k in LOG_BY_BRAND if cam and k in cam.lower()), None)
                flavour = LOG_BY_BRAND.get(brand, "log")
                if stats["black_floor"] >= 0.075 and hard and stats["saturation_p95"] < 0.5:
                    confidence = "alta" if stats["black_floor"] >= 0.09 and stats["saturation_p95"] < 0.42 else "média"
                    profile_name = f"provável {flavour}"
                elif stats["black_floor"] >= 0.06 and stats["saturation_p95"] < 0.45:
                    profile_name, confidence = "possível log (ou imagem lavada)", "baixa"
                else:
                    profile_name, confidence = "Rec.709 / perfil padrão", "média"

    profile_name = profile_name or "Rec.709 / perfil padrão"
    is_log = "log" in profile_name.lower()
    note = (
        "imagem lavada/sem contraste é o esperado em log — não é defeito; a correção (LUT + cor) vem na edição"
        if is_log
        else "imagem já em espaço de exibição (Rec.709)"
    )
    return ColorProfile(
        camera=cam,
        profile=profile_name,
        log=is_log,
        source=source,
        confidence=confidence,
        pix_fmt=info.pix_fmt,
        transfer_tag=transfer_tag,
        primaries_tag=primaries_tag,
        note=note,
        stats=stats,
    )


def find_local_proxy(path: str | Path) -> str | None:
    """Find a conventional NLE proxy beside the original (<dir>/Proxies/<stem>_Proxy.*)."""
    lp = config.local_path(path)
    d, f = os.path.split(lp)
    stem = os.path.splitext(f)[0].lower()
    for sub in ("Proxies", "Proxy", "proxies"):
        pd = os.path.join(d, sub)
        if os.path.isdir(pd):
            for x in sorted(os.listdir(pd)):
                if os.path.splitext(x)[0].lower() in (f"{stem}_proxy", stem):
                    return os.path.join(pd, x)
    return None


def list_media_files(folder: str | Path, exts: set[str] | None = None) -> list[str]:
    """List original media files in a folder; if a camera folder only holds proxies, return those."""
    root = config.local_path(folder)
    wanted = exts or config.MEDIA_EXT
    orig, prox = [], []
    for dp, dn, fn in os.walk(root):
        dn[:] = sorted(
            x for x in dn
            if not x.startswith((".", "#", "_"))
            and (x.lower() not in config.PROXY_DIRS or x.lower() in config.PROXY_ONLY_DIRS)
        )
        for f in sorted(fn):
            if f.startswith("._"):
                continue
            if os.path.splitext(f)[1].lower() in wanted:
                p = os.path.join(dp, f)
                (prox if config.is_proxy(p) else orig).append(p)
    return orig or prox
