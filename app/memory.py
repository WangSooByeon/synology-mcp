"""메모리: 검색 기록, 알아낸 사실, 사용자 취향을 NAS에 저장하고 다시 찾아본다.

Claude, Gemini 등 어떤 클라이언트로 접속해도 같은 기억을 공유한다.
"""

from __future__ import annotations

import datetime as dt
import re
import time

from . import db
from .users import me

KINDS = ("search", "finding", "preference", "note")


def _u(user: str | None) -> str:
    return user or me().name


def save(content: str, kind: str = "note", tags: str = "", source: str = "", user: str | None = None) -> int:
    content = content.strip()
    if not content:
        raise ValueError("저장할 내용이 비어 있어요.")
    if kind not in KINDS:
        kind = "note"
    cur = db.conn().execute(
        "INSERT INTO memories(ts, kind, content, tags, source, user) VALUES (?,?,?,?,?,?)",
        (time.time(), kind, content[:4000], tags.strip()[:200], source[:500], _u(user)),
    )
    return int(cur.lastrowid)


def log_search(tool: str, query: str, top: list[dict] | None = None, user: str | None = None) -> None:
    """검색할 때마다 자동 기록 (같은 검색어를 1시간 안에 또 하면 생략)."""
    c = db.conn()
    content = f"[{tool}] {query}"
    recent = c.execute(
        "SELECT 1 FROM memories WHERE kind='search' AND content=? AND ts>? AND user=?",
        (content, time.time() - 3600, _u(user)),
    ).fetchone()
    if recent:
        return
    src = " | ".join(f"{d.get('title', '')[:40]} {d.get('url', '')}" for d in (top or [])[:5])
    save(content, "search", tags=tool, source=src, user=user)


def _terms(q: str) -> list[str]:
    return [t for t in re.split(r"\s+", q.strip()) if t]


def search(query: str, limit: int = 10, kinds: tuple[str, ...] | None = None, user: str | None = None) -> list[dict]:
    c = db.conn()
    terms = _terms(query)
    if not terms:
        return recent(limit, kinds, user)
    rows: list = []
    kind_sql = " AND m.user=?"
    params: list = [_u(user)]
    if kinds:
        kind_sql += f" AND m.kind IN ({','.join('?' * len(kinds))})"
        params += list(kinds)
    long_terms = [t for t in terms if len(t) >= 3]
    if db.HAS_TRIGRAM and long_terms:
        match = " OR ".join('"' + t.replace('"', '') + '"' for t in long_terms)
        rows = c.execute(
            f"SELECT m.* FROM memories_fts f JOIN memories m ON m.id=f.rowid "
            f"WHERE memories_fts MATCH ?{kind_sql} ORDER BY bm25(memories_fts), m.ts DESC LIMIT ?",
            [match, *params, limit],
        ).fetchall()
    if len(rows) < limit:
        # 두 글자 단어(예: '냉장고'는 되지만 '쿠션'은 trigram이 안 됨)는 LIKE로 보충
        like = " OR ".join(["m.content LIKE ? OR m.tags LIKE ?"] * len(terms))
        lp = [x for t in terms for x in (f"%{t}%", f"%{t}%")]
        seen = {r["id"] for r in rows}
        more = c.execute(
            f"SELECT m.* FROM memories m WHERE ({like}){kind_sql} ORDER BY m.ts DESC LIMIT ?",
            [*lp, *params, limit * 2],
        ).fetchall()
        rows += [r for r in more if r["id"] not in seen]
    return [dict(r) for r in rows[:limit]]


def recent(limit: int = 20, kinds: tuple[str, ...] | None = None, user: str | None = None) -> list[dict]:
    sql, params = "SELECT * FROM memories WHERE user=?", [_u(user)]
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        params += list(kinds)
    rows = db.conn().execute(sql + " ORDER BY ts DESC LIMIT ?", [*params, limit]).fetchall()
    return [dict(r) for r in rows]


def delete(memory_id: int, user: str | None = None) -> bool:
    cur = db.conn().execute("DELETE FROM memories WHERE id=? AND user=?", (memory_id, _u(user)))
    return cur.rowcount > 0


def fmt(rows: list[dict], with_source: bool = False) -> str:
    label = {"search": "검색", "finding": "알아낸 것", "preference": "취향", "note": "메모"}
    out = []
    for r in rows:
        t = dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d")
        tag = f" #{r['tags']}" if r["tags"] and r["kind"] != "search" else ""
        out.append(f"- (#{r['id']} {t} {label.get(r['kind'], r['kind'])}) {r['content']}{tag}")
        if with_source and r.get("source"):
            out.append(f"  출처: {r['source'][:300]}")
    return "\n".join(out)


def context_for(query: str, user: str | None = None) -> str:
    """리서치 전에 붙일 '관련 기억': 취향 전부 + 관련 발견/메모/과거 검색."""
    prefs = recent(10, ("preference",), user)
    related = search(query, 8, ("finding", "note", "search"), user)
    if not prefs and not related:
        return ""
    parts = ["## 관련 기억 (이전 대화에서 저장된 내용)"]
    if prefs:
        parts += ["사용자 취향:", fmt(prefs)]
    if related:
        parts += ["관련 기록:", fmt(related)]
    return "\n".join(parts)
