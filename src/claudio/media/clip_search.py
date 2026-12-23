"""claudio.media.clip_search — CLIP ViT-B/16 ONNX visual search & Match Similar (CPU, zero PyTorch).

Reuses color thumbnails saved during indexing (`thumbs.rgb` inside JobStore.blob_dir) and caches
float16 CLIP embeddings per (clip_id, user_rotation). Falls back gracefully with a clear hint when
optional dependencies (`onnxruntime`, `tokenizers`, `huggingface-hub`) are not installed.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from claudio import config
from claudio.media import visual
from claudio.media.indexer import THUMB_STEP
from claudio.media.probe import MediaInfo, probe_media
from claudio.media.store import JobStore

REPO = "Xenova/clip-vit-base-patch16"
VERSION = 1
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)
_lock = threading.Lock()
_models: dict[str, Any] = {}


def is_available() -> bool:
    try:
        import huggingface_hub  # noqa: F401
        import onnxruntime  # noqa: F401
        import tokenizers  # noqa: F401
        return True
    except ImportError:
        return False


def _sessions() -> dict[str, Any]:
    with _lock:
        if not _models:
            try:
                import onnxruntime as ort
                from huggingface_hub import hf_hub_download
                from tokenizers import Tokenizer
            except ImportError as e:
                raise RuntimeError(
                    "Busca visual CLIP requer dependências opcionais: "
                    "`uv pip install onnxruntime tokenizers huggingface-hub`"
                ) from e
            opt = ort.SessionOptions()
            opt.intra_op_num_threads = max(1, (os.cpu_count() or 4) - 1)
            prov = ["CPUExecutionProvider"]
            _models["vision"] = ort.InferenceSession(
                hf_hub_download(REPO, "onnx/vision_model.onnx"), opt, providers=prov
            )
            _models["text"] = ort.InferenceSession(
                hf_hub_download(REPO, "onnx/text_model.onnx"), opt, providers=prov
            )
            _models["tok"] = Tokenizer.from_file(hf_hub_download(REPO, "tokenizer.json"))
        return _models


def _prep(img: Image.Image) -> np.ndarray:
    img = img.convert("RGB")
    w, h = img.size
    s = 224 / max(min(w, h), 1)
    img = img.resize((max(224, round(w * s)), max(224, round(h * s))), Image.Resampling.BICUBIC)
    w, h = img.size
    left, top = (w - 224) // 2, (h - 224) // 2
    arr = (np.asarray(img.crop((left, top, left + 224, top + 224)), np.float32) / 255.0 - MEAN) / STD
    return arr.transpose(2, 0, 1)


def embed_images(imgs: list[Image.Image], batch: int = 16) -> np.ndarray:
    if not imgs:
        return np.zeros((0, 512), np.float32)
    m = _sessions()
    out = []
    for i in range(0, len(imgs), batch):
        x = np.stack([_prep(im) for im in imgs[i : i + batch]])
        out.append(m["vision"].run(None, {"pixel_values": x})[0])
    e = np.concatenate(out)
    return e / np.maximum(np.linalg.norm(e, axis=1, keepdims=True), 1e-9)


def embed_text(query: str) -> np.ndarray:
    m = _sessions()
    ids = m["tok"].encode(query).ids
    if len(ids) > 77:
        ids = ids[:76] + ids[-1:]  # the end token is where CLIP reads the sentence
    e = m["text"].run(None, {"input_ids": np.array([ids], np.int64)})[0][0]
    return e / max(float(np.linalg.norm(e)), 1e-9)


def load_thumbs(store: JobStore, clip: dict[str, Any]) -> tuple[list[float], list[Image.Image]]:
    """Load cached RGB thumbnails from JobStore.blob_dir, applying clip's user_rotation if set."""
    info: MediaInfo = clip["info"]
    bdir = store.blob_dir(clip["clip_id"])
    raw_p = bdir / "thumbs.rgb"
    pic = clip.get("picture") or {}
    sz = pic.get("thumb_size")
    if raw_p.is_file() and sz and len(sz) == 2:
        tw, th = int(sz[0]), int(sz[1])
        stride = tw * th * 3
        data = raw_p.read_bytes()
        n = len(data) // stride
        if n > 0:
            rot = int(info.user_rotation) % 360
            ims: list[Image.Image] = []
            for k in range(n):
                im = Image.frombytes("RGB", (tw, th), data[k * stride : (k + 1) * stride])
                if rot:
                    im = im.rotate(-rot, expand=True)
                ims.append(im)
            ts = [min(info.duration, k * THUMB_STEP) for k in range(n)]
            return ts, ims
    if not info.has_video or info.is_still or info.duration <= 0:
        return [], []
    n = max(1, int(info.duration // THUMB_STEP) + 1)
    pairs = visual.grab_many(info.path, 0.0, info.duration, min(n, 48), width=256, user_rotation=info.user_rotation)
    return [t for t, _ in pairs], [im for _, im in pairs]


def embed_clip(store: JobStore, clip: dict[str, Any], force: bool = False) -> dict[str, Any]:
    info: MediaInfo = clip["info"]
    rot = int(info.user_rotation) % 360
    cache_p = store.blob_dir(clip["clip_id"]) / f"clip_v{VERSION}{f'_r{rot}' if rot else ''}.npz"
    if cache_p.is_file() and not force:
        z = np.load(cache_p)
        return {"times": z["times"].tolist(), "emb": z["emb"].astype(np.float32)}
    ts, ims = load_thumbs(store, clip)
    emb = embed_images(ims) if ims else np.zeros((0, 512), np.float32)
    np.savez_compressed(cache_p, times=np.array(ts, np.float32), emb=emb.astype(np.float16))
    return {"times": ts, "emb": emb}


def _rank(
    store: JobStore,
    clips: list[dict[str, Any]],
    q: np.ndarray,
    *,
    top: int = 8,
    min_gap: float = 6.0,
    skip: tuple[str, float] | None = None,
    per_clip: int | None = None,
) -> list[dict[str, Any]]:
    hits: list[tuple[float, dict[str, Any], float, np.ndarray, list[float]]] = []
    failed: list[Exception] = []
    for c in clips:
        try:
            e = embed_clip(store, c)
        except Exception as exc:  # one offline clip must not kill the whole search
            failed.append(exc)
            continue
        if not len(e["times"]):
            continue
        sim = e["emb"] @ q
        for k in np.argsort(-sim)[: max(top, 4) + (3 if skip else 0)]:
            t = float(e["times"][k])
            if skip and c["path"] == skip[0] and abs(t - skip[1]) < min_gap:
                continue
            hits.append((float(sim[k]), c, t, sim, e["times"]))
    if failed and len(failed) == len(clips):
        raise failed[0]
    hits.sort(key=lambda h: -h[0])
    out: list[dict[str, Any]] = []
    for score, c, t, sim, times in hits:
        if any(o["path"] == c["path"] and abs(o["peak"] - t) < min_gap for o in out):
            continue
        if per_clip and sum(o["path"] == c["path"] for o in out) >= per_clip:
            continue
        k = int(np.argmin(np.abs(np.array(times) - t)))
        a = b = k
        while a > 0 and sim[a - 1] >= score - 0.02:
            a -= 1
        while b < len(times) - 1 and sim[b + 1] >= score - 0.02:
            b += 1
        out.append({
            "clip_id": c["clip_id"],
            "clip": c["name"],
            "path": c["path"],
            "nle_path": c["nle_path"],
            "peak": round(t, 2),
            "start": round(max(0.0, times[a] - THUMB_STEP / 2), 2),
            "end": round(min(times[b] + THUMB_STEP / 2, c["info"].duration or float("inf")), 2),
            "score": round(score, 3),
            "rotation": int(c["info"].user_rotation) % 360,
        })
        if len(out) >= top:
            break
    return out


def search_visual(store: JobStore, query: str, top: int = 8, min_gap: float = 6.0) -> list[dict[str, Any]]:
    """Find moments across indexed video clips matching an English visual description."""
    clips = [c for c in store.list_clips(indexed_only=True) if c["info"].has_video and not c["info"].is_still]
    if not clips:
        return []
    return _rank(store, clips, embed_text(query), top=top, min_gap=min_gap)


def search_similar(
    store: JobStore,
    ref_path: str | Path,
    t: float,
    top: int = 8,
    min_gap: float = 6.0,
) -> list[dict[str, Any]]:
    """Find shots that look visually similar to `ref_path` at timestamp `t` (Match Similar)."""
    lp = config.local_path(str(ref_path))
    rec = store.get_clip_by_path(lp)
    if rec:
        e = embed_clip(store, rec)
        if e["times"]:
            q = e["emb"][int(np.argmin(np.abs(np.array(e["times"]) - t)))]
        else:
            q = embed_images([visual.grab(lp, t, 256, rec["info"].user_rotation)])[0]
    else:
        info = probe_media(lp)
        q = embed_images([visual.grab(lp, t, 256, info.user_rotation)])[0]
    clips = [c for c in store.list_clips(indexed_only=True) if c["info"].has_video and not c["info"].is_still]
    return _rank(store, clips, q, top=top, min_gap=min_gap, skip=(lp, t), per_clip=2)


def hits_board(hits: list[dict[str, Any]], width: int = 320) -> Image.Image | None:
    """Contact sheet of CLIP hits labelled `clip · time · score` for visual verification."""
    tiles: list[Image.Image] = []
    for h in hits:
        try:
            im = visual.grab(h["path"], h["peak"], width, h.get("rotation", 0))
        except Exception:
            continue
        dr = ImageDraw.Draw(im)
        lab = f"{h['clip']}  {h['peak']:.1f}s  {h['score']:.3f}"
        dr.rectangle([0, im.height - 18, im.width, im.height], fill=(0, 0, 0))
        dr.text((4, im.height - 15), lab, fill=(255, 255, 255))
        tiles.append(im)
    if not tiles:
        return None
    cols = min(4, len(tiles))
    rows = -(-len(tiles) // cols)
    W, H = max(t.width for t in tiles), max(t.height for t in tiles)
    sheet = Image.new("RGB", (cols * W, rows * H), (20, 20, 20))
    for i, t in enumerate(tiles):
        sheet.paste(t, ((i % cols) * W, (i // cols) * H))
    return sheet
