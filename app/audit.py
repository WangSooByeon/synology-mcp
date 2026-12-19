"""감사 로그 조회·집계 (audit_log + daily_usage + ai_usage).

- query(): 최근 N일 감사 로그(최신순)와 사용자별·도구별 집계, 사용자별 사용량 현황을 dict 로 돌려준다.
- fmt(): query() 결과를 한국어 마크다운 표로 요약한다 (MCP 도구 응답용).
- 테이블이 아직 없거나 비어 있어도 예외 없이 빈 결과를 돌려준다.
  (ai_usage 는 agent 가 처음 쓸 때 만들고, audit_log·daily_usage 는 db 스키마에 있다.)
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

from . import db
from .config import settings

MAX_DAYS = 3650
MAX_LIMIT = 1000


def _tz() -> dt.tzinfo:
    try:
        return ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001 - 잘못된 TZ 설정이면 로컬 시간으로
        return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=_tz()).isoformat(timespec="seconds")


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _table_exists(c: sqlite3.Connection, name: str) -> bool:
    row = c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _rows(c: sqlite3.Connection, table: str, sql: str, args: tuple) -> list[dict]:
    """테이블이 없거나 열 구성이 달라 조회가 안 되면 빈 목록 (조회 도구가 죽으면 안 됨)."""
    if not _table_exists(c, table):
        return []
    try:
        return [dict(r) for r in c.execute(sql, args)]
    except sqlite3.Error:
        return []


def query(days: int = 7, user: str = "", tool: str = "", limit: int = 100) -> dict:
    """최근 감사 로그와 집계·사용량 현황.

    반환 dict:
    - days / since / until: 조회 기간 (since·until 은 ISO 문자열)
    - filters: {"user": ..., "tool": ...} (빈 문자열 = 전체)
    - total / failures: 기간·필터 안 전체 호출 수와 실패 수
    - entries: 최신순 로그 [{ts, time, user, tool, ok, detail}] (limit 개까지)
    - by_user / by_tool: [{user|tool, calls, failures, successes}] 호출 많은 순
    - usage: daily_usage(기간 합계·오늘)와 ai_usage(기간 시작 월부터의 월 단위 합계) 기반
      사용자별 현황 {"daily": [...], "today": [...], "ai": [...], "by_user": [...]}
    """
    days = _clamp_int(days, 7, 1, MAX_DAYS)
    limit = _clamp_int(limit, 100, 1, MAX_LIMIT)
    user = (user or "").strip() if isinstance(user, str) else ""
    tool = (tool or "").strip() if isinstance(tool, str) else ""

    now = time.time()
    since = now - days * 86400
    tz = _tz()
    start_day = dt.datetime.fromtimestamp(since, tz=tz).strftime("%Y-%m-%d")
    today = dt.datetime.fromtimestamp(now, tz=tz).strftime("%Y-%m-%d")
    start_month = dt.datetime.fromtimestamp(since, tz=tz).strftime("%Y-%m")

    c = db.conn()

    where = ["ts >= ?"]
    args: list[Any] = [since]
    if user:
        where.append("user = ?")
        args.append(user)
    if tool:
        where.append("tool = ?")
        args.append(tool)
    cond = " AND ".join(where)

    totals = _rows(
        c, "audit_log",
        f"SELECT COUNT(*) AS calls, COALESCE(SUM(CASE WHEN ok THEN 0 ELSE 1 END), 0) AS failures"
        f" FROM audit_log WHERE {cond}",
        tuple(args),
    )
    total = int(totals[0]["calls"]) if totals else 0
    failures = int(totals[0]["failures"]) if totals else 0

    raw_entries = _rows(
        c, "audit_log",
        f"SELECT ts, user, tool, ok, detail FROM audit_log WHERE {cond} ORDER BY id DESC LIMIT ?",
        (*args, limit),
    )
    entries = [
        {
            "ts": float(r["ts"]),
            "time": _iso(float(r["ts"])),
            "user": r["user"],
            "tool": r["tool"],
            "ok": bool(r["ok"]),
            "detail": r.get("detail") or "",
        }
        for r in raw_entries
    ]

    def _agg(column: str) -> list[dict]:
        rows = _rows(
            c, "audit_log",
            f"SELECT {column} AS name, COUNT(*) AS calls,"
            f" COALESCE(SUM(CASE WHEN ok THEN 0 ELSE 1 END), 0) AS failures"
            f" FROM audit_log WHERE {cond} GROUP BY {column} ORDER BY calls DESC, name",
            tuple(args),
        )
        return [
            {
                column: r["name"],
                "calls": int(r["calls"]),
                "failures": int(r["failures"]),
                "successes": int(r["calls"]) - int(r["failures"]),
            }
            for r in rows
        ]

    # ---- 사용량 (daily_usage: 일 단위 / ai_usage: 월 단위) ----
    user_cond = " AND user = ?" if user else ""
    user_args: tuple = (user,) if user else ()

    daily = _rows(
        c, "daily_usage",
        "SELECT user, kind, SUM(calls) AS calls FROM daily_usage WHERE day >= ?" + user_cond
        + " GROUP BY user, kind ORDER BY user, kind",
        (start_day, *user_args),
    )
    daily = [{"user": r["user"], "kind": r["kind"], "calls": int(r["calls"] or 0)} for r in daily]

    today_rows = _rows(
        c, "daily_usage",
        "SELECT user, kind, calls FROM daily_usage WHERE day = ?" + user_cond + " ORDER BY user, kind",
        (today, *user_args),
    )
    today_usage = [
        {"user": r["user"], "kind": r["kind"], "calls": int(r["calls"] or 0)} for r in today_rows
    ]

    ai = _rows(
        c, "ai_usage",
        "SELECT user, engine, SUM(calls) AS calls, SUM(in_tok) AS in_tok,"
        " SUM(out_tok) AS out_tok, SUM(usd) AS usd FROM ai_usage WHERE month >= ?" + user_cond
        + " GROUP BY user, engine ORDER BY user, engine",
        (start_month, *user_args),
    )
    ai = [
        {
            "user": r["user"],
            "engine": r["engine"],
            "calls": int(r["calls"] or 0),
            "in_tok": int(r["in_tok"] or 0),
            "out_tok": int(r["out_tok"] or 0),
            "usd": round(float(r["usd"] or 0.0), 4),
        }
        for r in ai
    ]

    by_user_usage: dict[str, dict] = {}

    def _usage_slot(name: str) -> dict:
        return by_user_usage.setdefault(
            name,
            {
                "user": name,
                "daily": {},
                "daily_total": 0,
                "today": {},
                "ai_calls": 0,
                "in_tok": 0,
                "out_tok": 0,
                "usd": 0.0,
                "engines": {},
            },
        )

    for r in daily:
        slot = _usage_slot(r["user"])
        slot["daily"][r["kind"]] = r["calls"]
        slot["daily_total"] += r["calls"]
    for r in today_usage:
        _usage_slot(r["user"])["today"][r["kind"]] = r["calls"]
    for r in ai:
        slot = _usage_slot(r["user"])
        slot["ai_calls"] += r["calls"]
        slot["in_tok"] += r["in_tok"]
        slot["out_tok"] += r["out_tok"]
        slot["usd"] = round(slot["usd"] + r["usd"], 4)
        slot["engines"][r["engine"]] = {
            "calls": r["calls"], "in_tok": r["in_tok"], "out_tok": r["out_tok"], "usd": r["usd"],
        }

    return {
        "days": days,
        "since": _iso(since),
        "until": _iso(now),
        "filters": {"user": user, "tool": tool},
        "total": total,
        "failures": failures,
        "successes": total - failures,
        "entries": entries,
        "by_user": _agg("user"),
        "by_tool": _agg("tool"),
        "usage": {
            "daily": daily,
            "today": today_usage,
            "ai": ai,
            "by_user": [by_user_usage[k] for k in sorted(by_user_usage)],
        },
    }


def _cell(value: Any) -> str:
    """마크다운 표 셀 이스케이프 (파이프·줄바꿈이 표를 깨지 않게)."""
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _agg_table(title: str, key: str, key_label: str, rows: list[dict]) -> list[str]:
    lines = [f"### {title}", ""]
    if not rows:
        lines.append("기록이 없어요.")
        return lines
    lines += [f"| {key_label} | 호출 | 성공 | 실패 |", "|---|---:|---:|---:|"]
    for r in rows:
        lines.append(
            f"| {_cell(r.get(key, ''))} | {r.get('calls', 0)} | {r.get('successes', 0)} | {r.get('failures', 0)} |"
        )
    return lines


def fmt(data: dict) -> str:
    """query() 결과를 한국어 마크다운 요약으로."""
    if not isinstance(data, dict):
        return "감사 로그를 불러오지 못했어요."
    days = data.get("days", 7)
    filters = data.get("filters") or {}
    cond = []
    if filters.get("user"):
        cond.append(f"사용자 `{filters['user']}`")
    if filters.get("tool"):
        cond.append(f"도구 `{filters['tool']}`")
    cond_text = f" ({', '.join(cond)})" if cond else ""

    lines = [
        f"## 감사 로그 — 최근 {days}일{cond_text}",
        "",
        f"- 기간: {str(data.get('since', ''))[:16].replace('T', ' ')} ~ "
        f"{str(data.get('until', ''))[:16].replace('T', ' ')}",
        f"- 전체 {data.get('total', 0)}회 호출 · 성공 {data.get('successes', 0)}회 · "
        f"실패 {data.get('failures', 0)}회",
        "",
    ]
    lines += _agg_table("사용자별", "user", "사용자", data.get("by_user") or [])
    lines.append("")
    lines += _agg_table("도구별", "tool", "도구", data.get("by_tool") or [])
    lines.append("")

    usage_rows = (data.get("usage") or {}).get("by_user") or []
    lines += ["### 사용자별 사용량", ""]
    if not usage_rows:
        lines.append("사용량 기록이 없어요.")
    else:
        lines += [
            "| 사용자 | 기간 쿼터 호출 | 오늘 | AI 호출 | 입력 토큰 | 출력 토큰 | 추정 비용 |",
            "|---|---:|---|---:|---:|---:|---:|",
        ]
        for r in usage_rows:
            today = ", ".join(f"{k} {v}" for k, v in sorted((r.get("today") or {}).items())) or "-"
            usd = f"${r['usd']:.2f}" if r.get("usd") else "-"
            lines.append(
                f"| {_cell(r.get('user', ''))} | {r.get('daily_total', 0)} | {_cell(today)} | "
                f"{r.get('ai_calls', 0)} | {r.get('in_tok', 0):,} | {r.get('out_tok', 0):,} | {usd} |"
            )
        lines.append("")
        lines.append("(AI 사용량은 월 단위 집계라 기간 시작 월부터 합산했어요.)")
    lines.append("")

    entries = data.get("entries") or []
    lines += [f"### 최근 기록 ({len(entries)}건)", ""]
    if not entries:
        lines.append("기록이 없어요.")
    else:
        lines += ["| 시각 | 사용자 | 도구 | 결과 | 상세 |", "|---|---|---|---|---|"]
        for e in entries:
            when = str(e.get("time", ""))[:16].replace("T", " ")
            result = "성공" if e.get("ok") else "실패"
            detail = _cell(e.get("detail", ""))[:80]
            lines.append(
                f"| {when} | {_cell(e.get('user', ''))} | {_cell(e.get('tool', ''))} | {result} | {detail} |"
            )
    return "\n".join(lines)
