"""claudio.dsp.cleanup — speech tightening (pauses, fillers, set commands, spoken editor notes, restarts).

Operates cleanly on TimelineIR + word timings, emitting a new TimelineIR with:
  - Rippled video & dialogue tracks (music beds untouched, trimmed to new length)
  - 2-frame audio crossfades at every join
  - Optional jump-cut zoom alternation (100% / 107.5%) and approved 115% punch-ins
  - Shifted markers + red/yellow/blue editorial markers
"""
from __future__ import annotations

import difflib
import math
import re
import unicodedata
from pathlib import PurePath
from typing import Any, Callable

import numpy as np

from claudio import config
from claudio.dsp import captions as cap_dsp
from claudio.timeline.ir import AudioKeyframe, Marker, TimelineClip, TimelineIR, Transform, Transition

HESITATIONS = {
    "ãh", "ã", "ãã", "ah", "ahn", "ahm", "hã", "hãn", "hum", "hmm", "hm",
    "uh", "uhm", "eh", "ehh", "ehm", "éé", "ééé", "éh", "mmm", "mm",
}
AMBIGUOUS = {"é", "e", "a", "o", "um"}
PACE: dict[str, tuple[float, float]] = {
    "apertado": (0.45, 0.25),
    "medio": (0.70, 0.40),
    "solto": (1.00, 0.60),
}
EDITOR_WORDS = {"editor", "editora", "edição", "edicao"}
MAYBE_NOTE = re.compile(r"\b(aqui entra|entra aqui|(p[õo]e|coloca|bota|insere) .{0,30}aqui|corta aqui|daqui pra frente)\b", re.I)
RESTART = re.compile(
    r"^(vou de novo|vamos de novo|de novo|deixa eu (repetir|falar de novo|come[çc]ar de novo)|vou repetir|"
    r"repete|repetindo|perd[ãa]o|desculpa|desculpe|errei|pera|pera[íi]|opa|calma|come[çc]a de novo)\W*$",
    re.I,
)
JUMP_ZOOM = 1.075
PUNCH_ZOOM = 1.15
ACT_FPS, ACT_PIX, ACT_MIN = 4, 8, 0.002


def _bare(w: str) -> str:
    return re.sub(r"[^\wãáâàéêíóôõúç]", "", (w or "").lower())


def is_filler(w: dict[str, Any], prev_e: float, next_s: float, extra: set[str] | tuple[str, ...] = ()) -> bool:
    b = _bare(w["w"])
    if b in HESITATIONS or b in extra:
        return True
    return b in AMBIGUOUS and (w["e"] - w["s"]) >= 0.35 and (w["s"] - prev_e) >= 0.15 and (next_s - w["e"]) >= 0.15


def _same_start(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
    x = [_bare(w["w"]) for w in a][:5]
    y = [_bare(w["w"]) for w in b][:6]
    return bool(x and y) and (x[:2] == y[:2] or difflib.SequenceMatcher(None, x, y[: len(x)]).ratio() >= 0.6)


def spoken_notes(W: list[dict[str, Any]], gap: float = 0.5) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    slate = set(cap_dsp.set_commands(W))
    if slate:
        for b, e in cap_dsp.utterances(W):
            if b in slate:
                out.append({"i": list(range(b, e)), "kind": "claquete", "text": " ".join(w["w"] for w in W[b:e]), "cut": True})
    U = [(b, e) for b, e in cap_dsp.utterances(W, gap) if b not in slate]
    taken: set[int] = set()
    for k, (b, e) in enumerate(U):
        if k in taken:
            continue
        text = " ".join(w["w"] for w in W[b:e])
        bare = [_bare(w["w"]) for w in W[b:e]]
        if any(x in EDITOR_WORDS for x in bare):
            if e - b <= 2 and k + 1 < len(U):
                taken.add(k + 1)
                e = U[k + 1][1]
                text = " ".join(w["w"] for w in W[b:e])
            out.append({"i": list(range(b, e)), "kind": "nota", "text": text, "cut": True, "marker": ("Nota pro editor", text)})
        elif e - b <= 5 and RESTART.match(text.strip()):
            prev = U[k - 1] if k else None
            nxt = U[k + 1] if k + 1 < len(U) else None
            if prev and nxt and _same_start(W[prev[0] : prev[1]], W[nxt[0] : nxt[1]]):
                pt = " ".join(w["w"] for w in W[prev[0] : prev[1]])
                out.append({
                    "i": list(range(prev[0], e)), "kind": "recomeço", "text": f"{pt} / {text}",
                    "cut": True, "marker": ("Recomeço removido", f'saiu: "{pt}" + "{text}"'),
                })
            else:
                out.append({
                    "i": list(range(b, e)), "kind": "recomeço", "text": text,
                    "cut": True, "marker": ("Aviso de recomeço (conferir)", f'saiu "{text}"; a tentativa de antes ficou'),
                })
        elif MAYBE_NOTE.search(text):
            out.append({
                "i": [], "at": W[b]["s"], "kind": "talvez nota", "text": text,
                "cut": False, "marker": ("Nota pro editor? (conferir)", text),
            })
    return out


def plan_cuts(
    spans: list[dict[str, Any]],
    max_pause: float = 0.45,
    pad_in: float = 0.10,
    pad_out: float = 0.18,
    min_cut: float = 0.12,
    fillers: bool = True,
    extra_fillers: tuple[str, ...] = (),
    keep: float | None = None,
    notes: bool = True,
    busy: Callable[[dict[str, Any], float, float], bool] | None = None,
) -> tuple[list[tuple[float, float, str, Any]], list[Marker], list[dict[str, Any]]]:
    if keep is not None:
        pad_out, pad_in = keep * 0.6, keep * 0.4
    cuts: list[tuple[float, float, str, Any]] = []
    markers: list[Marker] = []
    noted: list[dict[str, Any]] = []
    extra = {_bare(x) for x in extra_fillers}

    for sp in spans:
        W = sp["words"]
        edges = [sp["a"]] + [w["e"] for w in W]
        nexts = [w["s"] for w in W] + [sp["b"]]
        gone: set[int] = set()
        for n in (spoken_notes(W) if notes else []):
            if n["cut"] and n["i"]:
                b, e = n["i"][0], n["i"][-1]
                cuts.append((
                    max(edges[b] + (pad_out if b else 0.0), W[b]["s"] - 0.03),
                    min(nexts[e + 1] - pad_in, W[e]["e"] + 0.03),
                    n["kind"], n["text"],
                ))
                noted.append({"at": round(W[b]["s"], 2), "what": n["kind"], "said": n["text"]})
                gone.update(n["i"])
            if n.get("marker"):
                markers.append(Marker(
                    at_s=round(W[n["i"][0]]["s"] if n["i"] else n["at"], 3),
                    name=n["marker"][0],
                    comment=n["marker"][1],
                    color="red" if n["cut"] else "yellow",
                ))
        kept = []
        for k, w in enumerate(W):
            if k in gone:
                continue
            if fillers and is_filler(w, edges[k], nexts[k + 1], extra):
                cuts.append((
                    max(edges[k] + (pad_out if k else 0.0), w["s"] - 0.03),
                    min(nexts[k + 1] - pad_in, w["e"] + 0.03),
                    "vício", w["w"],
                ))
            else:
                kept.append(w)
        if not kept:
            continue
        bounds = (
            [(sp["a"], kept[0]["s"], True)]
            + [(a["e"], b["s"], False) for a, b in zip(kept, kept[1:])]
            + [(kept[-1]["e"], sp["b"], True)]
        )
        for a, b, edge in bounds:
            if b - a > max_pause and busy and busy(sp, a, b):
                markers.append(Marker(at_s=round(a, 3), name="Pausa mantida: tela mexendo", comment=f"{b - a:.1f}s", color="blue"))
            elif b - a > max_pause:
                ca = a if edge and a == sp["a"] else a + pad_out
                cb = b if edge and b == sp["b"] else b - pad_in
                cuts.append((ca, cb, "pausa", round(b - a, 2)))

    cuts = sorted((a, b, k, x) for a, b, k, x in cuts if b - a >= min_cut)
    merged: list[tuple[float, float, str, Any]] = []
    for a, b, k, x in cuts:
        if merged and a <= merged[-1][1] + 0.02:
            m = merged[-1]
            keep_m = m[2] != "pausa"
            merged[-1] = (m[0], max(m[1], b), m[2] if keep_m else k, m[3] if keep_m else x)
        else:
            merged.append((a, b, k, x))
    return merged, markers, noted


def pacing_report(spans: list[dict[str, Any]], fillers: bool = True) -> dict[str, Any]:
    out = {}
    for name, (mp, kp) in PACE.items():
        cuts, _, _ = plan_cuts(spans, max_pause=mp, keep=kp, fillers=fillers)
        out[name] = {
            "pausa_max_s": mp,
            "fica_s": kp,
            "cortes": len(cuts),
            "economiza_s": round(sum(b - a for a, b, *_ in cuts), 1),
        }
    return out


def _minus(s: float, e: float, cuts: list[tuple[float, float, str, Any]]) -> list[tuple[float, float]]:
    out, cur = [], s
    for a, b, *_ in cuts:
        if b <= cur or a >= e:
            continue
        if a > cur:
            out.append((cur, a))
        cur = max(cur, b)
    if cur < e:
        out.append((cur, e))
    return [(a, b) for a, b in out if b - a > 1e-3]


def _piece_keyframes(kfs: list[AudioKeyframe], a: float, b: float, new_a: float) -> list[AudioKeyframe]:
    """Keyframes of the [a, b] piece moved to its new start, with interpolated levels at both edges."""
    if not kfs:
        return []
    ts, dbs = [k.time_s for k in kfs], [k.db for k in kfs]
    inner = [(k.time_s, k.db) for k in kfs if a < k.time_s < b]
    pts = [(a, float(np.interp(a, ts, dbs))), *inner, (b, float(np.interp(b, ts, dbs)))]
    return [AudioKeyframe(time_s=round(t - a + new_a, 4), db=round(d, 2)) for t, d in pts]


def _shift(t: float, cuts: list[tuple[float, float, str, Any]]) -> float:
    return t - sum(min(b, t) - a for a, b, *_ in cuts if a < t)


def _split_punches(pieces: list[tuple[float, float]], at: list[float], min_len: float = 0.3) -> list[tuple[float, float]]:
    out = []
    for a, b in pieces:
        cs = sorted(t for t in at if a + min_len <= t <= b - min_len)
        for x, y in zip([a] + cs, cs + [b]):
            out.append((x, y))
    return out


def measure_screen_activity(path: str) -> np.ndarray:
    raw = config.run_cmd([
        "ffmpeg", "-v", "error", "-i", config.local_path(path), "-an",
        "-vf", f"fps={ACT_FPS},scale=160:90:flags=area,format=gray", "-f", "rawvideo", "-",
    ]).stdout
    f = np.frombuffer(raw, np.uint8)[: (len(raw) // 14400) * 14400].reshape(-1, 90, 160).astype(np.int16)
    if not len(f):
        return np.zeros(0, np.float32)
    return np.r_[0.0, (np.abs(np.diff(f, axis=0)) > ACT_PIX).mean((1, 2))].astype(np.float32)


_BED_DIRS = {"trilha", "trilhas", "music", "musica", "musicas", "sfx", "claudio_sfx", "soundtrack"}


def _is_bed(c: TimelineClip) -> bool:
    if c.audio.role in ("music", "sfx"):
        return True
    dirs = {unicodedata.normalize("NFKD", p).encode("ascii", "ignore").decode().lower().lstrip("#_ ")
            for p in PurePath(config.local_path(c.path)).parts[:-1]}
    folder = config.load_profile().pastas.trilhas.split("/")[-1].lower()
    return bool(dirs & (_BED_DIRS | {folder}))


def _bed_tracks(ir: TimelineIR) -> set[int]:
    """Audio tracks holding only music/SFX. Timelines read back from Premiere carry no roles, so the
    media folder decides; a track with any other clip (a second mic) keeps following the cuts."""
    by_track: dict[int, list[TimelineClip]] = {}
    for c in ir.audio_clips():
        by_track.setdefault(c.track_index, []).append(c)
    return {t for t, cs in by_track.items() if all(_is_bed(c) for c in cs)}


def speech_pieces(ir: TimelineIR, store: Any) -> list[tuple[TimelineClip, float, float, list[dict[str, Any]]]]:
    """(clip, from_s, to_s, words on the timeline clock) for every stretch of transcribed speech.

    Tracks are read from A1 up and a stretch already spoken by a lower track is skipped, so a second mic
    never doubles the words while a J/L-cut or a mono voice living on A2 is still heard.
    """
    F = ir.fps_float
    beds = _bed_tracks(ir)
    covered: list[tuple[float, float]] = []
    out = []
    clips = [c for c in ir.audio_clips() if c.enabled and c.path and c.track_index not in beds
             and c.audio.role not in ("ambient", "mute") and c.speed > 0]
    for tr in sorted({c.track_index for c in clips}):
        mine = []
        for c in sorted((x for x in clips if x.track_index == tr), key=lambda x: x.tl_in_f):
            rec = (store.get_clip(c.clip_id) if c.clip_id else None) or store.get_clip_by_path(c.path)
            if not rec:
                continue
            a, b = c.tl_in_f / F, c.tl_out_f / F
            ws = [{**w, "s": a + (w["s"] - c.src_in_s) / c.speed, "e": a + (w["e"] - c.src_in_s) / c.speed}
                  for w in store.get_words(rec["clip_id"], start=c.src_in_s, end=c.src_in_s + (b - a) * c.speed)]
            if not ws:
                continue
            mine.append((a, b))
            for pa, pb in _minus(a, b, [(x, y, "", None) for x, y in sorted(covered)]):
                inside = [w for w in ws if pa <= (w["s"] + w["e"]) / 2.0 <= pb]
                if inside:
                    out.append((c, pa, pb, inside))
        covered += mine
    return sorted(out, key=lambda r: r[1])


def speech_spans(ir: TimelineIR, store: Any) -> list[dict[str, Any]]:
    """`speech_pieces` in the shape `apply_clean_speech` takes."""
    F = ir.fps_float
    return [{"a": a, "b": b, "words": ws, "path": c.path, "off": c.src_in_s - c.tl_in_f / F}
            for c, a, b, ws in speech_pieces(ir, store) if abs(c.speed - 1.0) < 1e-3]


def apply_clean_speech(
    ir: TimelineIR,
    spans: list[dict[str, Any]],
    *,
    pace: str = "apertado",
    max_pause: float | None = None,
    fillers: bool = True,
    extra_fillers: tuple[str, ...] = (),
    notes: bool = True,
    crossfade: bool = True,
    zoom: bool = False,
    punch: list[tuple[float, float]] | None = None,
    keep_audio_tracks: set[int] | None = None,
    screen: bool = False,
) -> tuple[TimelineIR, dict[str, Any]]:
    """Apply speech cleanup cuts to a TimelineIR, returning a new validated TimelineIR + summary."""
    mp, kp = PACE.get(pace or "apertado", PACE["apertado"])

    busy_fn = None
    if screen:
        act_cache: dict[str, np.ndarray | None] = {}

        def _busy(sp: dict[str, Any], a: float, b: float) -> bool:
            p = sp.get("path")
            if not p:
                return False
            if p not in act_cache:
                try:
                    act_cache[p] = measure_screen_activity(p)
                except Exception:
                    act_cache[p] = None
            arr = act_cache[p]
            if arr is None or not len(arr):
                return False
            i, j = int((a + sp["off"]) * ACT_FPS), int(math.ceil((b + sp["off"]) * ACT_FPS))
            w = arr[max(0, i) : max(i + 1, j)]
            return bool(len(w)) and float((w > ACT_MIN).mean()) > 0.3

        busy_fn = _busy

    cuts, cut_markers, noted = plan_cuts(
        spans, max_pause=max_pause or mp, keep=kp, fillers=fillers,
        extra_fillers=extra_fillers, notes=notes, busy=busy_fn,
    )
    F = ir.fps_float
    old_dur = ir.duration_s
    new_dur = _shift(old_dur, cuts)
    speech_paths = {config.local_path(sp["path"]) for sp in spans if sp.get("path")}
    keep_tracks = keep_audio_tracks or _bed_tracks(ir)
    punch_ranges = [(float(a), float(b)) for a, b in (punch or [])]

    new_clips: list[TimelineClip] = []
    zoomed = {"jump": 0, "punch": 0}
    # Transitions follow the cuts like everything else; one that sat inside a removed stretch goes with it
    transitions: list[Transition] = [
        t if t.track_kind == "audio" and t.track_index in keep_tracks
        else t.model_copy(update={"at_frame": int(round(_shift(t.at_frame / F, cuts) * F))})
        for t in ir.transitions
        if (t.track_kind == "audio" and t.track_index in keep_tracks)
        or not any(a < t.at_frame / F < b for a, b, *_ in cuts)
    ]
    n_transitions = len(transitions)

    for c in ir.clips:
        s, e = c.tl_in_f / F, c.tl_out_f / F
        if c.kind == "audio" and c.track_index in keep_tracks:
            if s < new_dur:
                ne = min(e, new_dur)
                nf_in, nf_out = int(round(s * F)), int(round(ne * F))
                if nf_out > nf_in:
                    new_clips.append(c.model_copy(update={
                        "tl_in_f": nf_in,
                        "tl_out_f": nf_out,
                        "src_out_s": round(c.src_in_s + (ne - s) * c.speed, 4),
                        "audio": c.audio.model_copy(update={
                            "keyframes": [k for k in c.audio.keyframes if k.time_s <= ne + 1e-6]}),
                    }))
            continue

        pieces = _minus(s, e, cuts)
        talking = c.kind == "video" and config.local_path(c.path) in speech_paths
        if talking and punch_ranges:
            pieces = _split_punches(pieces, [t for ab in punch_ranges for t in ab])

        alt = 0
        for k, (pa, pb) in enumerate(pieces):
            na, nb = _shift(pa, cuts), _shift(pb, cuts)
            nf_in, nf_out = int(round(na * F)), int(round(nb * F))
            if nf_out <= nf_in:
                continue
            src_in = round(c.src_in_s + (pa - s) * c.speed, 4)
            src_out = round(c.src_in_s + (pb - s) * c.speed, 4)
            cid = c.id if len(pieces) == 1 else f"{c.id}-p{k + 1}"
            grp = f"{c.linked_group}-p{k + 1}" if (c.linked_group and len(pieces) > 1) else c.linked_group

            tf = c.transform
            if talking:
                in_punch = any(a - 0.05 <= pa and pb <= b + 0.05 for a, b in punch_ranges)
                jump = k > 0 and (pa - pieces[k - 1][1]) > 1e-3
                alt = (alt + 1) % 2 if jump else alt
                factor = PUNCH_ZOOM if in_punch else (JUMP_ZOOM if zoom and alt else 1.0)
                if factor != 1.0:
                    base_tf = tf or Transform()
                    tf = base_tf.model_copy(update={"scale_pct": round(base_tf.scale_pct * factor, 2)})
                    zoomed["punch" if in_punch else "jump"] += 1

            new_clips.append(c.model_copy(update={
                "id": cid,
                "tl_in_f": nf_in,
                "tl_out_f": nf_out,
                "src_in_s": src_in,
                "src_out_s": src_out,
                "linked_group": grp,
                "transform": tf,
                "audio": c.audio.model_copy(update={"keyframes": _piece_keyframes(c.audio.keyframes, pa, pb, na)}),
            }))

    if crossfade:
        join_frames = sorted({int(round(_shift(a, cuts) * F)) for a, _, _, _ in cuts})
        dialogue_tracks = sorted({c.track_index for c in new_clips if c.kind == "audio" and c.track_index not in keep_tracks})
        for ti in dialogue_tracks:
            for jf in join_frames:
                if jf > 1:
                    transitions.append(Transition(kind="crossfade_3db", track_kind="audio", track_index=ti, at_frame=jf, duration_frames=2))

    shifted_markers = [
        m.model_copy(update={"at_s": round(_shift(m.at_s, cuts), 3)}) for m in ir.markers
    ] + [
        m.model_copy(update={"at_s": round(_shift(m.at_s, cuts), 3)}) for m in cut_markers
    ]

    new_ir = ir.model_copy(update={
        "name": f"{ir.name} (limpo)",
        "clips": new_clips,
        "transitions": transitions,
        "markers": sorted(shifted_markers, key=lambda m: m.at_s),
    })
    by = lambda k: [c for c in cuts if c[2] == k]
    return new_ir, {
        "sequence": new_ir.name,
        "pace": pace,
        "before_s": round(old_dur, 2),
        "after_s": round(new_dur, 2),
        "removed_s": round(old_dur - new_dur, 2),
        "pauses_cut": len(by("pausa")),
        "fillers_cut": [{"at": round(a, 2), "word": x} for a, _, _, x in by("vício")],
        "notes_cut": noted,
        "crossfades": len(transitions) - n_transitions,
        "zoom": zoomed,
        "music_tracks_kept": [f"A{t}" for t in sorted(keep_tracks)],
    }
