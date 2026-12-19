"""최저가 추적: 네이버 쇼핑 → 다나와 검색, 또는 상품 주소의 가격을 주기적으로 확인하고, 내려가면 알림."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

from . import db, notify, shopping
from .config import settings
from .users import me

log = logging.getLogger(__name__)


class PriceError(RuntimeError):
    pass


def _match(items: list[dict], product_id: str, query: str) -> dict | None:
    """같은 상품을 찾는다: productId가 있으면 그것으로, 없으면 검색어 단어가 모두 들어간 것 중 최저가."""
    priced = [i for i in items if i.get("price")]
    if product_id:
        same = [i for i in priced if i.get("product_id") == product_id]
        return min(same, key=lambda i: i["price"]) if same else None
    words = [w.lower() for w in query.split() if len(w) >= 2]
    ok = [i for i in priced if all(w in i["title"].lower() for w in words)] or priced[:5]
    return min(ok, key=lambda i: i["price"]) if ok else None


URL_MODE = "url"


def is_url_watch(w: dict) -> bool:
    return w.get("product_id") == URL_MODE or str(w.get("query", "")).startswith(("http://", "https://"))


async def _lookup(query: str, product_id: str) -> dict | None:
    if product_id == URL_MODE or query.startswith(("http://", "https://")):
        try:
            info = await shopping.product_price(query)
        except shopping.ShopError as e:
            raise PriceError(str(e)) from e
        return {"title": info["title"], "price": info["price"], "url": info["url"], "mall": info["mall"],
                "product_id": URL_MODE}
    try:
        items = await shopping.search(query, 40)
    except shopping.ShopError as e:
        raise PriceError(f"가격 검색이 모두 실패했어요 ({e}). 상품 페이지 주소로 추적해 보세요.") from e
    return _match(items, product_id, query)


async def add(query: str, target_price: int | None = None, product_id: str = "", user: str | None = None) -> dict:
    user = user or me().name
    query = query.strip()
    if query.startswith(("http://", "https://")):
        product_id = URL_MODE
    hit = await _lookup(query, product_id)
    if not hit:
        raise PriceError("검색 결과에서 상품을 못 찾았어요. 검색어를 조금 더 구체적으로 쓰거나 상품 주소를 주세요.")
    now = time.time()
    c = db.conn()
    cur = c.execute(
        "INSERT INTO price_watches(created, query, product_id, title, target_price, last_price, lowest_price,"
        " last_url, last_mall, last_checked, user) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (now, query, product_id, hit["title"], target_price, hit["price"], hit["price"], hit["url"], hit.get("mall", ""),
         now, user),
    )
    wid = int(cur.lastrowid)
    c.execute(
        "INSERT INTO price_history(watch_id, ts, price, mall, url) VALUES (?,?,?,?,?)",
        (wid, now, hit["price"], hit.get("mall", ""), hit["url"]),
    )
    return {"id": wid, **hit}


ALL = "*"


def list_watches(user: str | None = None, active_only: bool = True) -> list[dict]:
    """user=ALL 이면 모든 사람 것 (백그라운드 확인용)."""
    user = user or me().name
    sql, params = "SELECT * FROM price_watches WHERE 1=1", []
    if user != ALL:
        sql += " AND user=?"
        params.append(user)
    if active_only:
        sql += " AND active=1"
    return [dict(r) for r in db.conn().execute(sql + " ORDER BY id", params).fetchall()]


def remove(watch_id: int, user: str | None = None) -> bool:
    return db.conn().execute(
        "UPDATE price_watches SET active=0 WHERE id=? AND user=?", (watch_id, user or me().name)
    ).rowcount > 0


def history(watch_id: int, days: int = 30, user: str | None = None) -> list[dict]:
    rows = db.conn().execute(
        "SELECT h.* FROM price_history h JOIN price_watches w ON w.id=h.watch_id "
        "WHERE h.watch_id=? AND w.user=? AND h.ts>? ORDER BY h.ts",
        (watch_id, user or me().name, time.time() - days * 86400),
    ).fetchall()
    return [dict(r) for r in rows]


def should_alert(w: dict, new_price: int) -> str | None:
    if w["target_price"] and new_price <= w["target_price"] and (w["last_price"] or 10**12) > w["target_price"]:
        return f"목표가 {w['target_price']:,}원 이하로 내려갔어요!"
    if w["lowest_price"] and new_price < w["lowest_price"]:
        drop = w["lowest_price"] - new_price
        return f"추적 이후 최저가예요 ({drop:,}원 ↓)"
    return None


async def check_one(w: dict) -> dict:
    hit = await _lookup(w["query"], w["product_id"] or "")
    now = time.time()
    if not hit:
        db.conn().execute("UPDATE price_watches SET last_checked=? WHERE id=?", (now, w["id"]))
        return {"id": w["id"], "found": False}
    price = hit["price"]
    alert = should_alert(w, price)
    c = db.conn()
    c.execute(
        "INSERT INTO price_history(watch_id, ts, price, mall, url) VALUES (?,?,?,?,?)",
        (w["id"], now, price, hit.get("mall", ""), hit["url"]),
    )
    c.execute(
        "UPDATE price_watches SET last_price=?, lowest_price=MIN(COALESCE(lowest_price, ?), ?), last_url=?,"
        " last_mall=?, last_checked=? WHERE id=?",
        (price, price, price, hit["url"], hit.get("mall", ""), now, w["id"]),
    )
    if alert:
        await notify.send(
            f"💸 가격 알림: {w['title'][:40]}", f"{price:,}원 ({hit.get('mall', '')}) - {alert}", hit["url"],
            user=w.get("user") or "owner",
        )
    return {"id": w["id"], "found": True, "price": price, "alert": alert, "url": hit["url"], "mall": hit.get("mall", "")}


async def check_all(user: str | None = None) -> list[dict]:
    """user=None 이면 지금 요청한 사람 것만, ALL 이면 전부."""
    out = []
    for w in list_watches(user):
        try:
            out.append(await check_one(w))
        except Exception as e:  # noqa: BLE001
            log.warning("가격 확인 실패 #%s: %s", w["id"], e)
            out.append({"id": w["id"], "error": str(e)})
        await asyncio.sleep(1)
    return out


async def loop() -> None:
    """백그라운드: PRICE_CHECK_HOURS 마다 전체 확인."""
    await asyncio.sleep(60)
    while True:
        if list_watches(ALL):
            try:
                res = await check_all(ALL)
                log.info("가격 확인 %d건 완료", len(res))
            except Exception as e:  # noqa: BLE001
                log.warning("가격 확인 루프 오류: %s", e, exc_info=True)
        await asyncio.sleep(max(1, settings.price_check_hours) * 3600)


def fmt_watch(w: dict) -> str:
    t = dt.datetime.fromtimestamp(w["last_checked"]).strftime("%m-%d %H:%M") if w["last_checked"] else "-"
    target = f" · 목표 {w['target_price']:,}원" if w["target_price"] else ""
    return (
        f"#{w['id']} {w['title']}\n   현재 {w['last_price'] or 0:,}원 ({w['last_mall']}) · 추적 최저 "
        f"{w['lowest_price'] or 0:,}원{target} · 확인 {t}\n   {w['last_url']}"
    )
