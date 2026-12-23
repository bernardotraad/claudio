"""claudio.knowledge.recipes — Markdown editorial recipes loaded on demand (zero prompt bloat)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from claudio import config

BUILTIN_DIR = Path(__file__).parent / "receitas"


def user_dir() -> Path:
    custom = config.env("RECIPES")
    if custom:
        return Path(config.local_path(os.path.expanduser(str(custom))))
    return config.CONFIG_DIR / "receitas"


_key = config.slug


def _find(name: str) -> str | None:
    """Key of an existing recipe; also accepts the accent-mangled names older versions saved."""
    files = _all_files()
    old = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-")
    return next((k for k in ("_comum" if _key(name) == "comum" else _key(name), old) if k in files), None)


def body_of(name: str) -> str:
    """The recipe's own text, without the shared rules appended."""
    key = _find(name)
    if not key:
        raise KeyError(f"Receita não encontrada: {name}")
    return parse_recipe(_all_files()[key][0].read_text(encoding="utf-8"))[1]


def parse_recipe(markdown: str) -> tuple[dict[str, Any], str]:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", markdown, re.S)
    if not m:
        return {}, markdown
    meta: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if ":" not in line or line.strip().startswith("#"):
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if v.startswith(("[", "{")):
            try:
                meta[k] = json.loads(v)
                continue
            except ValueError:
                pass
        meta[k] = v.strip('"').strip("'")
    return meta, m.group(2).strip()


def sections(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    cur = "_intro"
    buf: list[str] = []
    for line in body.splitlines():
        m = re.match(r"^##\s+(.+)$", line)
        if m:
            if buf:
                out[cur] = "\n".join(buf).strip()
            cur = _key(m.group(1))
            buf = [line]
        else:
            buf.append(line)
    if buf:
        out[cur] = "\n".join(buf).strip()
    return out


def _all_files() -> dict[str, tuple[Path, str]]:
    found: dict[str, tuple[Path, str]] = {}
    if BUILTIN_DIR.is_dir():
        for p in sorted(BUILTIN_DIR.glob("*.md")):
            found[_key(p.stem)] = (p, "embutida")
    ud = user_dir()
    if ud.is_dir():
        for p in sorted(ud.glob("*.md")):
            found[_key(p.stem)] = (p, "editor")
    return found


def listing() -> list[dict[str, Any]]:
    out = []
    for key, (p, origin) in sorted(_all_files().items()):
        if key.startswith("_"):
            continue
        meta, _ = parse_recipe(p.read_text(encoding="utf-8"))
        out.append({
            "nome": meta.get("nome") or key,
            "titulo": meta.get("titulo") or key,
            "quando": meta.get("quando") or "",
            "padroes": meta.get("padroes") or {},
            "botao": meta.get("botao"),
            "origem": origin,
        })
    return out


def load(name: str, section: str | None = None) -> dict[str, Any]:
    files = _all_files()
    key = _find(name)
    if not key:
        raise KeyError(f"Receita não encontrada: {name} (disponíveis: {', '.join(k for k in files if not k.startswith('_'))})")
    p, origin = files[key]
    meta, body = parse_recipe(p.read_text(encoding="utf-8"))
    comum_body = ""
    if key != "_comum" and "_comum" in files:
        _, comum_body = parse_recipe(files["_comum"][0].read_text(encoding="utf-8"))

    if section:
        sk = _key(section)
        s_map = {**sections(comum_body), **sections(body)}
        hit = next((v for k, v in s_map.items() if sk in k), None)
        if not hit:
            raise KeyError(f"Seção '{section}' não encontrada em '{name}' (disponíveis: {', '.join(s_map)})")
        text = hit
    else:
        text = body + ("\n\n---\n\n" + comum_body if comum_body else "")

    return {"nome": meta.get("nome") or key, "meta": meta, "origem": origin, "text": text}


def save(name: str, markdown: str) -> dict[str, Any]:
    meta, body = parse_recipe(markdown)
    missing = [k for k in ("nome", "titulo", "quando") if not meta.get(k)]
    if missing or not body.strip():
        raise ValueError("Frontmatter inválido ou corpo vazio: falta " + ", ".join(missing))
    key = _key(name)
    if not key:
        raise ValueError(f"nome de receita inválido: {name!r}")
    d = user_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{key}.md"
    p.write_text(markdown if markdown.endswith("\n") else markdown + "\n", encoding="utf-8")
    return {"saved": config.nle_path(p), "nome": key, "sections": list(sections(body))}
