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


_OPPOSING_MOTION = {
    ("pan_l", "pan_r"),
    ("pan_r", "pan_l"),
    ("tilt_u", "tilt_d"),
    ("tilt_d", "tilt_u"),
}


def editorial_warnings(ir: TimelineIR) -> list[ValidationIssue]:
    """Deterministic craft-grammar review on the cut (shot-scale variety, motion flow, pacing, duplicates)."""
    issues: list[ValidationIssue] = []
    F = ir.fps_float
    pace = str((ir.metadata or {}).get("pace") or "medium").lower()
    spine = sorted((c for c in ir.video_clips() if c.enabled and c.track_index == 1), key=lambda x: x.tl_in_f)

    same_scale_run = 1
    for i, c in enumerate(spine):
        dur_s = c.duration_f / F
        if pace != "hype" and c.kind == "video" and 0.15 < dur_s < 0.9:
            issues.append(ValidationIssue(
                severity="warning",
                code="short_shot",
                message=f"Plano muito curto ({dur_s:.2f}s) em V1 ({c.name}) fora de ritmo hype — difícil de ler.",
                clip_id=c.id, track="V1", at_frame=c.tl_in_f,
            ))

        if i == 0:
            continue
        prev = spine[i - 1]
        # 1. Opposing camera motion clash (pan_l -> pan_r)
        m_prev = str(prev.meta.get("camera_motion") or prev.meta.get("camera") or "")
        m_cur = str(c.meta.get("camera_motion") or c.meta.get("camera") or "")
        if (m_prev, m_cur) in _OPPOSING_MOTION:
            issues.append(ValidationIssue(
                severity="warning",
                code="motion_clash",
                message=f"Choque de movimento entre {prev.name} ({m_prev}) e {c.name} ({m_cur}) — considere um plano estático/detalhe no meio.",
                clip_id=c.id, track="V1", at_frame=c.tl_in_f,
            ))

        # 2. Monotonous shot scale (3+ consecutive identical scales)
        s_prev = str(prev.meta.get("shot_scale") or "")
        s_cur = str(c.meta.get("shot_scale") or "")
        if s_cur and s_cur == s_prev:
            same_scale_run += 1
            if same_scale_run >= 3:
                issues.append(ValidationIssue(
                    severity="warning",
                    code="monotone_scale",
                    message=f"{same_scale_run} planos '{s_cur}' seguidos até {c.name} — varie a escala (aberto ↔ médio ↔ detalhe).",
                    clip_id=c.id, track="V1", at_frame=c.tl_in_f,
                ))
        else:
            same_scale_run = 1

        # 3. Back-to-back jump cut on identical file with tiny jump
        if prev.path == c.path and abs(c.src_in_s - prev.src_out_s) < 1.2 and c.tl_in_f == prev.tl_out_f:
            z_prev = prev.transform.scale_pct if prev.transform else 100.0
            z_cur = c.transform.scale_pct if c.transform else 100.0
            if abs(z_cur - z_prev) < 4.0:
                issues.append(ValidationIssue(
                    severity="warning",
                    code="unmotivated_jump_cut",
                    message=f"Jump cut no mesmo arquivo ({c.name}) sem variação de escala/ângulo ou b-roll cobrindo.",
                    clip_id=c.id, track="V1", at_frame=c.tl_in_f,
                ))

    # 4. Check J/L-cut variety in dialogue edits (hint if 6+ dialogue shots have zero J/L split)
    dlg = [c for c in ir.audio_clips() if c.enabled and c.audio.role == "dialogue"]
    if len(dlg) >= 6 and not any(c.meta.get("j_cut_s") or c.meta.get("l_cut_s") for c in dlg):
        issues.append(ValidationIssue(
            severity="warning",
            code="flat_cuts_only",
            message="Todos os cortes de fala são secos (sem J-cut/L-cut) — usar audio_lead_s/audio_tail_s suaviza a narrativa.",
            track="A1",
        ))

    return issues
