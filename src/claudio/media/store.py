"""claudio.media.store — SQLite-backed job database (_claudio/job.db) with FTS5 search.

Replaces v1's scattered per-clip JSON files, in-memory NLE_PROXIES dict, and dual indexing
queues with a single transactional SQLite database keyed by content_id (xxHash64).

Binary blobs (a16.pcm, rms_db.npy, q.npy, thumbs.rgb, clip_emb.npy) live in a clean
content-addressed directory (~/.cache/claudio-v2/blobs/<clip_id>/ or <job>/_claudio/blobs/<clip_id>/)
so copying a job to an external drive carries the full index with zero re-analysis.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from claudio import config
from claudio.media.probe import MediaInfo


SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clips (
    clip_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    nle_path TEXT NOT NULL,
    name TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    duration REAL NOT NULL DEFAULT 0,
    fps TEXT,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    rotation INTEGER NOT NULL DEFAULT 0,
    user_rotation INTEGER NOT NULL DEFAULT 0,
    has_video INTEGER NOT NULL DEFAULT 0,
    is_still INTEGER NOT NULL DEFAULT 0,
    audio_channels INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'unknown',
    stt_engine TEXT,
    stt_error TEXT,
    info_json TEXT NOT NULL,
    audio_json TEXT,
    picture_json TEXT,
    speech_json TEXT,
    indexed_at REAL
);

CREATE INDEX IF NOT EXISTS idx_clips_path ON clips(path);

CREATE TABLE IF NOT EXISTS words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id TEXT NOT NULL REFERENCES clips(clip_id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    word TEXT NOT NULL,
    norm TEXT NOT NULL,
    stem TEXT NOT NULL,
    start_s REAL NOT NULL,
    end_s REAL NOT NULL,
    prob REAL NOT NULL DEFAULT 1.0,
    speaker TEXT
);

CREATE INDEX IF NOT EXISTS idx_words_clip ON words(clip_id, start_s);
CREATE INDEX IF NOT EXISTS idx_words_norm ON words(norm);
CREATE INDEX IF NOT EXISTS idx_words_stem ON words(stem);

CREATE VIRTUAL TABLE IF NOT EXISTS words_fts USING fts5(
    clip_id UNINDEXED,
    word,
    norm,
    stem,
    content='words',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS words_ai AFTER INSERT ON words BEGIN
    INSERT INTO words_fts(rowid, clip_id, word, norm, stem)
    VALUES (new.id, new.clip_id, new.word, new.norm, new.stem);
END;

CREATE TRIGGER IF NOT EXISTS words_ad AFTER DELETE ON words BEGIN
    INSERT INTO words_fts(words_fts, rowid, clip_id, word, norm, stem)
    VALUES ('delete', old.id, old.clip_id, old.word, old.norm, old.stem);
END;

CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id TEXT NOT NULL REFERENCES clips(clip_id) ON DELETE CASCADE,
    start_s REAL NOT NULL,
    end_s REAL NOT NULL,
    tc_in TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    norm_text TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    rating INTEGER,
    source TEXT NOT NULL DEFAULT 'manual',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_clip ON logs(clip_id, start_s);

CREATE TABLE IF NOT EXISTS proxies (
    original_key TEXT PRIMARY KEY,
    original_path TEXT NOT NULL,
    proxy_path TEXT NOT NULL,
    clip_id TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS people (
    person_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,          -- 'face' | 'voice'
    name TEXT,
    embedding_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS vocabulary (
    term TEXT PRIMARY KEY,
    applied INTEGER NOT NULL DEFAULT 0,
    added_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,          -- 'index' | 'describe' | 'sync' | 'render' | 'slowmo'
    state TEXT NOT NULL,         -- 'queued' | 'running' | 'done' | 'error'
    fraction REAL NOT NULL DEFAULT 0.0,
    stage TEXT,
    message TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    error TEXT,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS timeline_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    ir_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'claudio',   -- 'claudio' | 'nle_adopted'
    xml_path TEXT,
    created_at REAL NOT NULL
);
"""


def normalize_pt(text: str) -> str:
    """Lowercase, strip Portuguese accents, keep letters/digits/spaces."""
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9\s]", " ", s).strip()


def stem_pt(word: str) -> str:
    """Lightweight Portuguese stemmer matching plural/gender variants (apartamento/apartamentos, imovel/imoveis)."""
    w = normalize_pt(word).replace(" ", "")
    if len(w) <= 4:
        return w
    for suf, rep in (
        ("oes", "ao"), ("aes", "ao"), ("aos", "ao"),
        ("eis", "el"), ("ais", "al"), ("ois", "ol"), ("uis", "ul"),
        ("is", "il"), ("ns", "m"), ("res", "r"), ("zes", "z"),
    ):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)] + rep
    if w.endswith("s") and not w.endswith("ss") and len(w) >= 5:
        w = w[:-1]
    if w.endswith(("a", "o")) and len(w) >= 6:
        w = w[:-1]
    return w


class JobStore:
    """Transactional SQLite store for one job folder (<job>/_claudio/job.db)."""

    def __init__(self, job_root: str | Path, db_path: str | Path | None = None):
        self.job_root = Path(config.local_path(str(job_root)))
        self.data_dir = self.job_root / "_claudio"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path) if db_path else (self.data_dir / "job.db")
        self.blobs_root = self.data_dir / "blobs"
        self.blobs_root.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self.tx() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def blob_dir(self, clip_id: str) -> Path:
        d = self.blobs_root / clip_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ── clips ──

    def upsert_clip(
        self,
        info: MediaInfo,
        *,
        audio: dict[str, Any] | None = None,
        picture: dict[str, Any] | None = None,
        speech: dict[str, Any] | None = None,
        stt_engine: str | None = None,
        stt_error: str | None = None,
        indexed: bool = False,
    ) -> None:
        n_words = int((speech or {}).get("n_words") or 0)
        kind = "still" if info.is_still else (
            "dialogue" if speech and n_words > max(8, info.duration / 6) else "mostly_no_speech"
        )
        with self.tx() as conn:
            existing = conn.execute(
                "SELECT user_rotation, audio_json, picture_json, speech_json, stt_engine, indexed_at "
                "FROM clips WHERE clip_id = ?",
                (info.clip_id,),
            ).fetchone()
            user_rot = info.user_rotation or (int(existing["user_rotation"]) if existing else 0)
            info_with_rot = info.model_copy(update={"user_rotation": user_rot})
            audio_s = json.dumps(audio, ensure_ascii=False) if audio is not None else (existing["audio_json"] if existing else None)
            pic_s = json.dumps(picture, ensure_ascii=False) if picture is not None else (existing["picture_json"] if existing else None)
            sp_s = json.dumps(speech, ensure_ascii=False) if speech is not None else (existing["speech_json"] if existing else None)
            eng = stt_engine if stt_engine is not None else (existing["stt_engine"] if existing else None)
            idx_at = time.time() if indexed else (existing["indexed_at"] if existing else None)
            conn.execute(
                """
                INSERT INTO clips (
                    clip_id, path, nle_path, name, size_bytes, mtime_ns, duration, fps,
                    width, height, rotation, user_rotation, has_video, is_still, audio_channels,
                    kind, stt_engine, stt_error, info_json, audio_json, picture_json, speech_json, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(clip_id) DO UPDATE SET
                    path=excluded.path, nle_path=excluded.nle_path, name=excluded.name,
                    size_bytes=excluded.size_bytes, mtime_ns=excluded.mtime_ns,
                    duration=excluded.duration, fps=excluded.fps,
                    width=excluded.width, height=excluded.height, rotation=excluded.rotation,
                    user_rotation=excluded.user_rotation, has_video=excluded.has_video,
                    is_still=excluded.is_still, audio_channels=excluded.audio_channels,
                    kind=excluded.kind, stt_engine=excluded.stt_engine, stt_error=excluded.stt_error,
                    info_json=excluded.info_json, audio_json=excluded.audio_json,
                    picture_json=excluded.picture_json, speech_json=excluded.speech_json,
                    indexed_at=excluded.indexed_at
                """,
                (
                    info.clip_id, info.path, info.nle_path, info.name, info.size_bytes, info.mtime_ns,
                    info.duration, info.fps, info.width, info.height, info.rotation, user_rot,
                    int(info.has_video), int(info.is_still), info.audio_channels, kind, eng, stt_error,
                    info_with_rot.model_dump_json(), audio_s, pic_s, sp_s, idx_at,
                ),
            )

    def get_clip(self, clip_id: str) -> dict[str, Any] | None:
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM clips WHERE clip_id = ?", (clip_id,)).fetchone()
            return self._row_to_clip(row) if row else None

    def get_clip_by_path(self, path: str | Path) -> dict[str, Any] | None:
        lp = config.local_path(str(path))
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM clips WHERE path = ?", (lp,)).fetchone()
            return self._row_to_clip(row) if row else None

    def relocate_clip(self, clip_id: str, path: str) -> None:
        """Point an indexed clip at the new location of the same file."""
        with self.tx() as conn:
            row = conn.execute("SELECT info_json FROM clips WHERE clip_id = ?", (clip_id,)).fetchone()
            if not row:
                return
            nle, name = config.nle_path(path), os.path.basename(path)
            info = MediaInfo.model_validate_json(row["info_json"]).model_copy(
                update={"path": path, "nle_path": nle, "name": name})
            conn.execute(
                "UPDATE clips SET path = ?, nle_path = ?, name = ?, info_json = ? WHERE clip_id = ?",
                (path, nle, name, info.model_dump_json(), clip_id),
            )

    def list_clips(self, indexed_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM clips" + (" WHERE indexed_at IS NOT NULL" if indexed_only else "") + " ORDER BY path"
        with self.tx() as conn:
            return [self._row_to_clip(r) for r in conn.execute(q).fetchall()]

    def set_user_rotation(self, clip_id: str, degrees: int) -> None:
        deg = int(degrees) % 360
        with self.tx() as conn:
            row = conn.execute("SELECT info_json FROM clips WHERE clip_id = ?", (clip_id,)).fetchone()
            if not row:
                return
            info = MediaInfo.model_validate_json(row["info_json"]).model_copy(update={"user_rotation": deg})
            conn.execute(
                "UPDATE clips SET user_rotation = ?, info_json = ? WHERE clip_id = ?",
                (deg, info.model_dump_json(), clip_id),
            )

    @staticmethod
    def _row_to_clip(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "clip_id": row["clip_id"],
            "path": row["path"],
            "nle_path": row["nle_path"],
            "name": row["name"],
            "kind": row["kind"],
            "stt_engine": row["stt_engine"],
            "stt_error": row["stt_error"],
            "indexed_at": row["indexed_at"],
            "info": MediaInfo.model_validate_json(row["info_json"]),
            "audio": json.loads(row["audio_json"]) if row["audio_json"] else None,
            "picture": json.loads(row["picture_json"]) if row["picture_json"] else None,
            "speech": json.loads(row["speech_json"]) if row["speech_json"] else None,
        }

    # ── words & FTS5 search ──

    def replace_words(self, clip_id: str, words: list[dict[str, Any]]) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM words WHERE clip_id = ?", (clip_id,))
            rows = [
                (
                    clip_id,
                    i,
                    str(w["w"]),
                    normalize_pt(str(w["w"])),
                    stem_pt(str(w["w"])),
                    float(w["s"]),
                    float(w["e"]),
                    float(w.get("p", 1.0)),
                    w.get("speaker"),
                )
                for i, w in enumerate(words)
            ]
            conn.executemany(
                "INSERT INTO words(clip_id, idx, word, norm, stem, start_s, end_s, prob, speaker) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def get_words(self, clip_id: str, start: float | None = None, end: float | None = None) -> list[dict[str, Any]]:
        sql = "SELECT idx, word, start_s, end_s, prob, speaker FROM words WHERE clip_id = ?"
        params: list[Any] = [clip_id]
        if start is not None:
            sql += " AND end_s > ?"
            params.append(start)
        if end is not None:
            sql += " AND start_s < ?"
            params.append(end)
        sql += " ORDER BY idx"
        with self.tx() as conn:
            return [
                {"i": r["idx"], "w": r["word"], "s": r["start_s"], "e": r["end_s"], "p": r["prob"], "speaker": r["speaker"]}
                for r in conn.execute(sql, params).fetchall()
            ]

    def search_speech(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Instant FTS5 + stem search over spoken words across the entire job."""
        tokens = [t for t in normalize_pt(query).split() if t]
        if not tokens:
            return []
        stems = [stem_pt(t) for t in tokens]
        fts_query = " OR ".join(f'stem:"{s}" OR norm:"{t}"' for s, t in zip(stems, tokens))
        with self.tx() as conn:
            cand_clips = [
                r["clip_id"]
                for r in conn.execute(
                    "SELECT DISTINCT w.clip_id FROM words_fts f JOIN words w ON w.id = f.rowid "
                    "WHERE words_fts MATCH ? LIMIT 200",
                    (fts_query,),
                ).fetchall()
            ]
        hits: list[dict[str, Any]] = []
        n = len(stems)
        for cid in cand_clips:
            clip = self.get_clip(cid)
            if not clip:
                continue
            ws = self.get_words(cid)
            w_stems = [stem_pt(w["w"]) for w in ws]
            for i in range(len(ws)):
                if w_stems[i] != stems[0]:
                    continue
                window = w_stems[i : i + max(n + 2, n)]
                matched = sum(1 for st in stems if st in window)
                score = matched / n
                if score >= (1.0 if n <= 2 else 0.65):
                    j = min(len(ws), i + n)
                    ctx_a, ctx_b = max(0, i - 4), min(len(ws), j + 4)
                    hits.append({
                        "clip_id": cid,
                        "clip": clip["name"],
                        "path": clip["path"],
                        "nle_path": clip["nle_path"],
                        "s": round(ws[i]["s"], 3),
                        "e": round(ws[j - 1]["e"], 3),
                        "peak": round((ws[i]["s"] + ws[j - 1]["e"]) / 2, 3),
                        "score": round(score, 3),
                        "text": " ".join(w["w"] for w in ws[ctx_a:ctx_b]),
                    })
        # deduplicate overlapping hits within 1.5 s on the same clip
        hits.sort(key=lambda h: (-h["score"], h["clip"], h["s"]))
        dedup: list[dict[str, Any]] = []
        for h in hits:
            if not any(d["clip_id"] == h["clip_id"] and abs(d["s"] - h["s"]) < 1.5 for d in dedup):
                dedup.append(h)
            if len(dedup) >= limit:
                break
        return dedup

    # ── logs / annotations ──

    def add_log(
        self,
        clip_id: str,
        start_s: float,
        end_s: float,
        text: str,
        tags: list[str] | None = None,
        rating: int | None = None,
        tc_in: str = "",
        source: str = "manual",
        replace: bool = False,
    ) -> list[dict[str, Any]]:
        with self.tx() as conn:
            if replace:
                conn.execute(
                    "DELETE FROM logs WHERE clip_id = ? AND NOT (end_s <= ? OR start_s >= ?)",
                    (clip_id, start_s, end_s),
                )
            conn.execute(
                "INSERT INTO logs(clip_id, start_s, end_s, tc_in, text, norm_text, tags_json, rating, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    clip_id, round(start_s, 3), round(end_s, 3), tc_in, text,
                    normalize_pt(text + " " + " ".join(tags or [])),
                    json.dumps(list(tags or []), ensure_ascii=False), rating, source, time.time(),
                ),
            )
        return self.get_logs(clip_id)

    def update_log(self, log_id: int, text: str, tags: list[str]) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE logs SET text = ?, norm_text = ?, tags_json = ? WHERE id = ?",
                (text, normalize_pt(text + " " + " ".join(tags)), json.dumps(tags, ensure_ascii=False), log_id),
            )

    def get_logs(self, clip_id: str) -> list[dict[str, Any]]:
        with self.tx() as conn:
            rows = conn.execute(
                "SELECT id, start_s, end_s, tc_in, text, tags_json, rating, source FROM logs "
                "WHERE clip_id = ? ORDER BY start_s",
                (clip_id,),
            ).fetchall()
        return [
            {
                "id": r["id"], "s": r["start_s"], "e": r["end_s"], "tc_in": r["tc_in"],
                "text": r["text"], "tags": json.loads(r["tags_json"]), "rating": r["rating"], "source": r["source"],
            }
            for r in rows
        ]

    def search_logs(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        tokens = [t for t in normalize_pt(query).split() if t]
        if not tokens:
            return []
        with self.tx() as conn:
            rows = conn.execute(
                "SELECT l.*, c.name AS clip_name, c.path AS clip_path, c.nle_path AS clip_nle_path "
                "FROM logs l JOIN clips c ON c.clip_id = l.clip_id"
            ).fetchall()
        out = []
        for r in rows:
            hay = r["norm_text"]
            if all(t in hay or stem_pt(t) in hay for t in tokens):
                out.append({
                    "clip_id": r["clip_id"],
                    "clip": r["clip_name"],
                    "path": r["clip_path"],
                    "nle_path": r["clip_nle_path"],
                    "s": r["start_s"],
                    "e": r["end_s"],
                    "peak": round((r["start_s"] + r["end_s"]) / 2, 3),
                    "text": r["text"],
                    "tags": json.loads(r["tags_json"]),
                })
        return out[:limit]

    # ── proxies (persisted across processes!) ──

    @staticmethod
    def _pkey(path: str | Path) -> str:
        return os.path.normcase(os.path.normpath(config.local_path(str(path))))

    def register_proxy(self, original: str | Path, proxy: str | Path, clip_id: str | None = None) -> None:
        orig_lp = config.local_path(str(original))
        prox_lp = config.local_path(str(proxy))
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO proxies(original_key, original_path, proxy_path, clip_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(original_key) DO UPDATE SET proxy_path=excluded.proxy_path, "
                "clip_id=COALESCE(excluded.clip_id, proxies.clip_id), updated_at=excluded.updated_at",
                (self._pkey(orig_lp), orig_lp, prox_lp, clip_id, time.time()),
            )

    def get_proxy(self, original: str | Path) -> str | None:
        key = self._pkey(original)
        with self.tx() as conn:
            row = conn.execute("SELECT proxy_path FROM proxies WHERE original_key = ?", (key,)).fetchone()
        if row and os.path.isfile(row["proxy_path"]):
            return row["proxy_path"]
        return None

    # ── vocabulary ──

    def add_vocabulary(self, terms: list[str]) -> None:
        now = time.time()
        with self.tx() as conn:
            for t in terms:
                clean = t.strip()
                if clean:
                    conn.execute(
                        "INSERT OR IGNORE INTO vocabulary(term, applied, added_at) VALUES (?, 0, ?)",
                        (clean, now),
                    )

    def list_vocabulary(self, unapplied_only: bool = False) -> list[str]:
        q = "SELECT term FROM vocabulary" + (" WHERE applied = 0" if unapplied_only else "") + " ORDER BY term"
        with self.tx() as conn:
            return [r["term"] for r in conn.execute(q).fetchall()]

    def mark_vocabulary_applied(self) -> None:
        with self.tx() as conn:
            conn.execute("UPDATE vocabulary SET applied = 1")

    # ── unified jobs table ──

    def upsert_job(
        self,
        job_id: str,
        kind: str,
        state: str,
        fraction: float = 0.0,
        stage: str | None = None,
        message: str | None = None,
        payload: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        now = time.time()
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO jobs(job_id, kind, state, fraction, stage, message, payload_json, result_json, error, started_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    state=excluded.state, fraction=excluded.fraction, stage=excluded.stage,
                    message=excluded.message, result_json=COALESCE(excluded.result_json, jobs.result_json),
                    error=excluded.error, updated_at=excluded.updated_at
                """,
                (
                    job_id, kind, state, float(fraction), stage, message,
                    json.dumps(payload or {}, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    error, now, now,
                ),
            )

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.tx() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                "job_id": r["job_id"], "kind": r["kind"], "state": r["state"],
                "fraction": r["fraction"], "stage": r["stage"], "message": r["message"],
                "result": json.loads(r["result_json"]) if r["result_json"] else None,
                "error": r["error"], "started_at": r["started_at"], "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    # ── timeline IR versions ──

    def save_timeline_version(
        self,
        name: str,
        ir_json: str,
        source: str = "claudio",
        xml_path: str | None = None,
    ) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO timeline_versions(name, ir_json, source, xml_path, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, ir_json, source, xml_path, time.time()),
            )
            return int(cur.lastrowid)

    def get_timeline_version(self, version: int | None = None) -> dict[str, Any] | None:
        with self.tx() as conn:
            if version is None:
                row = conn.execute("SELECT * FROM timeline_versions ORDER BY version DESC LIMIT 1").fetchone()
            else:
                row = conn.execute("SELECT * FROM timeline_versions WHERE version = ?", (version,)).fetchone()
        if not row:
            return None
        return {
            "version": row["version"], "name": row["name"], "ir_json": row["ir_json"],
            "source": row["source"], "xml_path": row["xml_path"], "created_at": row["created_at"],
        }

    def list_timeline_versions(self) -> list[dict[str, Any]]:
        with self.tx() as conn:
            rows = conn.execute(
                "SELECT version, name, source, xml_path, created_at FROM timeline_versions ORDER BY version DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ── named people (faces & voices persisted by centroid) ──

    def save_person(self, person_id: str, kind: str, name: str, centroid: list[float]) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO people(person_id, kind, name, embedding_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(person_id) DO UPDATE SET kind=excluded.kind, name=excluded.name, "
                "embedding_json=excluded.embedding_json, updated_at=excluded.updated_at",
                (person_id, kind, name, json.dumps([round(float(v), 5) for v in centroid]), time.time()),
            )

    def delete_person(self, person_id: str) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM people WHERE person_id = ?", (person_id,))

    def list_people(self, kind: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT person_id, kind, name, embedding_json, updated_at FROM people"
        params: list[Any] = []
        if kind:
            q += " WHERE kind = ?"
            params.append(kind)
        with self.tx() as conn:
            rows = conn.execute(q, params).fetchall()
        return [
            {
                "person_id": r["person_id"],
                "kind": r["kind"],
                "name": r["name"],
                "centroid": json.loads(r["embedding_json"]),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
