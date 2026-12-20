"""쇼핑 가격: 네이버 쇼핑 → 다나와 순서로 검색, 상품 주소에서 가격 직접 읽기."""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote_plus, urlparse

import httpx
from bs4 import BeautifulSoup

from . import naver
from .browser import pool
from .config import settings

log = logging.getLogger(__name__)

DANAWA_SEARCH = "https://search.danawa.com/dsearch.php?query={q}&tab=goods"
_WON = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{3,9})\s*원")
_BLOCK = ("비정상적인", "자동입력 방지", "captcha", "Access Denied", "보안 확인", "접속이 일시적으로 제한")


class ShopError(RuntimeError):
    pass


def _num(v) -> int | None:
    if isinstance(v, (int, float)) and v > 0:
        return int(v)
    if isinstance(v, str):
        d = re.sub(r"[^0-9.]", "", v).split(".")[0]
        return int(d) if d and 2 <= len(d) <= 10 else None
    return None


def blocked(html: str) -> bool:
    head = html[:20000]
    return any(b in head for b in _BLOCK)


# ---- 다나와 검색 ----------------------------------------------------------------


def parse_danawa(html: str, limit: int = 20) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    items: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"pcode=(\d+)", href) if ("prod.danawa.com/info" in href or href.startswith("/info/")) else None
        if not m:
            continue
        pcode = m.group(1)
        li = a.find_parent("li") or a.find_parent("div")
        cur = items.setdefault(pcode, {"title": "", "url": f"https://prod.danawa.com/info/?pcode={pcode}",
                                       "snippet": "", "source": "danawa", "price": None, "max_price": None,
                                       "mall": "다나와 최저가", "brand": "", "maker": "", "category": "",
                                       "product_id": f"danawa:{pcode}", "_li": li})
        text = a.get_text(" ", strip=True)
        in_name = any("prod_name" in " ".join(p.get("class", [])) for p in [a, *a.parents][:3])
        if text and not _WON.search(text) and (in_name or (not cur["title"] and 6 <= len(text) <= 150)):
            if in_name or len(text) > len(cur["title"]):
                cur["title"] = text
    out = []
    for it in items.values():
        li = it.pop("_li")
        if li is not None and it["price"] is None:
            sect = li.select_one("[class*=price_sect] strong, .price_sect strong, .prc_c, strong.num")
            it["price"] = _num(sect.get_text()) if sect else None
            if it["price"] is None:
                m = _WON.search(li.get_text(" ", strip=True))
                it["price"] = _num(m.group(1)) if m else None
        if it["title"] and it["price"]:
            out.append(it)
    return out[:limit]


async def danawa_search(query: str, limit: int = 20) -> list[dict]:
    url = DANAWA_SEARCH.format(q=quote_plus(query))
    html = ""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     headers={"User-Agent": settings.user_agent, "Referer": "https://www.danawa.com/"}) as c:
            r = await c.get(url)
            html = r.text if r.status_code == 200 else ""
    except httpx.HTTPError as e:
        log.info("다나와 HTTP 실패: %s", e)
    items = parse_danawa(html, limit) if html else []
    if not items:
        _, html = await pool.get_html(url, settle_ms=1500)
        if blocked(html):
            raise ShopError("다나와가 자동 접속을 막았어요.")
        items = parse_danawa(html, limit)
    return items


_LOWEST = re.compile(r"최저\s*(?:가)?\s*[:：]?\s*(\d{1,3}(?:,\d{3})+|\d{4,9})\s*원")


def price_from_text(text: str) -> int | None:
    """본문 글에서 가격: '최저 45,740원' 우선, 없으면 '판매가/할인가' 근처, 그래도 없으면 첫 'N원'."""
    m = _LOWEST.search(text)
    if m:
        return _num(m.group(1))
    m = re.search(r"(?:판매가|할인가|혜택가|가격)\s*[:：]?\s*(\d{1,3}(?:,\d{3})+)\s*원", text)
    if m:
        return _num(m.group(1))
    m = _WON.search(text)
    return _num(m.group(1)) if m else None


_DANAWA_CODE = re.compile(r"danawa\.com/[^?#]*\?(?:[^#]*&)?(?:pcode|code)=(\d+)")


async def tavily_danawa(query: str, limit: int = 10) -> list[dict]:
    """다나와가 NAS 접속을 막아서, Tavily 검색으로 다나와 상품 페이지와 최저가를 찾는다."""
    from . import tavily

    if not tavily.configured():
        raise ShopError("Tavily 키가 없어요.")
    res = await tavily.search(f"{query} 최저가", limit, domains=["danawa.com"], source="danawa")
    if not any(_DANAWA_CODE.search(r["url"]) for r in res):
        res = await tavily.search(f"다나와 {query} 최저가", 20, source="danawa")
    out = []
    for r in res:
        m = _DANAWA_CODE.search(r["url"])
        price = price_from_text(r["snippet"])
        if not m or not price:
            continue
        title = re.sub(r"\s*[:：]\s*다나와.*$", "", r["title"]).strip()
        if any(o["product_id"] == f"danawa:{m.group(1)}" for o in out):
            continue
        out.append({"title": title, "url": f"https://prod.danawa.com/info/?pcode={m.group(1)}", "snippet": "",
                    "source": "danawa(tavily)", "price": price, "max_price": None, "mall": "다나와 최저가",
                    "brand": "", "maker": "", "category": "", "product_id": f"danawa:{m.group(1)}"})
    return out


_skip_until: dict[str, float] = {}
SKIP_SEC = 6 * 3600


def _skip(name: str) -> bool:
    import time

    return _skip_until.get(name, 0) > time.time()


def _mark_blocked(name: str) -> None:
    import time

    _skip_until[name] = time.time() + SKIP_SEC


async def search(query: str, limit: int = 20) -> list[dict]:
    """네이버 쇼핑 → 다나와 → Tavily로 다나와. 막힌 곳은 6시간 동안 건너뜀. 다 안 되면 이유를 모아서 알려줌."""
    errors = []
    sources = [("다나와", lambda: danawa_search(query, limit))]
    if settings.naver_search_enabled:
        sources.insert(0, ("네이버 쇼핑", lambda: naver.search("shop", query, limit, "sim")))
    for name, fn in sources:
        if _skip(name):
            errors.append(f"{name}: 자동 접속 차단 (잠시 건너뜀)")
            continue
        try:
            items = await fn()
            if items:
                return items
            errors.append(f"{name}: 결과 없음")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            if any(w in str(e) for w in ("막", "차단", "제한")):
                _mark_blocked(name)
    try:
        items = await tavily_danawa(query, min(limit, 20))
        if items:
            return items
        errors.append("Tavily(다나와): 결과 없음")
    except Exception as e:  # noqa: BLE001
        errors.append(f"Tavily(다나와): {e}")
    raise ShopError(" / ".join(errors))


# ---- 상품 주소에서 가격 읽기 --------------------------------------------------------


def _ld_prices(node, out: list) -> None:
    if isinstance(node, dict):
        for k in ("lowPrice", "price"):
            if k in node and (p := _num(node[k])):
                out.append(p)
        for v in node.values():
            _ld_prices(v, out)
    elif isinstance(node, list):
        for v in node:
            _ld_prices(v, out)


_JS_PRICE = [
    r'"discountedSalePrice"\s*:\s*(\d+)',     # 네이버 스마트스토어
    r'"finalPrice"\s*:\s*"?([\d,]+)',          # 쿠팡 등
    r'"lowPrice"\s*:\s*"?([\d,]+)',
    r'"salePrice"\s*:\s*"?([\d,]+)',
    r'"sellPrice"\s*:\s*"?([\d,]+)',
]
_CSS_PRICE = [
    ".lwst_prc .prc_c", ".lowest_price .prc_c",  # 다나와
    ".total-price strong", ".prod-sale-price .total-price",  # 쿠팡
    "[class*=final-price]", "[class*=sale_price]", "[class*=salePrice]", "[class*=price_real]",
]


def parse_product(html: str, url: str = "") -> dict:
    """상품 페이지에서 제목과 가격을 찾는다 (JSON-LD → 메타태그 → 사이트별 → 페이지 속 데이터)."""
    soup = BeautifulSoup(html, "lxml")
    title = ""
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        title = og["content"].strip()
    elif soup.title:
        title = soup.title.get_text(strip=True)
    prices: list[int] = []
    how = ""
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            _ld_prices(json.loads(sc.string or sc.get_text() or "{}"), prices)
        except ValueError:
            continue
    if prices:
        how = "json-ld"
    if not prices:
        for attrs in ({"property": "product:price:amount"}, {"property": "og:price:amount"},
                      {"itemprop": "price"}, {"name": "price"}):
            tag = soup.find("meta", attrs=attrs) or soup.find(attrs=attrs)
            if tag and (p := _num(tag.get("content") or tag.get_text())):
                prices.append(p)
                how = "meta"
                break
    if not prices:
        for sel in _CSS_PRICE:
            el = soup.select_one(sel)
            if el and (p := _num(el.get_text())):
                prices.append(p)
                how = "page"
                break
    if not prices:
        for pat in _JS_PRICE:
            m = re.search(pat, html)
            if m and (p := _num(m.group(1))):
                prices.append(p)
                how = "data"
                break
    host = urlparse(url).netloc.removeprefix("www.").removeprefix("m.")
    return {"title": title, "price": min(prices) if prices else None, "how": how, "mall": host, "url": url}


async def _tavily_product(url: str) -> dict | None:
    from . import tavily

    if not tavily.configured():
        return None
    try:
        text = await tavily.extract(url)
    except Exception as e:  # noqa: BLE001
        log.info("Tavily extract 실패: %s", e)
        return None
    price = price_from_text(text)
    if not price:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first = next((ln.lstrip("#").strip() for ln in lines if ln.startswith("#") and len(ln) >= 8), "") \
        or next((ln for ln in lines if len(ln) >= 12 and not ln.startswith(("[", "!", "*", "-"))), "")
    first = re.sub(r"\s*[:：|]\s*다나와.*$", "", first)
    return {"title": first[:120], "price": price, "how": "tavily", "mall": urlparse(url).netloc.removeprefix("www."),
            "url": url}


async def product_price(url: str) -> dict:
    if not url.startswith(("http://", "https://")):
        raise ShopError("상품 주소(https://...)를 넣어 주세요.")
    html = ""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     headers={"User-Agent": settings.user_agent,
                                              "Accept-Language": "ko-KR,ko;q=0.9"}) as c:
            r = await c.get(url)
            if r.status_code == 200:
                html = r.text
                url = str(r.url)
    except httpx.HTTPError as e:
        log.info("상품 페이지 HTTP 실패: %s", e)
    info = parse_product(html, url) if html and not blocked(html) else {"price": None}
    if not info.get("price"):
        try:
            final, html = await pool.get_html(url, settle_ms=2500)
            if not blocked(html):
                info = parse_product(html, final)
        except Exception as e:  # noqa: BLE001
            log.info("상품 페이지 브라우저 실패: %s", e)
    if not info.get("price"):
        info = await _tavily_product(url) or info
    if not info.get("price"):
        raise ShopError(f"{urlparse(url).netloc} 에서 가격을 읽지 못했어요 (자동 접속 차단일 수 있어요). "
                        "다나와 상품 주소나 다른 쇼핑몰 주소로 해 보세요.")
    info["title"] = info["title"] or url
    return info
