"""claudio.timeline.validate — pre-flight structural validator for TimelineIR.

Runs BEFORE writing FCP7 XML or executing a UXP transaction, catching basic bugs that
used to silently break edits in v1 (overlaps, flash frames, out-of-bounds source media,
missing rotation on V2+ b-roll, unscaled high-res stills, invalid speed/links).
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from claudio.timeline.ir import TimelineIR, resolve_transform


class ValidationIssue(BaseModel):
    severity: Literal["error", "warning"]
    code: str
    message: str
    clip_id: str | None = None
    track: str | None = None
    at_frame: int | None = None


class ValidationReport(BaseModel):
    ok: bool
    issues: list[ValidationIssue] = Field(default_factory=list)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]


def prepare_and_validate(ir: TimelineIR, auto_fix: bool = True) -> tuple[TimelineIR, ValidationReport]:
    """Optionally auto-resolve missing transforms (stills, rotated b-roll) and validate every invariant."""
    clips = list(ir.clips)
    issues: list[ValidationIssue] = []

    if auto_fix:
        fixed = []
        for c in clips:
            if c.kind in ("video", "still") and c.src_width > 0 and c.src_height > 0:
                tf = c.transform
                if tf is None:
                    tf = resolve_transform(
                        ow=c.src_width,
                        oh=c.src_height,
                        raw_w=c.raw_width or c.src_width,
                        raw_h=c.raw_height or c.src_height,
                        seq_w=ir.width,
                        seq_h=ir.height,
                        rotation_deg=c.rotation_deg,
                        fit_mode=c.fit_mode,
                        reframe=c.reframe,
                    )
                    c = c.model_copy(update={"transform": tf})
                elif c.rotation_deg and abs(tf.rotation_deg - c.rotation_deg) > 1e-3:
                    c = c.model_copy(update={"transform": tf.model_copy(update={"rotation_deg": c.rotation_deg})})
            fixed.append(c)
        clips = fixed

    out_ir = ir.model_copy(update={"clips": clips})

    seen_ids: set[str] = set()
    by_track: dict[tuple[str, int], list] = {}
    F = out_ir.fps_float

    for c in out_ir.clips:
        tlabel = f"{'A' if c.kind == 'audio' else 'V'}{c.track_index}"
        if c.id in seen_ids:
            issues.append(ValidationIssue(severity="error", code="duplicate_id", message=f"ID duplicado: {c.id}", clip_id=c.id, track=tlabel))
        seen_ids.add(c.id)

        if c.tl_in_f < 0 or c.tl_out_f <= c.tl_in_f:
            issues.append(ValidationIssue(
                severity="error", code="invalid_range",
                message=f"Clipe {c.name} com range inválido [{c.tl_in_f}, {c.tl_out_f})",
                clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
            ))

        if c.speed <= 0:
            issues.append(ValidationIssue(
                severity="error", code="invalid_speed",
                message=f"Velocidade inválida ({c.speed}) em {c.name}",
                clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
            ))

        if c.kind != "still":
            if c.src_in_s < -1e-4 or c.src_out_s < c.src_in_s:
                issues.append(ValidationIssue(
                    severity="error", code="invalid_source_range",
                    message=f"Fonte inválida em {c.name}: {c.src_in_s:.3f}s–{c.src_out_s:.3f}s",
                    clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
                ))
            if c.src_duration_s and c.src_out_s > c.src_duration_s + (1.5 / F):
                issues.append(ValidationIssue(
                    severity="error", code="past_media_end",
                    message=f"{c.name}: saída {c.src_out_s:.2f}s ultrapassa duração da mídia ({c.src_duration_s:.2f}s)",
                    clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
                ))
        else:
            # Stills with much larger resolution than sequence MUST carry a scale transform
            if c.src_width > ir.width * 1.1 or c.src_height > ir.height * 1.1:
                if c.transform is None or abs(c.transform.scale_pct - 100.0) < 0.1 and c.fit_mode != "native":
                    issues.append(ValidationIssue(
                        severity="error", code="unscaled_still",
                        message=f"Foto {c.name} ({c.src_width}x{c.src_height}) sem escala para sequência {ir.width}x{ir.height}",
                        clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
                    ))

        if c.kind in ("video", "still") and 0 < c.duration_f <= 3:
            issues.append(ValidationIssue(
                severity="warning", code="flash_frame",
                message=f"Flash frame em {tlabel} ({c.name}): {c.duration_f} frame(s)",
                clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
            ))

        if c.rotation_deg and (c.transform is None or abs(c.transform.rotation_deg - c.rotation_deg) > 1e-3):
            issues.append(ValidationIssue(
                severity="error", code="dropped_rotation",
                message=f"Clipe {c.name} em {tlabel} tem rotação {c.rotation_deg}° mas Transform não a aplica",
                clip_id=c.id, track=tlabel, at_frame=c.tl_in_f,
            ))

        tkey = ("audio" if c.kind == "audio" else "video", c.track_index)
        by_track.setdefault(tkey, []).append(c)

    # Check overlaps per track
    for (tkind, tidx), items in by_track.items():
        tlabel = f"{'A' if tkind == 'audio' else 'V'}{tidx}"
        items.sort(key=lambda x: x.tl_in_f)
        for a, b in zip(items, items[1:]):
            if b.tl_in_f < a.tl_out_f:
                issues.append(ValidationIssue(
                    severity="error", code="overlap",
                    message=f"Sobreposição em {tlabel}: {a.name} (fim {a.tl_out_f}) / {b.name} (início {b.tl_in_f})",
                    clip_id=b.id, track=tlabel, at_frame=b.tl_in_f,
                ))

    report = ValidationReport(ok=not any(i.severity == "error" for i in issues), issues=issues)
    return out_ir, report
