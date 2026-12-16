"""claudio.timeline.prproj — read-only Premiere Pro .prproj parser.

Used strictly for capabilities Premiere's scripting/UXP APIs do not expose directly:
  1. Reading edited caption tracks (C1) from the saved project.
  2. Reading original <-> proxy media pairs attached in the project.
  3. Measuring house-style editing patterns from finished projects.
"""
from __future__ import annotations

import base64
import gzip
import html
import os
import re
import statistics
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from claudio import config

TICKS = 254016000000
GRAPHIC_NAMES = {"Graphic", "SyntheticCaption", None}


def _load_prproj(prproj: str | Path) -> tuple[ET.Element, dict[str, ET.Element], dict[str, ET.Element], bytes]:
    p = config.local_path(str(prproj))
    raw = Path(p).read_bytes()
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass
    root = ET.fromstring(raw)
    byid: dict[str, ET.Element] = {}
    byuid: dict[str, ET.Element] = {}
    for el in root:
        if el.get("ObjectID"):
            byid[el.get("ObjectID")] = el  # type: ignore[index]
        if el.get("ObjectUID"):
            byuid[el.get("ObjectUID")] = el  # type: ignore[index]
    return root, byid, byuid, raw


def _ref(el: ET.Element | None, byid: dict[str, ET.Element], byuid: dict[str, ET.Element]) -> ET.Element | None:
    if el is None:
        return None
    r = el.get("ObjectRef") or el.get("ObjectURef")
    if not r:
        return None
    return byid.get(r) if r in byid else byuid.get(r)


def read_project_media(prproj: str | Path) -> list[dict[str, str | None]]:
    """Return every [{'original': path, 'proxy': path|None}] referenced in a .prproj."""
    p = config.local_path(str(prproj))
    raw = Path(p).read_bytes()
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass
    paths: list[str] = []
    for m in re.finditer(rb"<ActualMediaFilePath>([^<]+)</ActualMediaFilePath>", raw):
        lp = config.local_path(html.unescape(m.group(1).decode("utf-8", "replace")))
        if lp not in paths and os.path.splitext(lp)[1].lower() in config.MEDIA_EXT:
            paths.append(lp)
    origs = [x for x in paths if not config.is_proxy(x)]
    prox_by_stem: dict[str, list[str]] = {}
    for x in paths:
        if config.is_proxy(x):
            stem = re.sub(r"_proxy$", "", os.path.splitext(os.path.basename(x))[0], flags=re.I).lower()
            prox_by_stem.setdefault(stem, []).append(x)
    out: list[dict[str, str | None]] = []
    for o in origs:
        stem = os.path.splitext(os.path.basename(o))[0].lower()
        cands = prox_by_stem.get(stem, [])
        cam_dir = os.path.basename(os.path.dirname(o)).lower()
        best = next((c for c in cands if cam_dir and cam_dir in c.lower()), cands[0] if cands else None)
        out.append({"original": o, "proxy": best})
    return out


def _caption_text(b64: str) -> str:
    """Extract UTF-8 caption text from Premiere's FormattedTextData FlatBuffer."""
    b = base64.b64decode(b64)
    best = ""
    for i in range(len(b) - 4):
        n = struct.unpack_from("<I", b, i)[0]
        if 0 < n < 2000 and i + 4 + n < len(b) and b[i + 4 + n] == 0:
            try:
                t = b[i + 4 : i + 4 + n].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if t.replace("\n", "").isprintable() and t not in ("AnimationType", "LucidaConsole") and len(t) > len(best):
                best = t
    return best


def read_premiere_captions(prproj: str | Path, sequence: str, track: str = "C1") -> list[dict[str, Any]]:
    """Read caption cues [{'s', 'e', 'text'}] from a saved .prproj sequence."""
    root, byid, byuid, _ = _load_prproj(prproj)
    texts: dict[str | None, str] = {}
    for el in root.iter("FormattedTextData"):
        if el.text and el.text.strip():
            texts[el.get("BinaryHash")] = _caption_text(el.text.strip())
    for seq in (e for e in root if e.tag == "Sequence"):
        nm = seq.find("Name")
        if nm is None or nm.text != sequence:
            continue
        cues: list[dict[str, Any]] = []
        ci = 0
        for tg in seq.iter("TrackGroup"):
            sec = tg.find("Second")
            grp = _ref(sec if sec is not None else tg, byid, byuid)
            if grp is None or "Data" not in grp.tag:
                continue
            for tr in grp.iter("Track"):
                t = _ref(tr, byid, byuid)
                if t is None:
                    continue
                ci += 1
                if f"C{ci}" != track:
                    continue
                for it in t.iter("TrackItem"):
                    item = _ref(it, byid, byuid)
                    if item is None or item.find(".//End") is None:
                        continue
                    st = item.find(".//Start")
                    blk = _ref(item.find(".//BlockVectorItem"), byid, byuid)
                    ftd = blk.find("FormattedTextData") if blk is not None else None
                    cues.append({
                        "s": round((int(st.text) if st is not None and st.text else 0) / TICKS, 3),
                        "e": round(int(item.find(".//End").text or 0) / TICKS, 3),  # type: ignore[union-attr]
                        "text": texts.get(ftd.get("BinaryHash"), "") if ftd is not None else "",
                    })
        return sorted(cues, key=lambda c: c["s"])
    raise KeyError(f"Sequência não encontrada no .prproj: {sequence}")


def write_srt(cues: list[dict[str, Any]], out_path: str | Path) -> Path:
    def ts(t: float) -> str:
        t = max(t, 0.0)
        h, r = divmod(t, 3600)
        m, s = divmod(r, 60)
        ms = int(round((s % 1) * 1000))
        if ms >= 1000:
            s += 1
            ms = 0
        return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{ms:03d}"

    p = Path(config.local_path(str(out_path)))
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"{k}\n{ts(c['s'])} --> {ts(c['e'])}\n{c['text']}\n" for k, c in enumerate(cues, 1))
    p.write_text(body, encoding="utf-8-sig")
    return p


def _sequence_items(seq: ET.Element, byid: dict[str, ET.Element], byuid: dict[str, ET.Element]) -> list[dict[str, Any]]:
    rows = []
    for tg in seq.iter("TrackGroup"):
        sec = tg.find("Second")
        grp = _ref(sec if sec is not None else tg, byid, byuid)
        if grp is None:
            continue
        kind = "V" if "Video" in grp.tag else "A" if "Audio" in grp.tag else "C"
        for ti, tr in enumerate(grp.iter("Track")):
            track = _ref(tr, byid, byuid)
            if track is None:
                continue
            for it in track.iter("TrackItem"):
                item = _ref(it, byid, byuid)
                if item is None:
                    continue
                st, en = item.find(".//Start"), item.find(".//End")
                if en is None or not en.text:
                    continue
                st_t = int(st.text) if st is not None and st.text else 0
                name, cin, cout = None, None, None
                sub = _ref(item.find(".//SubClip"), byid, byuid)
                if sub is not None:
                    clip = _ref(sub.find(".//Clip"), byid, byuid)
                    mc = _ref(sub.find(".//MasterClip"), byid, byuid)
                    nm = mc.find(".//Name") if mc is not None else None
                    name = nm.text if nm is not None else None
                    if clip is not None:
                        ip, op = clip.find(".//InPoint"), clip.find(".//OutPoint")
                        cin = int(ip.text) / TICKS if ip is not None and ip.text else None
                        cout = int(op.text) / TICKS if op is not None and op.text else None
                rows.append({
                    "track": f"{kind}{ti + 1}",
                    "start": round(st_t / TICKS, 3),
                    "end": round(int(en.text) / TICKS, 3),
                    "clip": name,
                    "src_in": round(cin, 3) if cin is not None else None,
                    "src_out": round(cout, 3) if cout is not None else None,
                })
    return sorted(rows, key=lambda r: ("VAC".index(r["track"][0]), int(r["track"][1:]), r["start"]))


def list_sequences(prproj: str | Path) -> list[dict[str, Any]]:
    root, byid, byuid, _ = _load_prproj(prproj)
    out = []
    for seq in (e for e in root if e.tag == "Sequence"):
        nm = seq.find("Name")
        rows = _sequence_items(seq, byid, byuid)
        if rows:
            out.append({
                "name": nm.text if nm is not None else "",
                "duration": max(r["end"] for r in rows),
                "items": len(rows),
                "tracks": sorted({r["track"] for r in rows}),
            })
    return out


def edit_patterns(prproj: str | Path, sequence: str) -> dict[str, Any]:
    root, byid, byuid, _ = _load_prproj(prproj)
    rows = None
    for seq in (e for e in root if e.tag == "Sequence"):
        nm = seq.find("Name")
        if nm is not None and nm.text == sequence:
            rows = _sequence_items(seq, byid, byuid)
            break
    if rows is None:
        raise KeyError(f"Sequência não encontrada: {sequence}")
    dur = max((r["end"] for r in rows), default=0.0)
    v = [r for r in rows if r["track"].startswith("V") and r["clip"] not in GRAPHIC_NAMES]
    v1 = [r for r in v if r["track"] == "V1"]
    is_still = lambda r: os.path.splitext(r["clip"] or "")[1].lower() in config.STILL_EXT
    upper = [r for r in v if r["track"] != "V1" and r["clip"] != "Adjustment Layer" and not is_still(r)]
    lens = [r["end"] - r["start"] for r in v1]
    ulens = [r["end"] - r["start"] for r in upper]
    return {
        "sequence": sequence,
        "duration_s": round(dur, 2),
        "spine_v1_shots": len(v1),
        "spine_v1_median_s": round(statistics.median(lens), 2) if lens else None,
        "broll_shots": len(upper),
        "broll_median_s": round(statistics.median(ulens), 2) if ulens else None,
        "broll_coverage_pct": round(100.0 * sum(ulens) / dur, 1) if dur else 0.0,
    }
