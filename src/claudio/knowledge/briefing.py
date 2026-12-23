"""claudio.knowledge.briefing — mini entrevista antes da montagem.

Looks at the material (orientation, resolution, FPS, speech, camera on its side) and returns only the
questions the edit left open. Answers are stored per edit name in `<job>/_claudio/brief.json`, so a new
version of the same edit is never asked again; a new edit gets the previous answers as suggestions.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import Any

from claudio import config
from claudio.media.probe import MediaInfo, probe_media
from claudio.media.store import JobStore
from claudio.timeline.ir import ASPECTS

SIZES: dict[str, dict[str, tuple[int, int]]] = {
    "1080p": {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350), "4:3": (1440, 1080)},
    "4k": {"16:9": (3840, 2160), "9:16": (2160, 3840), "1:1": (2160, 2160), "4:5": (2160, 2700), "4:3": (2880, 2160)},
}
FIELDS = ("aspect", "resolution", "fps", "captions", "rotation")
# Finished graphics say nothing about the cameras and are never turned
_GRAPHICS = re.compile(r"overlay|legenda|caption|lower.?third|motion|gr[aá]fic|grafismo|vinheta|logo|claudio_", re.I)
_YES = {"sim", "s", "yes", "true", "com", "com legenda", "1"}
_NO = {"não", "nao", "n", "no", "false", "sem", "sem legenda", "0"}


# ───────────────────────────── normalização ─────────────────────────────

def norm_aspect(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip().lower().replace("x", ":").replace("/", ":")
    s = {"vertical": "9:16", "horizontal": "16:9", "quadrado": "1:1"}.get(s, s)
    if s not in ASPECTS:
        raise ValueError(f"aspect inválido: {v} (use {list(ASPECTS)})")
    return s


def norm_resolution(v: Any) -> str | list[int] | None:
    """'4k' | '1080p' | [w, h]."""
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        w, h = (int(x) for x in v)
    else:
        s = str(v).strip().lower().replace(" ", "")
        if s in ("4k", "uhd", "2160p", "2160"):
            return "4k"
        if s in ("1080p", "1080", "hd", "fullhd", "fhd"):
            return "1080p"
        try:
            w, h = (int(x) for x in s.split("x"))
        except ValueError:
            raise ValueError(f"resolution inválida: {v} (use '4k', '1080p' ou [largura, altura])") from None
    if w <= 0 or h <= 0:
        raise ValueError(f"resolution inválida: {v}")
    return [w, h]


def norm_fps(v: Any) -> str:
    """'23.976' and 23.976 are the same rate as '24000/1001'."""
    from claudio.timeline.uxp_bridge import _fps_str

    try:
        fps = float(Fraction(str(v).strip()))
    except (ValueError, ZeroDivisionError):
        raise ValueError(f"fps inválido: {v}") from None
    if not 1 <= fps <= 240:
        raise ValueError(f"fps inválido: {v}")
    return _fps_str(fps)


def norm_captions(v: Any) -> bool | str | None:
    """True/False, or the caption style name when the editor already picked one."""
    if v is None or isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    return True if s in _YES else False if s in _NO else s


def norm_rotation(v: Any) -> int | str:
    """Degrees to turn (0/90/180/270) or 'crop' (keep upright and crop)."""
    s = str(v).strip().lower()
    if s in ("crop", "recortar", "manter"):
        return "crop"
    deg = int(float(s)) % 360
    if deg % 90:
        raise ValueError(f"rotação inválida: {v} (use 0, 90, 180, 270 ou 'crop')")
    return deg


def _normalize(b: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "aspect": norm_aspect(b.get("aspect")),
        "resolution": norm_resolution(b.get("resolution")),
        "fps": norm_fps(b["fps"]) if b.get("fps") else None,
        "captions": norm_captions(b.get("captions")),
        "rotation": {str(k): norm_rotation(v) for k, v in (b.get("rotation") or {}).items() if v is not None},
    }
    res = out["resolution"]
    if isinstance(res, list) and not out["aspect"]:
        out["aspect"] = next((a for a, (x, y) in ASPECTS.items() if abs(res[0] / res[1] - x / y) < 0.02), None)
    return {k: v for k, v in out.items() if v not in (None, {})}


# ───────────────────────────── análise do material ─────────────────────────────

def edit_paths(edit: dict[str, Any]) -> list[str]:
    shots = edit.get("shots") or []
    clips = [c for run in edit.get("overlays") or [] for c in run.get("clips") or []]
    alts = [a for s in shots for a in s.get("alternates") or []]
    return list(dict.fromkeys(config.local_path(str(x["path"])) for x in [*shots, *clips, *alts] if x.get("path")))


def camera_key(info: MediaInfo, split: bool = False) -> str:
    """Camera group: the card/camera folder. `split` adds the model when one folder mixes cameras."""
    folder = os.path.basename(os.path.dirname(info.path)) or "material"
    model = info.color.camera if info.color else None
    return f"{folder} ({model})" if split and model else folder


def sideways_hint(info: MediaInfo, n: int = 3) -> int | None:
    """Turn (0/90/270) that puts faces upright, or None without clear evidence.

    Uses the local face model only if it was already downloaded; never fetches anything here.
    """
    try:
        import cv2  # type: ignore
        import numpy as np

        from claudio.media import people, visual

        model = config.cache_dir() / "models" / "yunet.onnx"
        if not model.is_file():
            return None
        votes: Counter[int] = Counter()
        for _, im in visual.grab_many(info.path, info.duration * 0.15, info.duration * 0.85, n, 480, info.user_rotation):
            bgr = cv2.cvtColor(np.asarray(im.convert("RGB")), cv2.COLOR_RGB2BGR)
            best: tuple[float, int] | None = None
            for deg, code in ((0, None), (90, cv2.ROTATE_90_CLOCKWISE), (270, cv2.ROTATE_90_COUNTERCLOCKWISE)):
                fr = bgr if code is None else cv2.rotate(bgr, code)
                _, faces = people._det(fr.shape[1], fr.shape[0], 0.8).detect(fr)
                score = float(max((f[-1] for f in faces), default=0.0)) if faces is not None else 0.0
                if score and (best is None or score > best[0] + 0.03):
                    best = (score, deg)
            if best:
                votes[best[1]] += 1
        if not votes:
            return None
        deg, k = votes.most_common(1)[0]
        return deg if k * 2 > sum(votes.values()) else None
    except Exception:
        return None


def analyze(paths: list[str], store: JobStore | None = None, *, look: bool = True) -> dict[str, Any]:
    """Summary of the material by camera: size, orientation, FPS, metadata rotation and speech."""
    cams: dict[str, dict[str, Any]] = {}
    speech = False
    infos: list[MediaInfo] = []
    for p in paths:
        rec = store.get_clip_by_path(p) if store else None
        info = rec["info"] if rec else probe_media(p)
        if rec and (rec.get("speech") or {}).get("n_words", 0) >= 8:
            speech = True
        if info.has_video and not info.is_still and not _GRAPHICS.search(os.path.basename(os.path.dirname(info.path))):
            infos.append(info)
    models: dict[str, set[str]] = {}
    for info in infos:
        if info.color and info.color.camera:
            models.setdefault(camera_key(info), set()).add(info.color.camera)
    for info in infos:
        c = cams.setdefault(camera_key(info, split=len(models.get(camera_key(info), ())) > 1), {
            "clips": 0, "seconds": 0.0, "sizes": Counter(), "fps": Counter(), "horizontal": [], "vertical": [],
            "turned_by_metadata": 0, "turned_by_editor": 0,
        })
        w, h = info.oriented_size
        c["clips"] += 1
        c["seconds"] += info.duration
        c["sizes"][f"{w}x{h}"] += 1
        c["fps"][info.fps or "?"] += info.duration or 1.0
        c["vertical" if h > w else "horizontal"].append(info)
        c["turned_by_metadata"] += int(abs(info.rotation) % 180 == 90)
        c["turned_by_editor"] += int(bool(info.user_rotation))
    for c in cams.values():
        open_clips = [i for i in c["horizontal"] if not i.user_rotation]
        c["to_decide"] = open_clips
        c["hint"] = sideways_hint(max(open_clips, key=lambda i: i.duration)) if (look and open_clips) else None
    return {"cameras": cams, "speech": speech}


def public_summary(an: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for name, c in an["cameras"].items():
        row = {
            "camera": name, "clips": c["clips"], "minutes": round(c["seconds"] / 60, 1),
            "sizes": dict(c["sizes"]), "fps": [f for f, _ in c["fps"].most_common()],
            "horizontal": len(c["horizontal"]), "vertical": len(c["vertical"]),
        }
        if c["turned_by_metadata"]:
            row["upright_by_metadata"] = c["turned_by_metadata"]
        if c["hint"] in (90, 270):
            row["looks_sideways"] = f"rostos ficam em pé virando {c['hint']}°"
        rows.append(row)
    return rows


# ───────────────────────────── memória por trabalho ─────────────────────────────

def _file(store: JobStore) -> Path:
    return store.data_dir / "brief.json"


def load(store: JobStore | None) -> dict[str, Any]:
    if not store:
        return {}
    try:
        data = json.loads(_file(store).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(store: JobStore, name: str, answers: dict[str, Any]) -> Path:
    data = load(store)
    data.setdefault("edits", {})[name] = answers
    data["last"] = answers
    p = _file(store)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


# ───────────────────────────── entrevista ─────────────────────────────

def _is_vertical(aspect: str | None) -> bool | None:
    if not aspect:
        return None
    a, b = ASPECTS[aspect]
    return b > a


def interview(
    edit: dict[str, Any],
    *,
    store: JobStore | None = None,
    client: dict[str, Any] | None = None,
    paths: list[str] | None = None,
    ask_captions: bool = True,
    look: bool = True,
) -> dict[str, Any]:
    """Resolve the brief -> {answers, questions, material, notes}. No questions left means ready to build."""
    name = str(edit.get("name") or "")
    mem = load(store)
    saved = (mem.get("edits") or {}).get(name, {}) if name else {}
    last = mem.get("last") or {}
    given = _normalize({k: edit.get(k) for k in FIELDS} | {k: v for k, v in (edit.get("brief") or {}).items() if k in FIELDS})
    ans = {**saved, **given, "rotation": {**saved.get("rotation", {}), **given.get("rotation", {})}}
    # A new size overrides the format remembered for this edit
    if "resolution" in given and isinstance(given["resolution"], list) and "aspect" in given:
        ans["aspect"] = given["aspect"]

    an = analyze(paths if paths is not None else edit_paths(edit), store, look=look)
    cams = an["cameras"]
    qs: list[dict[str, Any]] = []
    notes: list[str] = []

    def ask(qid: str, question: str, options: list[tuple[Any, str]], suggested: Any, why: str) -> None:
        qs.append({"id": qid, "question": question, "options": [{"value": v, "label": t} for v, t in options],
                   "suggested": suggested, "why": why})

    n_v = sum(len(c["vertical"]) for c in cams.values())
    n_h = sum(len(c["horizontal"]) for c in cams.values())
    turned = any(c["hint"] in (90, 270) for c in cams.values())

    if "aspect" not in ans:
        fmt = (client or {}).get("formats") or (client or {}).get("aspect")
        fmt = fmt[0] if isinstance(fmt, list) and fmt else fmt
        try:
            fmt = norm_aspect(fmt)
        except ValueError:
            fmt = None
        if last.get("aspect"):
            sug, why = last["aspect"], "foi o formato da última montagem deste trabalho"
        elif fmt:
            sug, why = fmt, "formato do perfil do cliente"
        else:
            sug = "9:16" if (n_v > n_h or turned) else "16:9"
            why = f"o material tem {n_h} clipe(s) horizontal(is) e {n_v} vertical(is)" + (", com câmera filmada de lado" if turned else "")
        ask("aspect", "Qual o formato?", [("16:9", "16:9 horizontal"), ("9:16", "9:16 vertical")], sug, why)

    if "resolution" not in ans:
        short = [min(i.oriented_size) for c in cams.values() for i in c["horizontal"] + c["vertical"]]
        n_4k = sum(1 for s in short if s >= 2160)
        if isinstance(last.get("resolution"), str):
            sug, why = last["resolution"], "foi a resolução da última montagem deste trabalho"
        else:
            sug = "4k" if short and n_4k == len(short) else "1080p"
            why = f"{n_4k} de {len(short)} clipe(s) em 4K" if short else "material sem vídeo analisável"
        ask("resolution", "4K ou 1080p?", [("4k", "4K"), ("1080p", "1080p")], sug, why)

    if "fps" not in ans:
        rates: Counter[str] = Counter()
        for c in cams.values():
            for f, s in c["fps"].items():
                if f != "?":
                    rates[norm_fps(f)] += s
        if rates:
            top = rates.most_common(1)[0][0]
            if len(rates) > 1:
                ask("fps", "O material mistura FPS. Qual o da sequência?",
                    [(f, f"{float(Fraction(f)):.3f}".rstrip("0").rstrip(".") + " fps") for f, _ in rates.most_common(4)],
                    top, "é o FPS da maior parte do material")
            else:
                ans["fps"] = top

    if ask_captions and "captions" not in ans:
        sug = last["captions"] if "captions" in last else an["speech"]
        ask("captions", "Com ou sem legenda?", [(True, "Com legenda"), (False, "Sem legenda")], sug,
            "foi assim na última montagem deste trabalho" if "captions" in last
            else ("há fala transcrita no material" if an["speech"] else "não achei fala transcrita no material"))

    vertical = _is_vertical(ans.get("aspect"))
    same_way = _is_vertical(last.get("aspect")) == vertical
    decided = set(_explicit_rotation_paths(edit))
    for cam, c in cams.items():
        todo = [i for i in c["to_decide"] if i.path not in decided]
        if not todo or cam in ans["rotation"]:
            continue
        likely = vertical if vertical is not None else _is_vertical(qs[0]["suggested"])
        if not likely and c["hint"] not in (90, 270):
            continue  # horizontal material on a horizontal sequence; asked later if the answer is vertical
        if same_way and cam in (last.get("rotation") or {}):
            ans["rotation"][cam] = last["rotation"][cam]
            notes.append(f"{cam}: mantida a rotação já respondida neste trabalho ({ans['rotation'][cam]})")
            continue
        if c["hint"] in (90, 270):
            sug, why = c["hint"], "os rostos só ficam em pé virando a imagem"
        elif c["hint"] == 0:
            sug, why = "crop", "os rostos já estão em pé"
        else:
            sug, why = None, "sem rosto para eu medir: olhe com media_inspect(view='contact_sheet') antes de perguntar"
        cond = " (só se for vertical)" if vertical is None and c["hint"] not in (90, 270) else ""
        ask(f"rotation.{cam}",
            f"A câmera “{cam}” entregou {len(todo)} clipe(s) deitado(s), sem rotação no arquivo. O que faço{cond}?",
            [(90, "Virar 90° horário"), (270, "Virar 90° anti-horário"), ("crop", "Já está em pé: manter e recortar")], sug, why)
    for cam, c in cams.items():
        if c["turned_by_metadata"]:
            notes.append(f"{cam}: {c['turned_by_metadata']} clipe(s) já vêm em pé pela rotação do arquivo, não precisa virar")

    if edit.get("accept_suggested"):
        rest = []
        for q in qs:
            if q["suggested"] is None:
                rest.append(q)
            elif q["id"].startswith("rotation."):
                ans["rotation"][q["id"].split(".", 1)[1]] = q["suggested"]
            else:
                ans[q["id"]] = q["suggested"]
        qs = rest
    return {"answers": ans, "questions": qs, "material": public_summary(an), "notes": notes, "analysis": an}


def _explicit_rotation_paths(edit: dict[str, Any]) -> list[str]:
    """Clips whose every use already says how to frame it."""
    uses: dict[str, list[bool]] = {}
    shots = edit.get("shots") or []
    for x in [*shots, *(c for r in edit.get("overlays") or [] for c in r.get("clips") or []),
              *(a for s in shots for a in s.get("alternates") or [])]:
        if x.get("path"):
            said = any(x.get(k) is not None for k in ("rotation_deg", "rotate_horizontal", "subject_x", "reframe_x"))
            uses.setdefault(config.local_path(str(x["path"])), []).append(said or edit.get("rotate_horizontal") is not None)
    return [p for p, v in uses.items() if all(v)]


def apply(edit: dict[str, Any], brief: dict[str, Any]) -> dict[str, Any]:
    """Edit spec with the brief's answers written into it (format, FPS and per-camera rotation)."""
    ans = brief["answers"]
    aspect = ans["aspect"]
    res = ans["resolution"]
    size = list(res) if isinstance(res, list) else list(SIZES[res][aspect])
    if (size[0] > size[1]) != (ASPECTS[aspect][0] > ASPECTS[aspect][1]) and size[0] != size[1]:
        raise ValueError(f"resolution {size[0]}x{size[1]} não combina com o formato {aspect}")
    out = {**edit, "aspect": aspect, "resolution": size}
    if ans.get("fps"):
        out["fps"] = ans["fps"]
    turn = {i.path: ans["rotation"][cam] for cam, c in brief["analysis"]["cameras"].items()
            if cam in ans["rotation"] for i in c["to_decide"]}

    def fix(x: dict[str, Any]) -> dict[str, Any]:
        t = turn.get(config.local_path(str(x.get("path") or "")))
        if t is None or any(x.get(k) is not None for k in ("rotation_deg", "rotate_horizontal")):
            return x
        return {**x, "rotate_horizontal": False} if t in ("crop", 0) else {**x, "rotation_deg": float(t)}

    out["shots"] = [{**fix(s), **({"alternates": [fix(a) for a in s["alternates"]]} if s.get("alternates") else {})}
                    for s in edit.get("shots") or []]
    if edit.get("overlays"):
        out["overlays"] = [{**r, "clips": [fix(c) for c in r.get("clips") or []]} for r in edit["overlays"]]
    return out


def pending_payload(brief: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "needs_brief",
        "built": False,
        "questions": brief["questions"],
        "known": {k: v for k, v in brief["answers"].items() if v not in (None, {})},
        "material": brief["material"],
        "notes": brief["notes"],
        "next": "Nada foi montado. Pergunte ao editor numa única mensagem curta (com as sugestões) e chame de novo com "
                "edit['brief']={'aspect','resolution','fps','captions','rotation':{'<câmera>':90|270|'crop'}}. "
                "Use edit['accept_suggested']=true só se o editor disser para seguir com o sugerido.",
    }
