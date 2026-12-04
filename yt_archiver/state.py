"""SQLite database of seen/processed videos - the source of truth for duplicate prevention."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .feed import Video

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    video_id      TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    description   TEXT,
    published     TEXT,
    url           TEXT,
    first_seen    TEXT NOT NULL,
    status        TEXT NOT NULL,   -- baseline|new|retry|archived|metadata_only|unavailable|failed
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    archive_path  TEXT,
    video_file    TEXT,
    sha256        TEXT,
    notified_new  INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# Statuses that the processor should (re)work on each run.
PENDING = ("new", "retry")


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class State:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---- meta -------------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value) -> None:
        if self.get_meta(key) == str(value):
            return  # avoid touching the file (keeps git diffs quiet)
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, str(value)))
        self.conn.commit()

    # ---- videos -----------------------------------------------------------
    def get(self, video_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()

    def insert_if_new(self, v: Video, status: str) -> bool:
        """Insert a video. Returns True only if it was not already in the database."""
        now = utcnow()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO videos(video_id,title,description,published,url,first_seen,status,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (v.video_id, v.title, v.description, v.published, v.url, now, status, now))
        self.conn.commit()
        return cur.rowcount == 1

    def update(self, video_id: str, **fields) -> None:
        fields["updated_at"] = utcnow()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE videos SET {cols} WHERE video_id=?", (*fields.values(), video_id))
        self.conn.commit()

    def pending(self, max_attempts: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"SELECT * FROM videos WHERE status IN ({','.join('?' * len(PENDING))}) AND attempts < ?"
            " ORDER BY published", (*PENDING, max_attempts)).fetchall()

    def metadata_only_since(self, since_iso: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM videos WHERE status='metadata_only' AND first_seen >= ?", (since_iso,)).fetchall()

    def path_taken_by_other(self, archive_path: str, video_id: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM videos WHERE archive_path=? AND video_id<>?",
                                (archive_path, video_id)).fetchone()
        return row is not None

    def counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in
                self.conn.execute("SELECT status, COUNT(*) n FROM videos GROUP BY status")}

    def all(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM videos ORDER BY published DESC").fetchall()
