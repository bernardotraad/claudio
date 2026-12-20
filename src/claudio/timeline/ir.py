"""claudio.timeline.ir — Canonical typed Timeline Intermediate Representation (IR).

Every editorial tool (montage, multicam, cleanup, stereo, sfx, recap, adopt) produces or
transforms a TimelineIR. A single validator and single NLE serializer (UXP or FCP7 XML)
consume it — eliminating v1's duplicated XML builders and silent frame/rotation/still bugs.
"""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Any, Literal

from pydantic import BaseModel, Field

from claudio.media.probe import MediaInfo


ASPECTS: dict[str, tuple[int, int]] = {
    "16:9": (16, 9),
    "9:16": (9, 16),
    "1:1": (1, 1),
    "4:5": (4, 5),
    "4:3": (4, 3),
}

DEFAULT_RESOLUTIONS: dict[str, tuple[int, int]] = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
    "4:3": (1440, 1080),
}


class RationalTime(BaseModel):
    """Exact frame count at a rational frame rate (e.g., 24000/1001, 30000/1001, 60000/1001)."""

    frames: int
    rate: str = "24000/1001"

    @property
    def rate_fraction(self) -> Fraction:
        return Fraction(self.rate)

    def to_seconds(self) -> float:
        return float(Fraction(self.frames) / self.rate_fraction)

    def rescaled_to(self, target_rate: str | Fraction) -> "RationalTime":
        tr = Fraction(target_rate) if not isinstance(target_rate, Fraction) else target_rate
        exact = Fraction(self.frames) * tr / self.rate_fraction
        return RationalTime(frames=int(round(float(exact))), rate=f"{tr.numerator}/{tr.denominator}")

    @classmethod
    def from_seconds(cls, seconds: float, rate: str | Fraction, mode: str = "round") -> "RationalTime":
        rf = Fraction(rate) if not isinstance(rate, Fraction) else rate
        x = seconds * float(rf)
        if mode == "floor":
            f = int(math.floor(x + 1e-6))
        elif mode == "ceil":
            f = int(math.ceil(x - 1e-6))
        else:
            f = int(round(x))
        return cls(frames=f, rate=f"{rf.numerator}/{rf.denominator}")


class Reframe(BaseModel):
    """Intuitive framing specification: subject center in normalized [0..1] oriented frame coordinates.

    Fixes v1's confusing crop-box coordinate: subject_x=0.5, subject_y=0.5 means the subject is
    centered; subject_x=0.25 centers the crop on a subject standing at 25% from the left edge.
    """

    subject_x: float = 0.5
    subject_y: float = 0.5
    zoom: float = 1.0


class Transform(BaseModel):
    """Resolved Premiere Basic Motion parameters."""

    scale_pct: float = 100.0
    center_x: float = 0.0        # Premiere FCP7 center.horiz = offset_seq_px / source_raw_width
    center_y: float = 0.0        # Premiere FCP7 center.vert  = offset_seq_px / source_raw_height
    rotation_deg: float = 0.0
    opacity_pct: float = 100.0


class AudioKeyframe(BaseModel):
    time_s: float                # Timeline seconds
    db: float


class AudioSettings(BaseModel):
    role: Literal["dialogue", "ambient", "music", "sfx", "mute"] = "dialogue"
    gain_db: float = 0.0
    layout: Literal["stereo", "dual_mono", "mono"] = "stereo"
    channel_override: int | None = None    # 1 = left into both, 2 = right into both
    keyframes: list[AudioKeyframe] = Field(default_factory=list)


class Marker(BaseModel):
    at_s: float
    name: str
    comment: str = ""
    color: Literal["green", "red", "yellow", "blue", "cyan", "purple", "orange"] = "green"


class Transition(BaseModel):
    kind: Literal["crossfade_3db", "cross_dissolve"] = "crossfade_3db"
    track_kind: Literal["video", "audio"] = "audio"
    track_index: int = 1                   # 1-based track index
    at_frame: int
    duration_frames: int = 2


class TimelineClip(BaseModel):
    id: str
    name: str
    path: str
    nle_path: str | None = None
    clip_id: str | None = None             # Content fingerprint from store
    kind: Literal["video", "audio", "still"] = "video"
    track_index: int = 1                   # 1-based track index (V1=1, V2=2... or A1=1...)
    tl_in_f: int                           # Timeline in frame (sequence rate)
    tl_out_f: int                          # Timeline out frame (sequence rate, exclusive)
    src_in_s: float = 0.0                  # Source in seconds (media clock)
    src_out_s: float = 0.0                 # Source out seconds (media clock)
    src_fps: str | None = None             # Clip's native rational fps (e.g. "60000/1001")
    src_duration_s: float | None = None    # Total source media duration
    src_width: int = 0                     # Oriented source width
    src_height: int = 0                    # Oriented source height
    raw_width: int = 0                     # Encoded file width (for Premiere Basic Motion center math)
    raw_height: int = 0                    # Encoded file height
    rotation_deg: float = 0.0              # Applied rotation (both V1 and V2+!)
    fit_mode: Literal["cover", "contain", "native"] = "cover"
    reframe: Reframe | None = None
    transform: Transform | None = None
    speed: float = 1.0                     # 1.0 = normal, 0.5 = 50% slowmo, 5.0 = 500% hyperlapse
    audio: AudioSettings = Field(default_factory=AudioSettings)
    audio_channels: int = 0
    audio_rate: int = 48000
    start_tc: str | None = None
    label_color: str | None = None         # Premiere label color (Cerulean, Mango, Forest...)
    linked_group: str | None = None        # Clips sharing linked_group are linked in the NLE
    enabled: bool = True
    markers: list[Marker] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)

    @property
    def duration_f(self) -> int:
        return self.tl_out_f - self.tl_in_f


class TimelineIR(BaseModel):
    """Canonical representation of an NLE sequence."""

    name: str = "Cláudio — montagem"
    fps: str = "24000/1001"
    width: int = 1080
    height: int = 1920
    start_tc: str = "01:00:00:00"
    drop_frame: bool = False
    clips: list[TimelineClip] = Field(default_factory=list)
    transitions: list[Transition] = Field(default_factory=list)
    markers: list[Marker] = Field(default_factory=list)
    bins: dict[str, list[str]] = Field(default_factory=dict)   # optional bin_name -> [path, ...]
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def fps_fraction(self) -> Fraction:
        return Fraction(self.fps)

    @property
    def fps_float(self) -> float:
        return float(self.fps_fraction)

    @property
    def duration_frames(self) -> int:
        return max((c.tl_out_f for c in self.clips), default=0)

    @property
    def duration_s(self) -> float:
        return round(self.duration_frames / self.fps_float, 4)

    def video_clips(self) -> list[TimelineClip]:
        return [c for c in self.clips if c.kind in ("video", "still")]

    def audio_clips(self) -> list[TimelineClip]:
        return [c for c in self.clips if c.kind == "audio"]


# ───────────────────────────── Motion & Crop Math ─────────────────────────────

def crop_box_from_subject(
    ow: int,
    oh: int,
    target_w: int,
    target_h: int,
    subject_x: float = 0.5,
    subject_y: float = 0.5,
    zoom: float = 1.0,
) -> tuple[float, float, float, float]:
    """Compute (cx, cy, cw, ch) in oriented source pixels keeping subject_x/y centered as closely as possible."""
    zoom = max(zoom, 0.1)
    if ow / oh > target_w / target_h:
        ch = oh / zoom
        cw = ch * target_w / target_h
    else:
        cw = ow / zoom
        ch = cw * target_h / target_w
    cw = min(cw, float(ow))
    ch = min(ch, float(oh))
    cx = min(max(subject_x * ow - cw / 2.0, 0.0), max(0.0, ow - cw))
    cy = min(max(subject_y * oh - ch / 2.0, 0.0), max(0.0, oh - ch))
    return cx, cy, cw, ch


def resolve_transform(
    *,
    ow: int,
    oh: int,
    raw_w: int,
    raw_h: int,
    seq_w: int,
    seq_h: int,
    rotation_deg: float = 0.0,
    fit_mode: str = "cover",
    reframe: Reframe | None = None,
    opacity_pct: float = 100.0,
) -> Transform:
    """Resolve Premiere Basic Motion (scale %, center in Premiere source-normalized units, rotation).

    Verified against Premiere Pro import/export (v1 test_fcp_center):
      horiz = dx_seq_pixels / raw_file_width
      vert  = dy_seq_pixels / raw_file_height
    Works identically for V1 clips, V2+ b-roll overlays, rotated clips, and high-res stills.
    """
    if ow <= 0 or oh <= 0:
        return Transform(rotation_deg=rotation_deg, opacity_pct=opacity_pct)
    rw = raw_w if raw_w > 0 else ow
    rh = raw_h if raw_h > 0 else oh
    rf = reframe or Reframe()

    if fit_mode == "native":
        scale = 100.0 * rf.zoom
        return Transform(scale_pct=round(scale, 2), center_x=0.0, center_y=0.0, rotation_deg=rotation_deg, opacity_pct=opacity_pct)

    if fit_mode == "contain":
        scale = min(seq_w / ow, seq_h / oh) * 100.0 * rf.zoom
        return Transform(scale_pct=round(scale, 2), center_x=0.0, center_y=0.0, rotation_deg=rotation_deg, opacity_pct=opacity_pct)

    # cover (default): fill sequence frame without black bars, centered on subject
    cx, cy, cw, ch = crop_box_from_subject(ow, oh, seq_w, seq_h, rf.subject_x, rf.subject_y, rf.zoom)
    scale = max(seq_w / cw, seq_h / ch) * 100.0
    dx = ((ow / 2.0) - (cx + cw / 2.0)) * scale / 100.0
    dy = ((oh / 2.0) - (cy + ch / 2.0)) * scale / 100.0
    return Transform(
        scale_pct=round(scale, 2),
        center_x=round(dx / rw, 5),
        center_y=round(dy / rh, 5),
        rotation_deg=rotation_deg,
        opacity_pct=opacity_pct,
    )


def populate_clip_from_media(
    clip: TimelineClip,
    info: MediaInfo,
    seq_w: int,
    seq_h: int,
    *,
    rotate_horizontal: bool = False,
) -> TimelineClip:
    """Fill missing technical fields and resolve Transform on a TimelineClip from MediaInfo.

    Native Premiere Pro rules:
    - Vertical camera clips (even if encoded 3840x2160 with MP4 rotation=90) are already displayed
      upright (2160x3840) by Premiere -> `rotation_deg = 0.0`, only scale (e.g. 50% for 4K -> 1080p).
    - Horizontal video clips (`ow > oh`) on a vertical sequence (`seq_h > seq_w`) when
      `rotate_horizontal=True` get `rotation_deg = 90.0` plus matching rotated scale
      (e.g. 50% for 4K 3840x2160 -> 1080x1920, 100% for 1080p 1920x1080 -> 1080x1920).
    - Still images (`kind == "still"`) are never auto-rotated.
    """
    ow, oh = info.oriented_size
    explicit_rot = clip.rotation_deg
    if explicit_rot:
        rot = float(explicit_rot)
    elif info.user_rotation:
        rot = float(info.user_rotation)
    elif rotate_horizontal and clip.kind == "video" and ow > oh and seq_h > seq_w:
        rot = 90.0
    else:
        rot = 0.0

    # If `rot` is an extra 90/270° rotation NOT already baked into `info.oriented_size` (via user_rotation),
    # swap effective dimensions so cover/contain scale fits the rotated frame (e.g. 4K horizontal -> 50%).
    eff_w, eff_h = ow, oh
    if abs(rot) % 180 == 90 and not (abs(info.user_rotation) % 180 == 90 and abs(rot - info.user_rotation) < 0.05):
        eff_w, eff_h = oh, ow

    tf = clip.transform
    if tf is None and clip.kind in ("video", "still") and eff_w > 0 and eff_h > 0:
        tf = resolve_transform(
            ow=eff_w,
            oh=eff_h,
            raw_w=info.raw_width or info.width,
            raw_h=info.raw_height or info.height,
            seq_w=seq_w,
            seq_h=seq_h,
            rotation_deg=rot,
            fit_mode=clip.fit_mode,
            reframe=clip.reframe,
        )
    elif tf is not None and rot and not tf.rotation_deg:
        tf = tf.model_copy(update={"rotation_deg": rot})

    return clip.model_copy(
        update={
            "clip_id": clip.clip_id or info.clip_id,
            "nle_path": clip.nle_path or info.nle_path,
            "src_fps": clip.src_fps or info.fps,
            "src_duration_s": clip.src_duration_s if clip.src_duration_s is not None else info.duration,
            "src_width": clip.src_width or ow,
            "src_height": clip.src_height or oh,
            "raw_width": clip.raw_width or info.raw_width or info.width,
            "raw_height": clip.raw_height or info.raw_height or info.height,
            "rotation_deg": rot,
            "audio_channels": clip.audio_channels or info.audio_channels,
            "audio_rate": clip.audio_rate or info.audio_rate or 48000,
            "start_tc": clip.start_tc or info.start_tc,
            "transform": tf,
        }
    )
