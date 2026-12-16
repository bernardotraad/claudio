"""claudio.media.fingerprint — fast content identity for media files.

Instead of keying caches by path|size|mtime (which breaks when a job moves between drives,
machines, WSL/Windows, or Mac/SMB), every media file gets a deterministic 16-char hex ID
computed from: file size + xxHash64 of first 256 KB + last 256 KB.

On multi-GB 4K camera files this reads at most 512 KB (~1-2 ms) while distinguishing
different takes with the same camera filename (e.g. C0001.MP4 from two cards).
"""
from __future__ import annotations

import os
from pathlib import Path

import xxhash

SAMPLE_BYTES = 256 * 1024  # 256 KB from head + 256 KB from tail


def content_id(path: str | Path) -> str:
    """Return a 16-character hex content fingerprint for `path`."""
    p = Path(path)
    size = p.stat().st_size
    h = xxhash.xxh3_64()
    h.update(size.to_bytes(8, "little", signed=False))
    with open(p, "rb") as fh:
        head = fh.read(SAMPLE_BYTES)
        h.update(head)
        if size > SAMPLE_BYTES:
            tail_pos = max(SAMPLE_BYTES, size - SAMPLE_BYTES)
            fh.seek(tail_pos)
            h.update(fh.read(SAMPLE_BYTES))
    return h.hexdigest()


def full_xxhash64(path: str | Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    """Full-file xxHash64 for verified card offload (ingest)."""
    h = xxhash.xxh64()
    with open(path, "rb") as fh:
        while buf := fh.read(chunk_size):
            h.update(buf)
    return h.hexdigest()


def file_signature(path: str | Path) -> tuple[int, int]:
    """Quick (size, mtime_ns) tuple to avoid re-hashing unchanged files in the same session."""
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns
