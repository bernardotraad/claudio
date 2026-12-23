"""claudio.media.sidecars — Generate human- and agent-readable `<clip>.md` and `_CLAUDIO.md` sidecars from JobStore."""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from claudio.media.store import JobStore


def _fmt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    m, s = divmod(sec, 60.0)
    return f"{int(m):02d}:{s:05.2f}"


def format_clip_markdown(rec: dict[str, Any], words: list[dict[str, Any]], logs: list[dict[str, Any]]) -> str:
    """Format a single indexed clip record into a concise, self-contained Markdown sidecar."""
    info = rec["info"]
    audio = rec.get("audio") or {}
    pic = rec.get("picture") or {}
    speech = rec.get("speech") or {}
    color = info.color

    lines: list[str] = [f"# {info.name}", ""]
    lines.append(f"- **Arquivo:** `{info.nle_path}`")
    lines.append(f"- **Tipo:** `{rec.get('kind', 'unknown')}` · **Duração:** `{info.duration:.2f}s`")
    if info.has_video:
        rot_note = f" (rot={info.rotation}°)" if info.rotation else ""
        lines.append(
            f"- **Vídeo:** `{info.width}×{info.height}`{rot_note} · `{info.fps or '?'}` fps · codec `{info.codec or '?'}`"
        )
    if color:
        cam = f"{color.camera} · " if color.camera else ""
        log_tag = " [LOG]" if color.log else ""
        lines.append(f"- **Cor:** {cam}{color.profile}{log_tag} ({color.confidence})")
    if audio:
        lines.append(
            f"- **Áudio:** piso `{audio.get('noise_floor_db', '?')} dB` · pico `{audio.get('peak_db', '?')} dB` · "
            f"clipping `{audio.get('clipped_ms', 0)} ms` · fala `{int(round(float(audio.get('speech_ratio', 0.0)) * 100))}%`"
        )
    if pic.get("cuts_sec"):
        cuts_s = ", ".join(_fmt_time(c) for c in pic["cuts_sec"][:20])
        lines.append(f"- **Cortes detectados:** {cuts_s}")
    if rec.get("stt_engine"):
        lang = speech.get("language") or "auto"
        lines.append(f"- **STT:** `{rec['stt_engine']}` (`{lang}`, `{len(words)}` palavras)")
    if rec.get("stt_error"):
        lines.append(f"- **Aviso STT:** `{rec['stt_error']}`")

    if logs:
        lines.extend(["", "## Notas e decupagem visual"])
        for lg in logs:
            tags = f" `[{', '.join(lg['tags'])}]`" if lg.get("tags") else ""
            s_val = lg.get("s", lg.get("start_s", 0.0))
            e_val = lg.get("e", lg.get("end_s", s_val))
            lines.append(f"- `{_fmt_time(s_val)}–{_fmt_time(e_val)}` ({lg.get('source', 'nota')}){tags}: {lg['text']}")

    if words:
        lines.extend(["", "## Transcrição"])
        chunk: list[str] = []
        chunk_start = words[0]["s"]
        for i, w in enumerate(words):
            if chunk and (w["s"] - words[i - 1]["e"] > 1.2 or len(chunk) >= 24):
                lines.append(f"- `{_fmt_time(chunk_start)}` {' '.join(chunk)}")
                chunk = []
                chunk_start = w["s"]
            chunk.append(w["w"])
        if chunk:
            lines.append(f"- `{_fmt_time(chunk_start)}` {' '.join(chunk)}")

    lines.append("")
    return "\n".join(lines)


def _sidecar_path(media: Path, name: str, shared: bool) -> Path | None:
    """`<clip>.md`, or `<clip>.<ext>.md` when two media share the name or the short one is the editor's own note."""
    full = media.with_name(media.name + ".md")
    for p in ([full] if shared else [media.with_suffix(".md"), full]):
        if not p.exists():
            return p
        head = p.read_text(encoding="utf-8", errors="replace")[:4000]
        if head.startswith(f"# {name}\n") and "- **Arquivo:** `" in head:
            return p
    return None


def write_sidecars(store: JobStore, *, write_clip_md: bool = True, write_folder_index: bool = True) -> dict[str, Any]:
    """Export `<clip>.md` beside each media file and `_CLAUDIO.md` in each indexed folder."""
    clips = store.list_clips(indexed_only=True)
    by_dir: dict[Path, list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]]] = defaultdict(list)
    written_clips: list[str] = []
    written_folders: list[str] = []
    skipped: list[str] = []
    stems = Counter(str(Path(r["path"]).with_suffix("")).lower() for r in clips)

    for rec in clips:
        cid = rec["clip_id"]
        words = store.get_words(cid)
        logs = store.get_logs(cid)
        p = Path(rec["path"])
        if not p.parent.is_dir():
            skipped.append(rec["name"])
            continue
        by_dir[p.parent].append((rec, words, logs))
        if write_clip_md:
            try:
                md_path = _sidecar_path(p, rec["info"].name, stems[str(p.with_suffix("")).lower()] > 1)
                if not md_path:
                    skipped.append(rec["name"])
                    continue
                md_path.write_text(format_clip_markdown(rec, words, logs), encoding="utf-8")
                written_clips.append(str(md_path))
            except OSError:
                skipped.append(rec["name"])

    if write_folder_index:
        for folder, items in sorted(by_dir.items()):
            lines = [f"# Índice — {folder.name}", "", "| Clipe | Dur. | Formato | Tipo | Resumo |", "|---|---:|---|---|---|"]
            for rec, words, logs in sorted(items, key=lambda x: x[0]["name"].lower()):
                info = rec["info"]
                fmt = f"{info.width}×{info.height}" if info.has_video else "áudio"
                if logs:
                    summary = logs[0]["text"][:90].replace("|", "/")
                elif words:
                    summary = " ".join(w["w"] for w in words[:16])[:90].replace("|", "/")
                else:
                    summary = "—"
                lines.append(f"| `{info.name}` | {info.duration:.1f}s | {fmt} | {rec['kind']} | {summary} |")
            lines.append("")
            idx_path = folder / "_CLAUDIO.md"
            try:
                idx_path.write_text("\n".join(lines), encoding="utf-8")
                written_folders.append(str(idx_path))
            except OSError:
                pass

    return {
        "clips_processed": len(clips),
        "clip_sidecars": len(written_clips),
        "folder_indexes": len(written_folders),
        "skipped": skipped,
        "sample_paths": (written_folders[:3] + written_clips[:5]),
    }
