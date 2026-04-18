"""SQLite-backed queue for scored paper candidates.

Dedupe by arxiv_id. Highest-score unsent entry is popped each day. Entries
older than `expire_days` (by added_at) are purged regardless of sent status.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    arxiv_id TEXT PRIMARY KEY,
    title    TEXT NOT NULL,
    authors  TEXT NOT NULL DEFAULT '',
    published TEXT NOT NULL DEFAULT '',
    url      TEXT NOT NULL DEFAULT '',
    abstract TEXT NOT NULL DEFAULT '',
    source   TEXT NOT NULL DEFAULT 'arxiv',
    score    INTEGER NOT NULL DEFAULT 0,
    one_liner TEXT NOT NULL DEFAULT '',
    why      TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    pdf_path TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    sent_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_papers_sent_score ON papers(sent_at, score DESC);
CREATE INDEX IF NOT EXISTS idx_papers_added ON papers(added_at);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Add pdf_path column to older DBs that predate it."""
    cur = conn.execute("PRAGMA table_info(papers)")
    cols = {row[1] for row in cur.fetchall()}
    if "pdf_path" not in cols:
        conn.execute("ALTER TABLE papers ADD COLUMN pdf_path TEXT NOT NULL DEFAULT ''")
        conn.commit()


@dataclass
class QueueEntry:
    arxiv_id: str
    title: str
    authors: str
    published: str
    url: str
    abstract: str
    source: str
    score: int
    one_liner: str
    why: str
    tags: list[str]
    pdf_path: str
    added_at: str
    sent_at: str | None


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    with closing(conn.cursor()) as cur:
        cur.executescript(SCHEMA)
    conn.commit()
    _migrate(conn)
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _row_to_entry(row: sqlite3.Row) -> QueueEntry:
    return QueueEntry(
        arxiv_id=row["arxiv_id"],
        title=row["title"],
        authors=row["authors"],
        published=row["published"],
        url=row["url"],
        abstract=row["abstract"],
        source=row["source"],
        score=int(row["score"]),
        one_liner=row["one_liner"],
        why=row["why"],
        tags=json.loads(row["tags_json"] or "[]"),
        pdf_path=row["pdf_path"] if "pdf_path" in row.keys() else "",
        added_at=row["added_at"],
        sent_at=row["sent_at"],
    )


class PaperQueue:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self.conn = _connect(self.db_path)

    def close(self) -> None:
        self.conn.close()

    def add_batch(self, entries: list[dict]) -> int:
        """Insert new entries; existing arxiv_ids are skipped. Returns insert count."""
        if not entries:
            return 0
        now = _now_iso()
        sql = """
        INSERT OR IGNORE INTO papers
            (arxiv_id, title, authors, published, url, abstract, source,
             score, one_liner, why, tags_json, pdf_path, added_at)
        VALUES
            (:arxiv_id, :title, :authors, :published, :url, :abstract, :source,
             :score, :one_liner, :why, :tags_json, :pdf_path, :added_at)
        """
        rows = []
        for e in entries:
            rows.append({
                "arxiv_id": e["arxiv_id"],
                "title": e.get("title", ""),
                "authors": e.get("authors", ""),
                "published": e.get("published", ""),
                "url": e.get("url", ""),
                "abstract": e.get("abstract", ""),
                "source": e.get("source", "arxiv"),
                "score": int(e.get("score", 0)),
                "one_liner": e.get("one_liner", ""),
                "why": e.get("why", ""),
                "tags_json": json.dumps(e.get("tags", []), ensure_ascii=False),
                "pdf_path": e.get("pdf_path", ""),
                "added_at": now,
            })
        with closing(self.conn.cursor()) as cur:
            cur.executemany(sql, rows)
            inserted = cur.rowcount
        self.conn.commit()
        return inserted if inserted >= 0 else 0

    def pop_top_unsent(self) -> QueueEntry | None:
        with closing(self.conn.cursor()) as cur:
            cur.execute(
                "SELECT * FROM papers WHERE sent_at IS NULL "
                "ORDER BY score DESC, published DESC, added_at DESC LIMIT 1"
            )
            row = cur.fetchone()
        return _row_to_entry(row) if row else None

    def mark_sent(self, arxiv_id: str) -> None:
        with closing(self.conn.cursor()) as cur:
            cur.execute(
                "UPDATE papers SET sent_at=? WHERE arxiv_id=?",
                (_now_iso(), arxiv_id),
            )
        self.conn.commit()

    def set_pdf_path(self, arxiv_id: str, pdf_path: str) -> None:
        with closing(self.conn.cursor()) as cur:
            cur.execute(
                "UPDATE papers SET pdf_path=? WHERE arxiv_id=?",
                (pdf_path, arxiv_id),
            )
        self.conn.commit()

    def entries_missing_pdf(self) -> list[QueueEntry]:
        """Return all queue rows whose pdf_path is empty — used for backfill."""
        with closing(self.conn.cursor()) as cur:
            cur.execute("SELECT * FROM papers WHERE pdf_path='' OR pdf_path IS NULL")
            return [_row_to_entry(r) for r in cur.fetchall()]

    def purge_expired(self, days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with closing(self.conn.cursor()) as cur:
            cur.execute("DELETE FROM papers WHERE added_at < ?", (cutoff,))
            deleted = cur.rowcount
        self.conn.commit()
        return deleted

    def stats(self) -> dict:
        with closing(self.conn.cursor()) as cur:
            cur.execute(
                "SELECT "
                "  SUM(CASE WHEN sent_at IS NULL THEN 1 ELSE 0 END) AS pending, "
                "  SUM(CASE WHEN sent_at IS NOT NULL THEN 1 ELSE 0 END) AS sent, "
                "  COUNT(*) AS total "
                "FROM papers"
            )
            row = cur.fetchone()
        return {
            "pending": int(row["pending"] or 0),
            "sent": int(row["sent"] or 0),
            "total": int(row["total"] or 0),
        }

    def existing_ids(self) -> set[str]:
        """Return the set of all arxiv_ids currently in the queue (sent or not)."""
        with closing(self.conn.cursor()) as cur:
            cur.execute("SELECT arxiv_id FROM papers")
            return {row["arxiv_id"] for row in cur.fetchall()}

    def count_added_today(self) -> int:
        today = datetime.now(timezone.utc).date().isoformat()
        with closing(self.conn.cursor()) as cur:
            cur.execute("SELECT COUNT(*) AS n FROM papers WHERE added_at >= ?", (today,))
            row = cur.fetchone()
        return int(row["n"] or 0)
