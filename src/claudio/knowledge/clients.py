"""claudio.knowledge.clients — per-client profiles stored in the Obsidian vault or local clients dir."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

from claudio import config

JSON_START = "<!-- claudio:profile:start -->"
JSON_END = "<!-- claudio:profile:end -->"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-")


def list_clients() -> list[str]:
    d = config.clients_dir()
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.md") if p.name.lower() != "readme.md")


def load_client(name: str) -> dict[str, Any] | None:
    d = config.clients_dir()
    if not d.is_dir():
        return None
    slug = _slug(name)
    cand = next((p for p in d.glob("*.md") if _slug(p.stem) == slug), None)
    if not cand:
        return None
    txt = cand.read_text(encoding="utf-8")
    m = re.search(rf"{re.escape(JSON_START)}\s*```json\s*(.*?)\s*```\s*{re.escape(JSON_END)}", txt, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            data.setdefault("name", cand.stem)
            data["_file"] = config.nle_path(cand)
            return data
        except ValueError:
            pass
    return {"name": cand.stem, "raw_markdown": txt[:4000], "_file": config.nle_path(cand)}


def detect_client_for_path(path: str | Path) -> dict[str, Any] | None:
    lp = config.local_path(str(path)).lower()
    for name in sorted(list_clients(), key=len, reverse=True):
        if re.search(r"(^|[^a-z0-9])" + re.escape(name.lower()) + r"([^a-z0-9]|$)", lp):
            return load_client(name)
    return None


def save_client(name: str, updates: dict[str, Any]) -> dict[str, Any]:
    d = config.clients_dir()
    d.mkdir(parents=True, exist_ok=True)
    slug = _slug(name)
    p = d / f"{slug}.md"
    existing = load_client(name) or {"name": name}
    existing.pop("_file", None)
    existing.pop("raw_markdown", None)

    merged = dict(existing)
    for k, v in updates.items():
        if k == "jobs" and isinstance(v, list):
            cur_jobs = list(merged.get("jobs") or [])
            cur_jobs.extend(v)
            merged["jobs"] = cur_jobs
        elif isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = {**merged[k], **v}
        else:
            merged[k] = v

    today = dt.date.today().isoformat()
    block = f"{JSON_START}\n```json\n{json.dumps(merged, indent=2, ensure_ascii=False)}\n```\n{JSON_END}"
    if p.is_file():
        old = p.read_text(encoding="utf-8")
        if JSON_START in old and JSON_END in old:
            new_txt = re.sub(rf"{re.escape(JSON_START)}.*?{re.escape(JSON_END)}", lambda _: block, old, flags=re.S)
        else:
            new_txt = old.rstrip() + "\n\n## Dados do Cláudio\n" + block + "\n"
        new_txt = re.sub(r"^atualizado:.*$", f"atualizado: {today}", new_txt, count=1, flags=re.M)
    else:
        new_txt = (
            f"---\ntipo: cliente\nstatus: ativo\natualizado: {today}\n---\n"
            f"# {name}\n\n## Dados do Cláudio\n{block}\n"
        )
    p.write_text(new_txt, encoding="utf-8")
    merged["_file"] = config.nle_path(p)
    return merged
