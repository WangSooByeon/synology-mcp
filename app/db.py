"""NAS에 저장되는 SQLite (메모리, 가격 추적)."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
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
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user TEXT NOT NULL,
    tool TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS audit_log_ts ON audit_log(ts);
CREATE TABLE IF NOT EXISTS a2a_tasks (
    id TEXT PRIMARY KEY,
    requester TEXT NOT NULL,
    assignee TEXT NOT NULL DEFAULT 'nas-ai',
    state TEXT NOT NULL DEFAULT 'submitted',
    input TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    updated REAL NOT NULL,
    token_id TEXT NOT NULL DEFAULT '',
    token_name TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    status_message TEXT NOT NULL DEFAULT '',
    stage_started_at REAL,
    stage_ai_waiting_at REAL,
    stage_finished_at REAL
);
CREATE INDEX IF NOT EXISTS a2a_tasks_req ON a2a_tasks(requester, created);
CREATE TABLE IF NOT EXISTS a2a_tokens (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    agent TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created REAL NOT NULL,
    expires_at REAL,
    revoked_at REAL,
    last_used_at REAL
);
CREATE TABLE IF NOT EXISTS daily_usage (
    day TEXT NOT NULL,
    user TEXT NOT NULL,
    kind TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, user, kind)
);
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
    cols = {r[1] for r in c.execute("PRAGMA table_info(a2a_tasks)")}
    for col in ("token_id", "token_name", "agent", "status_message"):
        if cols and col not in cols:
            c.execute(f"ALTER TABLE a2a_tasks ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
    for col in ("stage_started_at", "stage_ai_waiting_at", "stage_finished_at"):
        if cols and col not in cols:
            c.execute(f"ALTER TABLE a2a_tasks ADD COLUMN {col} REAL")
    tcols = {r[1] for r in c.execute("PRAGMA table_info(a2a_tokens)")}
    if tcols and "last_used_at" not in tcols:
        c.execute("ALTER TABLE a2a_tokens ADD COLUMN last_used_at REAL")


def conn() -> sqlite3.Connection:
    global _conn, HAS_TRIGRAM
    with _lock:
        if _conn is None:
            c = sqlite3.connect(_path(), check_same_thread=False, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("PRAGMA foreign_keys=ON")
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


_write_lock = threading.RLock()


@contextmanager
def write_tx():
    """다단계 쓰기를 한 덩어리로. 같은 프로세스 안에서는 쓰기 락으로 직렬화하고,
    다른 프로세스와는 busy_timeout 이 기다려 준다."""
    with _write_lock:
        c = conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")


def audit(user: str, tool: str, ok: bool = True, detail: str = "") -> None:
    """누가 어떤 도구를 썼는지 기록 (실패해도 도구 실행을 막지 않음)."""
    try:
        with _write_lock:
            conn().execute(
                "INSERT INTO audit_log(ts, user, tool, ok, detail) VALUES (?,?,?,?,?)",
                (time.time(), user, tool, 1 if ok else 0, detail[:200]),
            )
    except Exception:  # noqa: BLE001 - 감사 로그 실패가 본 작업을 깨면 안 됨
        pass


def audit_recent(limit: int = 50, user: str | None = None) -> list[dict]:
    q = "SELECT ts, user, tool, ok, detail FROM audit_log"
    args: tuple = ()
    if user:
        q += " WHERE user=?"
        args = (user,)
    q += " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in conn().execute(q, (*args, limit))]
