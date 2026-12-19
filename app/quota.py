"""사용자별 일일 쿼터 (주인 API 키 비용 보호).

- Gemini / OpenRouter / research 호출을 사람·날짜별로 센다 (daily_usage 테이블).
- 주인은 기본 무제한, 가족 계정은 환경변수로 조절:
  QUOTA_GEMINI_DAILY(기본 50), QUOTA_OPENROUTER_DAILY(기본 50), QUOTA_RESEARCH_DAILY(기본 100)
  0 으로 두면 무제한.
"""

from __future__ import annotations

import datetime as dt
import os
from zoneinfo import ZoneInfo

from . import db, users
from .config import settings

_DEFAULTS = {"gemini": 50, "openrouter": 50, "research": 100, "photo_vision": 200}


class QuotaError(RuntimeError):
    pass


def limit(kind: str) -> int:
    raw = os.environ.get(f"QUOTA_{kind.upper()}_DAILY", "")
    try:
        return int(raw) if raw.strip() else _DEFAULTS.get(kind, 0)
    except ValueError:
        return _DEFAULTS.get(kind, 0)


def _today() -> str:
    try:
        return dt.datetime.now(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return dt.date.today().isoformat()


def _current_user_name() -> str:
    u = users.current.get()
    if u is not None:
        return u.name
    try:
        return users.me().name
    except Exception:  # noqa: BLE001
        return users.OWNER


def check_and_count(kind: str, user: str | None = None) -> None:
    """한도를 넘으면 QuotaError, 아니면 1회 사용으로 기록."""
    name = user or _current_user_name()
    lim = limit(kind)
    if name == users.OWNER or lim <= 0:
        return
    day = _today()
    with db.write_tx() as c:
        row = c.execute(
            "SELECT calls FROM daily_usage WHERE day=? AND user=? AND kind=?", (day, name, kind)
        ).fetchone()
        calls = row["calls"] if row else 0
        if calls >= lim:
            raise QuotaError(
                f"오늘 {kind} 사용 한도({lim}회)를 다 썼어요. 내일 다시 하거나 주인에게 한도를 늘려 달라고 하세요."
            )
        c.execute(
            "INSERT INTO daily_usage(day, user, kind, calls) VALUES (?,?,?,1) "
            "ON CONFLICT(day, user, kind) DO UPDATE SET calls=calls+1",
            (day, name, kind),
        )


def usage_today(user: str) -> dict[str, int]:
    rows = db.conn().execute(
        "SELECT kind, calls FROM daily_usage WHERE day=? AND user=?", (_today(), user)
    )
    return {r["kind"]: r["calls"] for r in rows}
