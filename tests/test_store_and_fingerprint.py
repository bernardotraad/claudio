"""Phase 1 tests: content fingerprint (xxHash64) and SQLite JobStore with FTS5 Portuguese search."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from claudio.media.fingerprint import content_id
from claudio.media.probe import MediaInfo
from claudio.media.store import JobStore, stem_pt


def test_content_id_survives_rename_copy_and_mtime_change(tmp_path: Path):
    f1 = tmp_path / "C0001.MP4"
    f1.write_bytes(b"HEADER" * 60000 + b"MIDDLE" * 10000 + b"FOOTER" * 60000)
    id1 = content_id(f1)

    f2 = tmp_path / "drive_b" / "renamed_clip.mp4"
    f2.parent.mkdir()
    shutil.copyfile(f1, f2)
    os.utime(f2, (1_700_000_000, 1_700_000_000))  # completely different mtime
    assert content_id(f2) == id1

    # Different content with same size/name produces different content_id
    f3 = tmp_path / "other" / "C0001.MP4"
    f3.parent.mkdir()
    f3.write_bytes(b"DIFFHD" * 60000 + b"MIDDLE" * 10000 + b"FOOTER" * 60000)
    assert content_id(f3) != id1


def test_sqlite_store_fts5_portuguese_plural_and_accent_search(tmp_path: Path):
    store = JobStore(tmp_path / "job")
    info = MediaInfo(
        clip_id="abc1234567890def",
        path=str(tmp_path / "job" / "brutos" / "A001.mp4"),
        nle_path=str(tmp_path / "job" / "brutos" / "A001.mp4"),
        name="A001.mp4",
        size_bytes=1024,
        mtime_ns=12345,
        duration=15.0,
        fps="24000/1001",
        width=1920,
        height=1080,
        has_video=True,
        audio_channels=2,
    )
    store.upsert_clip(info, speech={"n_words": 10, "language": "pt", "segments": []}, stt_engine="whisper", indexed=True)
    store.replace_words(
        info.clip_id,
        [
            {"w": "Esses", "s": 1.0, "e": 1.3},
            {"w": "apartamentos", "s": 1.3, "e": 1.9},
            {"w": "são", "s": 1.9, "e": 2.1},
            {"w": "imóveis", "s": 2.2, "e": 2.8},
            {"w": "lindos", "s": 2.8, "e": 3.2},
        ],
    )

    assert stem_pt("apartamento") == stem_pt("apartamentos")
    assert stem_pt("imóvel") == stem_pt("imóveis")

    hits1 = store.search_speech("apartamento")
    assert len(hits1) == 1
    assert hits1[0]["clip"] == "A001.mp4"

    hits2 = store.search_speech("imovel")
    assert len(hits2) == 1
    assert hits2[0]["s"] == 2.2


def test_proxies_and_user_rotation_persist_in_sqlite(tmp_path: Path):
    job = tmp_path / "job"
    proxy = job / "Proxies" / "A001_Proxy.mov"
    proxy.parent.mkdir(parents=True)
    proxy.write_bytes(b"fake")

    s1 = JobStore(job)
    s1.register_proxy(job / "A001.mp4", proxy, clip_id="cid1")
    info = MediaInfo(
        clip_id="cid1", path=str(job / "A001.mp4"), nle_path=str(job / "A001.mp4"),
        name="A001.mp4", size_bytes=10, mtime_ns=1, width=1920, height=1080, has_video=True,
    )
    s1.upsert_clip(info)
    s1.set_user_rotation("cid1", 90)

    # Re-open fresh JobStore instance (simulates separate process)
    s2 = JobStore(job)
    assert s2.get_proxy(job / "A001.mp4") == str(proxy)
    clip = s2.get_clip("cid1")
    assert clip is not None
    assert clip["info"].user_rotation == 90
    assert clip["info"].oriented_size == (1080, 1920)
