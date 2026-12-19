"""키워드 정기 리서치 워치: 주기적으로 research.gather를 돌려 새 글만 알린다.

- 사용자별 워치(검색어+모드)를 저장하고, 이미 본 글 주소(seen_urls)는 다시 알리지 않는다.
- 협찬 문서는 gather가 이미 걸러내지만, 그래도 sponsored 플래그가 있으면 제외한다.
- 쿼터: gather 내부의 research 쿼터가 워치 주인 기준으로 세어지도록 사용자 컨텍스트를
  세팅해서 호출한다 (백그라운드 루프에서는 요청 사용자가 없어 주인으로 세어지는 것을 방지).
  거기에 워치 수 자체도 사용자당 상한을 둔다.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import logging
import os
import time

from . import db, notify, research, users
from .text import truncate
from .users import me

log = logging.getLogger(__name__)

MAX_WATCHES_PER_USER = 10
MAX_SEEN_URLS = 500  # 워치당 기억할 본 글 주소 상한 (오래된 것부터 버림)
MODES = ("general", "product")
ALL = "*"


class WatchError(RuntimeError):
    pass


# ---- 저장소 -------------------------------------------------------------------


def _table() -> None:
    db.conn().execute(
        "CREATE TABLE IF NOT EXISTS research_watches ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " user TEXT NOT NULL,"
        " query TEXT NOT NULL,"
        " mode TEXT NOT NULL DEFAULT 'general',"
        " created_at REAL NOT NULL,"
        " last_checked REAL,"
        " seen_urls TEXT NOT NULL DEFAULT '[]')"
    )
    db.conn().execute("CREATE INDEX IF NOT EXISTS research_watches_user ON research_watches(user)")


def _user(user: str | None) -> str:
    return user or me().name


def _row_dict(row) -> dict:
    d = dict(row)
    seen = d.get("seen_urls")
    if isinstance(seen, str):
        try:
            seen = json.loads(seen)
        except ValueError:
            seen = []
    d["seen_urls"] = [u for u in seen if isinstance(u, str)] if isinstance(seen, list) else []
    return d


def add_watch(user: str | None, query: str, mode: str = "general") -> dict:
    """워치 추가. 같은 사용자+검색어+모드면 기존 워치를 돌려준다(created=False)."""
    user = _user(user)
    query = (query or "").strip()
    if not query:
        raise WatchError("검색어를 주세요.")
    if mode not in MODES:
        raise WatchError(f"모드는 {'/'.join(MODES)} 중 하나예요.")
    _table()
    with db.write_tx() as c:
        row = c.execute(
            "SELECT * FROM research_watches WHERE user=? AND query=? AND mode=?", (user, query, mode)
        ).fetchone()
        if row:
            return {**_row_dict(row), "created": False}
        count = c.execute("SELECT COUNT(*) FROM research_watches WHERE user=?", (user,)).fetchone()[0]
        if count >= MAX_WATCHES_PER_USER:
            raise WatchError(
                f"리서치 워치는 사용자당 {MAX_WATCHES_PER_USER}개까지예요. 안 보는 워치를 먼저 지워 주세요."
            )
        cur = c.execute(
            "INSERT INTO research_watches(user, query, mode, created_at) VALUES (?,?,?,?)",
            (user, query, mode, time.time()),
        )
        row = c.execute("SELECT * FROM research_watches WHERE id=?", (cur.lastrowid,)).fetchone()
        return {**_row_dict(row), "created": True}


def list_watches(user: str | None) -> list[dict]:
    """user='*' 이면 모든 사람 것 (백그라운드 확인용). seen_urls는 목록으로 풀어 돌려준다."""
    _table()
    if user == ALL:
        rows = db.conn().execute("SELECT * FROM research_watches ORDER BY user, id").fetchall()
    else:
        rows = db.conn().execute(
            "SELECT * FROM research_watches WHERE user=? ORDER BY id", (_user(user),)
        ).fetchall()
    return [_row_dict(r) for r in rows]


def remove_watch(user: str | None, watch_id: int | str) -> bool:
    """번호로 워치 삭제. 다른 사람 워치는 지울 수 없다."""
    _table()
    if not (isinstance(watch_id, int) or str(watch_id).strip().isdigit()):
        return False
    cur = db.conn().execute(
        "DELETE FROM research_watches WHERE user=? AND id=?", (_user(user), int(watch_id))
    )
    return cur.rowcount > 0


def fmt_watch(w: dict) -> str:
    t = (
        dt.datetime.fromtimestamp(w["last_checked"]).strftime("%m-%d %H:%M")
        if w.get("last_checked")
        else "아직 확인 안 함"
    )
    mode = " · 상품" if w.get("mode") == "product" else ""
    return f"#{w['id']} '{w['query']}'{mode} · 마지막 확인 {t} · 본 글 {len(w.get('seen_urls') or [])}건"


# ---- 확인 ---------------------------------------------------------------------


def _url_key(url: str) -> str:
    return (url or "").split("#")[0].rstrip("/").lower()


async def _gather(watch: dict, gather_fn) -> dict:
    """gather_fn(query, mode) 주입 가능(테스트용, 동기/비동기 모두). 없으면 research.gather.

    실제 gather는 워치 주인을 현재 사용자로 세팅해 research 쿼터가 그 사람 기준으로
    세어지게 한다. 쿼터 초과(QuotaError)는 그대로 올려보낸다.
    """
    if gather_fn is not None:
        got = gather_fn(watch["query"], watch.get("mode") or "general")
        return await got if inspect.isawaitable(got) else got
    owner = watch.get("user") or users.OWNER
    token = users.current.set(users.User(name=owner))
    try:
        return await research.gather(watch["query"], mode=watch.get("mode") or "general")
    finally:
        users.current.reset(token)


async def check_watch(watch: dict, gather_fn=None, notify_fn=None) -> list[dict]:
    """워치 하나 확인 → 새 글 목록. seen_urls를 갱신하고, 새 글이 있으면 알림을 보낸다.

    알림 실패는 확인 자체를 실패로 만들지 않는다. gather 실패(쿼터 포함)는 그대로 전파되고
    last_checked/seen_urls는 갱신되지 않아 다음 주기에 다시 시도한다.
    """
    watch = _row_dict(watch) if isinstance(watch.get("seen_urls"), str) else dict(watch)
    result = await _gather(watch, gather_fn)
    seen_urls = list(watch.get("seen_urls") or [])
    seen_keys = {_url_key(u) for u in seen_urls}

    new_docs: list[dict] = []
    for doc in result.get("documents") or []:
        if doc.get("sponsored"):
            continue  # 협찬 글은 새 글로도, 본 글로도 세지 않음
        url = doc.get("url") or ""
        if not url or _url_key(url) in seen_keys:
            continue
        seen_keys.add(_url_key(url))
        seen_urls.append(url)
        new_docs.append(doc)

    if watch.get("id") is not None:
        _table()
        db.conn().execute(
            "UPDATE research_watches SET last_checked=?, seen_urls=? WHERE id=?",
            (time.time(), json.dumps(seen_urls[-MAX_SEEN_URLS:], ensure_ascii=False), watch["id"]),
        )

    if new_docs:
        lines = [f"- {truncate(d.get('title') or d['url'], 80)}\n  {d['url']}" for d in new_docs[:5]]
        if len(new_docs) > 5:
            lines.append(f"외 {len(new_docs) - 5}건")
        title = f"🔎 새 글 {len(new_docs)}건: {watch['query']}"
        body = "\n".join(lines)
        try:
            send = notify_fn or notify.send
            got = send(title, body, new_docs[0]["url"], user=watch.get("user") or users.OWNER)
            if inspect.isawaitable(got):
                await got
        except Exception as e:  # noqa: BLE001 - 알림 실패해도 새 글 탐지는 성공으로
            log.warning("리서치 워치 알림 실패 #%s: %s", watch.get("id"), e)
    return new_docs


async def check_all(gather_fn=None, notify_fn=None, delay: float = 1.0) -> dict:
    """모든 사용자 워치 확인 → {"watches": 처리 수, "new": 새 글 수, "errors": [{id, error}]}.

    워치 하나가 실패해도(쿼터 초과 포함) 나머지는 계속 확인한다.
    """
    watches = list_watches(ALL)
    total_new = 0
    errors: list[dict] = []
    for i, w in enumerate(watches):
        try:
            total_new += len(await check_watch(w, gather_fn=gather_fn, notify_fn=notify_fn))
        except Exception as e:  # noqa: BLE001
            log.warning("리서치 워치 확인 실패 #%s: %s", w["id"], e)
            errors.append({"id": w["id"], "error": str(e)})
        if delay and i < len(watches) - 1:
            await asyncio.sleep(delay)
    return {"watches": len(watches), "new": total_new, "errors": errors}


def _interval_hours() -> float:
    try:
        return max(0.5, float(os.environ.get("RESEARCH_WATCH_HOURS", "6")))
    except ValueError:
        return 6.0


async def loop(interval_hours: float | None = None, initial_delay: float = 300) -> None:
    """백그라운드: 시작 후 initial_delay초 쉬고, 이후 interval_hours(기본 6시간)마다 전체 확인."""
    await asyncio.sleep(initial_delay)
    while True:
        if list_watches(ALL):
            try:
                res = await check_all()
                log.info("리서치 워치 확인 %d건, 새 글 %d건", res["watches"], res["new"])
            except Exception as e:  # noqa: BLE001
                log.warning("리서치 워치 루프 오류: %s", e, exc_info=True)
        await asyncio.sleep((interval_hours or _interval_hours()) * 3600)
