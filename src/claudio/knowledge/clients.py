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


_slug = config.slug


def _file_of(name: str) -> Path | None:
    """The client's own file, whatever way the editor spelled it."""
    d = config.clients_dir()
    if not d.is_dir():
        return None
    old = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-")  # name used by older versions
    files = sorted(p for p in d.glob("*.md") if p.name.lower() != "readme.md")
    return next((p for p in files if _slug(p.stem) == _slug(name)), None) or next((p for p in files if p.stem == old), None)


def list_clients() -> list[str]:
    d = config.clients_dir()
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.md") if p.name.lower() != "readme.md")


def load_client(name: str) -> dict[str, Any] | None:
    cand = _file_of(name)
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
        except ValueError as e:
            return {"name": cand.stem, "raw_markdown": txt[:4000], "_file": config.nle_path(cand), "json_error": str(e)}
    return {"name": cand.stem, "raw_markdown": txt[:4000], "_file": config.nle_path(cand)}


def detect_client_for_path(path: str | Path) -> dict[str, Any] | None:
    parts = ["-" + re.sub(r"[-_]+", "-", _slug(p)) + "-" for p in re.split(r"[\\/]", config.local_path(str(path)))]
    for name in sorted(list_clients(), key=len, reverse=True):
        key = re.sub(r"[-_]+", "-", _slug(name)).strip("-")
        if key and any(f"-{key}-" in p for p in parts):
            return load_client(name)
    return None


def save_client(name: str, updates: dict[str, Any]) -> dict[str, Any]:
    d = config.clients_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = _file_of(name) or d / f"{_slug(name) or 'cliente'}.md"
    existing = load_client(name) or {"name": name}
    if existing.get("json_error"):
        raise ValueError(f"O bloco de dados de {p.name} está com JSON inválido ({existing['json_error']}). Corrija à mão: salvar agora apagaria o perfil.")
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
