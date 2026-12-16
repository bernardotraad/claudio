"""claudio.timeline.diff — lossless diff & adoption between Cláudio's delivered IR and the live NLE timeline.

Fixes v1's adopt_nle_timeline bugs:
  - Matches clips individually by (path, source overlap, track) instead of a single dict keyed by path
    (so reusing the same clip with two different reframes/zooms no longer clobbers one of them).
  - Preserves ALL video layers (V1..Vn), stills, audio gains, keyframes, speed, and rotation.
"""
from __future__ import annotations

from typing import Any

from claudio import config
from claudio.timeline.ir import TimelineClip, TimelineIR


def diff_timelines(delivered: TimelineIR, current: TimelineIR) -> dict[str, Any]:
    """Compare what Cláudio delivered against what the editor currently has in Premiere."""
    F_del = delivered.fps_float
    F_cur = current.fps_float
    del_v = delivered.video_clips()
    cur_v = current.video_clips()

    used: set[int] = set()
    rows: list[dict[str, Any]] = []

    for dc in del_v:
        dp = config.local_path(dc.path)
        cands = [
            (k, cc)
            for k, cc in enumerate(cur_v)
            if k not in used
            and config.local_path(cc.path) == dp
            and (
                dc.kind == "still"
                or min(cc.src_out_s, dc.src_out_s) - max(cc.src_in_s, dc.src_in_s) > 0.08
            )
        ]
        if not cands:
            rows.append({"id": dc.id, "track": f"V{dc.track_index}", "name": dc.name, "status": "removido"})
            continue
        k, cc = max(
            cands,
            key=lambda kv: (
                kv[1].track_index == dc.track_index,
                min(kv[1].src_out_s, dc.src_out_s) - max(kv[1].src_in_s, dc.src_in_s),
            ),
        )
        used.add(k)
        changes: list[str] = []
        if abs(cc.src_in_s - dc.src_in_s) > 0.02:
            changes.append(f"entrada {cc.src_in_s - dc.src_in_s:+.2f}s")
        if abs(cc.src_out_s - dc.src_out_s) > 0.02:
            changes.append(f"saída {cc.src_out_s - dc.src_out_s:+.2f}s")
        dtl = (cc.tl_in_f / F_cur) - (dc.tl_in_f / F_del)
        if abs(dtl) > 0.02:
            changes.append(f"movido {dtl:+.2f}s na timeline")
        if cc.track_index != dc.track_index:
            changes.append(f"trilha V{dc.track_index}→V{cc.track_index}")
        if cc.enabled != dc.enabled:
            changes.append("desativado" if not cc.enabled else "ativado")
        if abs(cc.speed - dc.speed) > 0.01:
            changes.append(f"velocidade {dc.speed * 100:.0f}%→{cc.speed * 100:.0f}%")
        rows.append({
            "id": dc.id,
            "track": f"V{cc.track_index}",
            "name": cc.name,
            "status": "alterado" if changes else "igual",
            "changes": changes,
            "tl_in_s": round(cc.tl_in_f / F_cur, 3),
            "tl_out_s": round(cc.tl_out_f / F_cur, 3),
        })

    added = [
        {
            "track": f"V{cc.track_index}",
            "name": cc.name,
            "path": cc.nle_path or cc.path,
            "tl_in_s": round(cc.tl_in_f / F_cur, 3),
            "tl_out_s": round(cc.tl_out_f / F_cur, 3),
        }
        for k, cc in enumerate(cur_v)
        if k not in used
    ]

    notes = []
    for m in current.markers:
        hit = next(
            (r for r in rows if "tl_in_s" in r and r["tl_in_s"] <= m.at_s < r["tl_out_s"]),
            None,
        )
        notes.append({
            "at_s": m.at_s,
            "name": m.name,
            "comment": m.comment,
            "color": m.color,
            "on_clip": hit["name"] if hit else None,
        })

    return {
        "timeline": current.name,
        "duration_nle_s": current.duration_s,
        "duration_delivered_s": delivered.duration_s,
        "clips": rows,
        "added_by_editor": added,
        "notes": notes,
        "summary": {
            "igual": sum(1 for r in rows if r["status"] == "igual"),
            "alterado": sum(1 for r in rows if r["status"] == "alterado"),
            "removido": sum(1 for r in rows if r["status"] == "removido"),
            "adicionados": len(added),
            "notas": len(notes),
        },
    }


def adopt_timeline(delivered: TimelineIR, current: TimelineIR) -> TimelineIR:
    """Adopt the editor's live NLE timeline as the new base IR without losing layers, stills, gains, or transforms."""
    del_clips = list(delivered.clips)
    used: set[int] = set()
    adopted_clips: list[TimelineClip] = []

    for cc in current.clips:
        cp = config.local_path(cc.path)
        cands = [
            (k, dc)
            for k, dc in enumerate(del_clips)
            if k not in used
            and dc.kind == cc.kind
            and config.local_path(dc.path) == cp
            and (
                cc.kind == "still"
                or min(cc.src_out_s, dc.src_out_s) - max(cc.src_in_s, dc.src_in_s) > 0.08
            )
        ]
        prev = None
        if cands:
            k, prev = max(
                cands,
                key=lambda kv: (
                    kv[1].track_index == cc.track_index,
                    min(kv[1].src_out_s, cc.src_out_s) - max(kv[1].src_in_s, cc.src_in_s),
                ),
            )
            used.add(k)

        merged = cc.model_copy(
            update={
                "clip_id": cc.clip_id or (prev.clip_id if prev else None),
                "reframe": cc.reframe or (prev.reframe if prev else None),
                "transform": cc.transform or (prev.transform if prev else None),
                "rotation_deg": cc.rotation_deg or (prev.rotation_deg if prev else 0.0),
                "fit_mode": prev.fit_mode if prev else cc.fit_mode,
                "label_color": cc.label_color or (prev.label_color if prev else None),
            }
        )
        adopted_clips.append(merged)

    return current.model_copy(
        update={
            "name": f"{current.name} (adotado)",
            "clips": adopted_clips,
            "metadata": {**delivered.metadata, **current.metadata, "adopted_from_nle": True},
        }
    )
