"""NAS에 저장되는 SQLite (메모리, 가격 추적)."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .config import settings

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
HAS_TRIGRAM = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,          -- search / finding / preference / note
    content TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS memories_ts ON memories(ts);
CREATE TABLE IF NOT EXISTS price_watches (
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    query TEXT NOT NULL,
    product_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    target_price INTEGER,
    last_price INTEGER,
    lowest_price INTEGER,
    last_url TEXT NOT NULL DEFAULT '',
    last_mall TEXT NOT NULL DEFAULT '',
    last_checked REAL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS price_history (
    watch_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    price INTEGER NOT NULL,
    mall TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS price_history_w ON price_history(watch_id, ts);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT NOT NULL,
    ts REAL NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    read INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS alerts_u ON alerts(user, read, ts);
"""


def _path() -> Path:
    p = Path(settings.data_dir)
    try:
        p.mkdir(parents=True, exist_ok=True)
        (p / ".w").touch()
    except OSError:
        p = Path("/tmp/naver-mcp")
        p.mkdir(parents=True, exist_ok=True)
    return p / "mcp.db"


def _migrate(c: sqlite3.Connection) -> None:
    """여러 사용자 지원: user 열 추가 (기존 데이터는 주인 것으로)."""
    for table in ("memories", "price_watches"):
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        if "user" not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN user TEXT NOT NULL DEFAULT 'owner'")
        c.execute(f"CREATE INDEX IF NOT EXISTS {table}_user ON {table}(user)")


def conn() -> sqlite3.Connection:
    global _conn, HAS_TRIGRAM
    with _lock:
        if _conn is None:
            c = sqlite3.connect(_path(), check_same_thread=False, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            _migrate(c)
            try:
                # trigram 토크나이저는 한국어 부분 검색이 잘 됨 (SQLite 3.34+)
                c.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5("
                    "content, tags, content='memories', content_rowid='id', tokenize='trigram')"
                )
                c.executescript(
                    """
                    CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                      INSERT INTO memories_fts(rowid, content, tags) VALUES (new.id, new.content, new.tags);
                    END;
                    CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                      INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.id, old.content, old.tags);
                    END;
                    """
                )
                HAS_TRIGRAM = True
            except sqlite3.OperationalError:
                HAS_TRIGRAM = False
            _conn = c
        return _conn


def reset_for_tests() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None
