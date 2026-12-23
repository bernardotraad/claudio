"""claudio.media.describe — 2×2 multi-frame visual curation via local Ollama VLM (gemma4:12b on RTX 3060).

Why 2×2 instead of 1 middle frame:
  A single frozen frame hides camera shake, AF hunting, blinking, and dead action. Sending a crisp
  2×2 contact tile (start · 33% · 66% · end) lets `gemma4:12b` (think=false, num_ctx=4096, zero API
  credits) judge real subject focus, stability across the stretch, framing scale, visible action,
  and an editorial score (1 = unusable/prep/blurry .. 5 = hero shot).

Results cache per (clip_id, model, rotation, stretch) in `JobStore.blob_dir(clip_id)/vlm_v2.json`
and are written into `JobStore.logs` with `source='vlm_local'` and `rating=nota_editorial`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw

from claudio import config
from claudio.extras import ollama_wol
from claudio.media import visual
from claudio.media.store import JobStore

VLM_SOURCE = "vlm_local"
MAX_STRETCH_S = 10.0

VLM_PROMPT = (
    "Você é assistente de edição decupando material bruto para um editor exigente. "
    "A imagem mostra 4 quadros em ordem cronológica (1=início, 2=33%, 3=66%, 4=fim) de UM mesmo trecho de vídeo. "
    "Responda em português do Brasil (pt-BR), em JSON estrito:\n"
    "- descricao: frase curta e objetiva do que aparece e da ação acontecendo entre os quadros 1 e 4. "
    "Descreva SOMENTE o que está visível; se não houver pessoa visível, diga explicitamente e marque pessoas_visiveis=false (NUNCA invente alguém fora de quadro).\n"
    "- enquadramento: 'aberto' (ambiente/corpo inteiro), 'medio' (cintura/peito), 'close' (rosto/expressão) ou 'detalhe' (mãos/objeto/textura).\n"
    "- luz: 'dia' (externa diurna), 'noite' (externa noturna), 'palco' (APENAS show/banda/teatro com plateia ou luz cênica) ou 'interna' (estúdio, ring light, LED, escritório, casa, loja).\n"
    "- foco_sujeito: 'nitido' (assunto principal bem focado), 'ok' ou 'desfocado' (sujeito fora de foco mesmo que o fundo esteja nítido).\n"
    "- estabilidade: 'cravado' (tripé/estático), 'movimento_intencional' (pan/travelling suave), 'tremido' (balanço/solavanco visível entre 1–4) ou 'preparacao_camera' (câmera subindo/descendo, apontando pro chão, ajustando enquadramento).\n"
    "- acao: o que muda do quadro 1 para o 4 (ex.: 'sorri olhando pra câmera', 'mão ajusta lente', 'plano estático sem ação').\n"
    "- nota_editorial: inteiro 1 a 5 (1=lixo/preparação/desfocado/tremido, 2=fraco, 3=cobertura ok, 4=muito bom, 5=hero shot / plano de ouro).\n"
    "- melhor_quadro: 1, 2, 3 ou 4.\n"
    "IMPORTANTE: o material pode estar gravado em perfil log (imagem lavada/sem contraste) — isso NÃO é defeito e NÃO deve baixar a nota."
)

VLM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "descricao", "enquadramento", "lugar", "luz",
        "foco_sujeito", "estabilidade", "acao", "pessoas_visiveis", "nota_editorial", "melhor_quadro",
    ],
    "properties": {
        "descricao": {"type": "string"},
        "enquadramento": {"type": "string", "enum": ["aberto", "medio", "close", "detalhe"]},
        "lugar": {"type": "string"},
        "luz": {"type": "string", "enum": ["dia", "noite", "palco", "interna"]},
        "foco_sujeito": {"type": "string", "enum": ["nitido", "ok", "desfocado"]},
        "estabilidade": {"type": "string", "enum": ["cravado", "movimento_intencional", "tremido", "preparacao_camera"]},
        "acao": {"type": "string"},
        "pessoas_visiveis": {"type": "boolean"},
        "nota_editorial": {"type": "integer", "minimum": 1, "maximum": 5},
        "melhor_quadro": {"type": "integer", "minimum": 1, "maximum": 4},
    },
}


def build_2x2_strip(
    path: str | Path,
    start_s: float,
    end_s: float,
    *,
    user_rotation: int = 0,
    tile_w: int = 480,
) -> Image.Image:
    """Build a crisp 2×2 chronological strip (1=in, 2=33%, 3=66%, 4=out) of a video stretch."""
    span = max(end_s - start_s, 0.2)
    margin = min(0.12, span * 0.08)
    ts = [
        start_s + margin,
        start_s + span * 0.35,
        start_s + span * 0.65,
        max(start_s + margin, end_s - margin),
    ]
    tiles: list[Image.Image] = []
    fnt = visual._font(16)
    for k, t in enumerate(ts, 1):
        im = visual.grab(path, t, width=tile_w, user_rotation=user_rotation)
        dr = ImageDraw.Draw(im)
        lab = f" {k} · {t:.2f}s "
        bb = dr.textbbox((0, 0), lab, font=fnt)
        dr.rectangle([4, 4, bb[2] + 10, bb[3] + 8], fill=(0, 0, 0))
        dr.text((7, 5), lab, fill=(255, 225, 60), font=fnt)
        tiles.append(im)
    w, h = tiles[0].size
    grid = Image.new("RGB", (w * 2, h * 2), (16, 16, 16))
    for i, im in enumerate(tiles):
        grid.paste(im.resize((w, h)), ((i % 2) * w, (i // 2) * h))
    return grid


def _clip_stretches(clip: dict[str, Any], max_len: float = MAX_STRETCH_S) -> list[tuple[float, float]]:
    dur = float(clip["info"].duration or 0.0)
    if dur <= 0.4:
        return []
    cuts = sorted(c for c in ((clip.get("picture") or {}).get("cuts_sec") or []) if 0.5 < c < dur - 0.5)
    bounds = [0.0, *cuts, dur]
    out: list[tuple[float, float]] = []
    for a, b in zip(bounds, bounds[1:]):
        if b - a < 0.8:
            continue
        if b - a <= max_len:
            out.append((round(a, 2), round(b, 2)))
        else:
            n = int(np.ceil((b - a) / max_len))
            step = (b - a) / n
            for k in range(n):
                out.append((round(a + k * step, 2), round(min(b, a + (k + 1) * step), 2)))
    return out


def _clean_vlm_tags(seen: dict[str, Any]) -> list[str]:
    tags = ["vlm_local"]
    for k in ("enquadramento", "luz", "foco_sujeito", "estabilidade"):
        v = seen.get(k)
        if v:
            tags.append(str(v))
    lugar = str(seen.get("lugar") or "").strip().lower()
    if lugar and len(lugar) <= 32:
        tags.append(lugar)
    if not seen.get("pessoas_visiveis", True):
        tags.append("sem_pessoas")
    rating = int(seen.get("nota_editorial") or 3)
    if rating >= 4:
        tags.append("hero")
    elif rating <= 2:
        tags.append("descartar")
    return tags


def describe_clip_vlm(
    store: JobStore,
    clip: dict[str, Any],
    *,
    model: str | None = None,
    force: bool = False,
    evaluator: Callable[[bytes, str, dict[str, Any]], dict[str, Any]] | None = None,
    progress: Callable[[int, int, str], None] = lambda *_: None,
) -> dict[str, Any]:
    """Curate every stretch of one clip with a 2×2 VLM assessment and save structured logs to JobStore."""
    info = clip["info"]
    if not info.has_video or info.is_still:
        return {"clip": clip["name"], "stretches": 0, "skipped": "sem vídeo"}
    segs = _clip_stretches(clip)
    if not segs:
        return {"clip": clip["name"], "stretches": 0, "skipped": "clipe curto demais"}

    mdl = model or ollama_wol.default_model("vlm")
    bdir = store.blob_dir(clip["clip_id"])
    cache_p = bdir / "vlm_v2.json"
    try:
        vcache: dict[str, Any] = json.loads(cache_p.read_text(encoding="utf-8")) if cache_p.is_file() else {}
    except ValueError:
        vcache = {}

    ask_fn = evaluator or (lambda img_b, pr, sc: ollama_wol.vision_json(img_b, pr, sc, model=mdl, ctx=4096))
    rot = int(info.user_rotation) % 360
    clk = info.clock()

    evaluated: list[dict[str, Any]] = []
    logs: list[tuple[float, float, str, list[str], int]] = []
    vlm_error: str | None = None
    for i, (a, b) in enumerate(segs):
        progress(i, len(segs), f"trecho {i + 1}/{len(segs)}")
        key = f"{mdl}|r{rot}|{a:.2f}|{b:.2f}"
        known = vcache.get(key)
        seen = None if force else known
        if seen is None and vlm_error is None:
            try:
                grid = build_2x2_strip(info.path, a, b, user_rotation=rot)
                jpeg = visual.to_jpeg(grid, quality=85, max_side=1280)
                seen = ask_fn(jpeg, VLM_PROMPT, VLM_SCHEMA)
                if seen and seen.get("descricao"):
                    vcache[key] = seen
            except Exception as e:
                vlm_error = f"{type(e).__name__}: {e}"
        # Machine went offline half-way: what was already seen before still counts
        seen = seen or (known if vlm_error else None)
        if not seen or not seen.get("descricao"):
            continue
        rating = max(1, min(5, int(seen.get("nota_editorial") or 3)))
        tags = _clean_vlm_tags(seen)
        summary = (
            f"{str(seen['descricao']).strip().rstrip('.')} "
            f"[{seen.get('enquadramento', '?')} · {seen.get('foco_sujeito', '?')} · {seen.get('estabilidade', '?')} · ★{rating}/5]"
        )
        if seen.get("acao"):
            summary += f" · ação: {str(seen['acao']).strip()}"
        logs.append((a, b, summary, tags, rating))
        evaluated.append({"s": a, "e": b, "rating": rating, **seen})

    # Old vlm_local lines go only now, and only where there is something to put in their place
    with store.tx() as conn:
        if not vlm_error:
            conn.execute("DELETE FROM logs WHERE clip_id = ? AND source = ?", (clip["clip_id"], VLM_SOURCE))
        for a, b, *_ in logs:
            conn.execute(
                "DELETE FROM logs WHERE clip_id = ? AND source = ? AND start_s < ? AND end_s > ?",
                (clip["clip_id"], VLM_SOURCE, b - 0.01, a + 0.01),
            )
    for a, b, summary, tags, rating in logs:
        store.add_log(clip["clip_id"], a, b, summary, tags=tags, rating=rating, tc_in=clk.tc(clk.frame(a, "floor")), source=VLM_SOURCE)

    if vcache:
        cache_p.write_text(json.dumps(vcache, ensure_ascii=False, indent=1), encoding="utf-8")

    heroes = [e for e in evaluated if e["rating"] >= 4]
    rejected = [e for e in evaluated if e["rating"] <= 2 or e.get("foco_sujeito") == "desfocado" or e.get("estabilidade") in ("tremido", "preparacao_camera")]
    return {
        "clip": clip["name"],
        "clip_id": clip["clip_id"],
        "nle_path": clip["nle_path"],
        "stretches": len(evaluated),
        "heroes": len(heroes),
        "rejected": len(rejected),
        "sample": evaluated[:3],
        **({"vlm_error": vlm_error} if vlm_error else {}),
    }


def describe_job(
    store: JobStore,
    *,
    clip_ids: list[str] | None = None,
    model: str | None = None,
    wake: bool = True,
    force: bool = False,
    evaluator: Callable[[bytes, str, dict[str, Any]], dict[str, Any]] | None = None,
    progress: Callable[[float, str], None] = lambda *_: None,
) -> dict[str, Any]:
    """Wake the RTX 3060 desktop if configured, check VRAM, and curate all indexed video clips in `store`."""
    mdl = model or ollama_wol.default_model("vlm")
    wake_note: str | None = None
    gpu_warn: str | None = None

    if evaluator is None:
        if wake:
            progress(0.0, "conferindo desktop RTX 3060 (Ollama)…")
            ok, wake_note = ollama_wol.ensure_online(lambda frac, line: progress(frac * 0.1, line))
            if not ok:
                return {"ok": False, "engine": mdl, "error": wake_note, "results": []}
        elif not ollama_wol.is_alive():
            return {"ok": False, "engine": mdl, "error": "Ollama offline e wake=False", "results": []}
        if not ollama_wol.loaded(mdl):
            progress(0.1, f"carregando {mdl} na RTX 3060 (até ~60 s na 1ª vez)…")

    clips = [c for c in store.list_clips(indexed_only=True) if c["info"].has_video and not c["info"].is_still]
    if clip_ids:
        want = set(clip_ids)
        clips = [c for c in clips if c["clip_id"] in want]

    results: list[dict[str, Any]] = []
    for k, c in enumerate(clips):
        head = f"{c['name']} ({k + 1}/{len(clips)})"
        progress(0.1 + 0.9 * (k / max(len(clips), 1)), head)
        try:
            r = describe_clip_vlm(
                store, c, model=mdl, force=force, evaluator=evaluator,
                progress=lambda i, n, ln, k=k, head=head: progress(
                    0.1 + 0.9 * ((k + i / max(n, 1)) / max(len(clips), 1)),
                    f"{head} · {ln}",
                ),
            )
            results.append(r)
        except Exception as e:
            results.append({"clip": c["name"], "error": str(e)})
        if k == 0 and evaluator is None:
            gpu_warn = ollama_wol.gpu_check(mdl)

    progress(1.0, f"{len(results)} clipes decupados ({mdl})")
    return {
        "ok": True,
        "engine": mdl,
        "wake_note": wake_note,
        "gpu_warning": gpu_warn,
        "clips_curated": len(results),
        "total_heroes": sum(int(r.get("heroes") or 0) for r in results),
        "total_rejected": sum(int(r.get("rejected") or 0) for r in results),
        "results": results,
    }
