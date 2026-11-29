from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from .config import DB_PATH, ensure_dirs

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    series TEXT,
    angle TEXT,
    source TEXT,
    heat INTEGER NOT NULL DEFAULT 0,
    fit INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'backlog',
    format TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    series TEXT,
    format TEXT NOT NULL DEFAULT 'history',
    topic_id INTEGER,
    hook TEXT,
    thesis TEXT,
    status TEXT NOT NULL DEFAULT 'idea',
    target_duration_sec INTEGER NOT NULL DEFAULT 180,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (topic_id) REFERENCES topics(id)
);

CREATE TABLE IF NOT EXISTS shots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    beat TEXT,
    duration_sec REAL NOT NULL DEFAULT 6,
    description TEXT,
    prompt TEXT,
    model TEXT,
    status TEXT NOT NULL DEFAULT 'todo',
    asset_path TEXT,
    UNIQUE (episode_id, seq),
    FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    url TEXT,
    title TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (episode_id, platform),
    FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS metric_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    captured_at TEXT NOT NULL,
    hours_since_publish REAL,
    views INTEGER,
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    favorites INTEGER,
    followers_delta INTEGER,
    avg_watch_sec REAL,
    completion_rate REAL,
    traffic_search INTEGER,
    traffic_recommend INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (post_id) REFERENCES posts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER,
    platform TEXT,
    author TEXT,
    text TEXT,
    likes INTEGER DEFAULT 0,
    created_at TEXT,
    sentiment TEXT,
    topic TEXT,
    dedupe_key TEXT,
    FOREIGN KEY (post_id) REFERENCES posts(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id INTEGER,
    hypothesis TEXT NOT NULL,
    variable TEXT,
    variant TEXT,
    metric TEXT,
    result TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (episode_id) REFERENCES episodes(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS playbook (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT,
    insight TEXT NOT NULL,
    evidence TEXT,
    confidence INTEGER NOT NULL DEFAULT 50,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_shots_episode ON shots(episode_id, seq);
CREATE INDEX IF NOT EXISTS idx_posts_episode ON posts(episode_id, platform);
CREATE INDEX IF NOT EXISTS idx_metrics_post_time ON metric_snapshots(post_id, captured_at);
"""

MIGRATIONS = [
    (
        "episodes",
        "format",
        "ALTER TABLE episodes ADD COLUMN format TEXT NOT NULL DEFAULT 'history'",
    ),
    (
        "comments",
        "dedupe_key",
        "ALTER TABLE comments ADD COLUMN dedupe_key TEXT",
    ),
    (
        "topics",
        "format",
        "ALTER TABLE topics ADD COLUMN format TEXT",
    ),
]


def comment_dedupe_key(platform: str | None, author: str | None, text: str | None, created_at: str | None) -> str:
    """Natural key that identifies an imported comment.

    Platform exports carry no stable comment id, so the same CSV imported twice used to double
    every row. Timestamps are normalised because exports disagree on format (``2026-11-26
    08:12:00`` vs ``2026-11-26T08:12:00`` vs a unix timestamp); without that the same comment
    read from two exports would look like two.
    """
    stamp = normalise_timestamp(created_at)
    return "\x1f".join(((platform or "").strip().lower(), (author or "").strip(), (text or "").strip(), stamp))


def normalise_timestamp(value: str | None) -> str:
    """Bring the timestamp formats seen in platform exports to one canonical form."""
    text = (value or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{9,13}", text):
        # UTC on purpose: the key must not depend on the timezone of the machine doing the import.
        seconds = int(text) // (1000 if len(text) >= 13 else 1)
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    cleaned = re.sub(r"[T ]+", " ", text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return text


def _migrate_comment_dedupe(conn: sqlite3.Connection) -> None:
    """Give every comment a dedupe key, drop exact duplicates, then enforce uniqueness.

    Runs after the column migrations so old rows get keys. The unique index is created here and
    not in ``SCHEMA``: an old database may already hold duplicates, and ``CREATE UNIQUE INDEX``
    would fail before anything could be cleaned up.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(comments)")}
    if "dedupe_key" not in columns:
        return
    rows = conn.execute("SELECT id, platform, author, text, created_at FROM comments WHERE dedupe_key IS NULL").fetchall()
    if rows:
        conn.executemany(
            "UPDATE comments SET dedupe_key = ? WHERE id = ?",
            [(comment_dedupe_key(r["platform"], r["author"], r["text"], r["created_at"]), r["id"]) for r in rows],
        )
    conn.execute(
        """
        DELETE FROM comments WHERE dedupe_key IS NOT NULL AND id NOT IN (
            SELECT MIN(id) FROM comments WHERE dedupe_key IS NOT NULL GROUP BY dedupe_key
        )
        """
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_comments_dedupe ON comments(dedupe_key)")


_migrated: set[str] = set()
_migrate_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Commands that only read or write through db() never call init_db(), so an upgraded version
    # would otherwise hit "no such column" on a database created by an older one. Migrating here
    # covers every path; the per-path set keeps it to once per process.
    marker = str(DB_PATH)
    if marker not in _migrated:
        with _migrate_lock:
            if marker not in _migrated:
                conn.executescript(SCHEMA)
                migrate(conn)
                conn.commit()
                _migrated.add(marker)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if columns and column not in columns:
            conn.execute(ddl)
    _migrate_comment_dedupe(conn)


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        migrate(conn)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()
