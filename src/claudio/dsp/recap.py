"""claudio.dsp.recap — aftermovie / event recap: the best moments of indexed footage, cut on a song (from v1)."""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Any

import numpy as np

from claudio import config
from claudio.dsp import takes
from claudio.dsp.music import music_map, music_windows
from claudio.media.store import JobStore

HOP = 0.02


def candidates(store: JobStore, paths: list[str] | None = None, *, faces: bool = True) -> list[dict[str, Any]]:
    """Every usable moment of every indexed clip with its score and why (steady, sharp, loud, people, little talking)."""
    want = {config.local_path(p) for p in paths} if paths else None
    out: list[dict[str, Any]] = []
    for rec in store.list_clips(indexed_only=True):
        info = rec["info"]
        if not info.has_video or info.is_still or (want is not None and rec["path"] not in want):
            continue
        bdir = store.blob_dir(rec["clip_id"])
        if not (bdir / "q.npy").is_file():
            continue
        db = np.load(bdir / "rms_db.npy") if (bdir / "rms_db.npy").is_file() else None
        med = float(np.median(db)) if db is not None and len(db) else None
        seen: list[float] = []
        if faces:
            try:
                from claudio.media.people import faces_clip
                seen = [float(f["t"]) for f in faces_clip(store, rec)["faces"]]
            except Exception:
                seen = []
        words = store.get_words(rec["clip_id"])
        cuts = (rec.get("picture") or {}).get("cuts_sec") or []
        # Cameras stamp the file when the take ends: that orders the night
        began = info.mtime_ns / 1e9 - info.duration
        for w in takes.broll_windows(np.load(bdir / "q.npy"), cuts, min_len=1.2)["windows"]:
            s, e, score, why, peak = w["s"], w["e"], float(w["score"]), [], (w["s"] + w["e"]) / 2
            if db is not None and med is not None:
                seg = db[int(s / HOP): max(int(e / HOP), int(s / HOP) + 1)]
                if len(seg):
                    sm = np.convolve(seg, np.ones(5) / 5, mode="same") if len(seg) > 5 else seg
                    peak = s + float(np.argmax(sm)) * HOP
                    lift = float(np.clip((np.percentile(seg, 80) - med) / 10, -0.5, 0.8))
                    score += lift
                    if lift > 0.3:
                        why.append("som forte (público/refrão)")
            if any(s <= t <= e for t in seen):
                score += 0.25
                why.append("pessoas")
            talk = sum(1 for x in words if x["e"] > s and x["s"] < e)
            if talk > 3:
                score -= 0.15 * min(talk, 12) / 12
                why.append("tem fala")
            why.append(w["camera"])
            out.append({"path": rec["path"], "clip": rec["name"], "s": s, "e": e, "peak": round(peak, 2),
                        "score": round(score, 3), "when": began + peak, "why": ", ".join(why)})
    return out


def interleave(seq: list[dict[str, Any]], before: str | None = None) -> list[dict[str, Any]]:
    """Keep the order but avoid the same clip twice in a row (a jump cut)."""
    seq, out, prev = list(seq), [], before
    while seq:
        k = next((i for i, c in enumerate(seq) if c["path"] != prev), 0)
        out.append(seq.pop(k))
        prev = out[-1]["path"]
    return out


def select(cands: list[dict[str, Any]], n: int, per_clip: int = 2, gap: float = 6.0) -> list[dict[str, Any]]:
    """n moments spread over the clips: the strongest first (the hook), then the rest as they happened."""
    pool = sorted(cands, key=lambda c: -c["score"])
    got: list[dict[str, Any]] = []
    for pc, g in ((per_clip, gap), (per_clip * 2, gap / 2), (99, 1.5)):
        got, used = [], {}
        for c in pool:
            mine = used.setdefault(c["path"], [])
            if len(mine) >= pc or any(abs(c["peak"] - x) < g for x in mine):
                continue
            got.append(c)
            mine.append(c["peak"])
            if len(got) == n:
                break
        if len(got) >= n:
            break
    if not got:
        return []
    return [got[0], *interleave(sorted(got[1:], key=lambda c: c["when"]), got[0]["path"])]


def recap_edit(store: JobStore, edit: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill `edit["shots"]` with the recap. edit: music.path, duration (s), pace, paths?, audio?, end_card?, faces?."""
    mu = dict(edit.get("music") or {})
    if not mu.get("path"):
        raise ValueError("recap exige edit['music']['path']")
    duration = float(edit.get("duration") or 45)
    pace = edit.get("pace") or "fast"
    m = music_map(mu["path"])
    beat = 60.0 / m["bpm"] if m.get("bpm") else 0.5
    if "start" not in mu:
        wins = music_windows(m, duration)
        mu["start"] = wins[0]["start"] if wins else (m["downbeats"] or [0.0])[0]
    mu.setdefault("gain_db", -2.0)
    shot_s = max(takes.PACE_BEATS.get(pace, 1.0) * beat, 0.7)
    end_card = edit.get("end_card")
    tail = 0.0
    if end_card:
        from claudio.media.probe import probe_media
        ci = probe_media(end_card)
        tail = ci.duration or 3.0
    cands = candidates(store, edit.get("paths"), faces=bool(edit.get("faces", True)))
    if not cands:
        raise ValueError("Nenhum momento utilizável: rode media_index na pasta do evento antes.")
    n = max(4, int(round((duration - tail) / shot_s)))
    pick = select(cands, n, per_clip=max(2, math.ceil(n / max(len({c["path"] for c in cands}), 1))))

    def spec(chosen: list[dict[str, Any]]) -> dict[str, Any]:
        half = max(shot_s, 2.0)
        shots = [{"path": c["path"], "in": round(max(c["s"], c["peak"] - half), 3), "out": round(min(c["e"], c["peak"] + half), 3),
                  "audio": edit.get("audio", "mute"), "anchor": "center", "label": ("gancho · " if k == 0 else "") + c["clip"]}
                 for k, c in enumerate(chosen)]
        if end_card:
            shots.append({"path": end_card, "in": 0.0, "out": tail, "len": tail, "audio": "mute", "label": "vinheta", "rotate_horizontal": False})
        keep = {k: v for k, v in edit.items() if k not in ("mode", "kind", "paths", "duration", "end_card", "faces", "audio")}
        return {**keep, "name": edit.get("name") or "Recap", "cut_on": edit.get("cut_on", "beat"), "pace": pace, "music": mu, "shots": shots}

    # The song decides each shot's length: fit, then drop the weakest moments until the target fits
    for _ in range(6):
        out = spec(pick)
        ir, _w = takes.fit_edit_to_ir(out, store=store)
        over = ir.duration_s - duration
        if over <= 1.0 or len(pick) <= 4:
            break
        drop = max(1, int(round(over / (ir.duration_s / max(len(out["shots"]), 1)))))
        weakest = set(sorted(range(1, len(pick)), key=lambda i: pick[i]["score"])[: min(drop, len(pick) - 4)])
        pick = [pick[0], *interleave([c for i, c in enumerate(pick) if i and i not in weakest], pick[0]["path"])]
    out = spec(pick)
    short = ir.duration_s < duration * 0.8
    return out, {
        **({"note": f"só há material bom para {ir.duration_s:.0f}s dos {duration:.0f}s pedidos"} if short else {}),
        "moments": [{"clip": c["clip"], "at": c["peak"], "score": c["score"], "why": c["why"]} for c in pick],
        "pool": len(cands), "bpm": m.get("bpm"), "music_start": mu["start"], "target_s": duration,
        "fps": str(Fraction(ir.fps)),
    }
