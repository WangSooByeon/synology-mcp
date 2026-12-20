"""네이버 검색: 공식 검색 API 우선, 키가 없으면 브라우저로 검색 결과 화면을 읽는다."""

from __future__ import annotations

import logging
import re
from typing import Literal
from urllib.parse import quote_plus, urljoin

import httpx
from bs4 import BeautifulSoup

from .browser import pool
from .config import settings
from .text import strip_tags

log = logging.getLogger(__name__)

Kind = Literal["blog", "shop", "web", "news", "cafe", "kin"]
_API_PATH = {
    "blog": "blog",
    "shop": "shop",
    "web": "webkr",
    "news": "news",
    "cafe": "cafearticle",
    "kin": "kin",
}
API_BASE = "https://openapi.naver.com/v1/search/"
HUB_BASE = "https://naverapihub.apigw.ntruss.com/search/v1/"


def _normalize(kind: str, item: dict) -> dict:
    out = {
        "title": strip_tags(item.get("title")),
        "url": item.get("link") or item.get("originallink") or "",
        "snippet": strip_tags(item.get("description")),
        "source": f"naver_{kind}",
    }
    if kind == "blog":
        out["author"] = item.get("bloggername", "")
        out["date"] = item.get("postdate", "")
    elif kind == "news":
        out["date"] = item.get("pubDate", "")
        if item.get("originallink"):
            out["url"] = item["originallink"]
    elif kind == "cafe":
        out["author"] = item.get("cafename", "")
    elif kind == "shop":
        out.update(
            price=int(item["lprice"]) if str(item.get("lprice", "")).isdigit() else None,
            max_price=int(item["hprice"]) if str(item.get("hprice", "")).isdigit() else None,
            mall=item.get("mallName", ""),
            brand=item.get("brand", ""),
            maker=item.get("maker", ""),
            category=" > ".join(
                c for c in (item.get(f"category{i}") for i in range(1, 5)) if c
            ),
            product_id=item.get("productId", ""),
        )
    return out


def explain_api_error(e: Exception) -> str:
    """네이버 검색 API 오류를 쉬운 말로."""
    if isinstance(e, httpx.HTTPStatusError):
        code, body = e.response.status_code, e.response.text[:300]
        try:
            j = e.response.json()
            if isinstance(j.get("error"), dict):  # API HUB 형식
                ec, msg = str(j["error"].get("errorCode", "")), j["error"].get("message", "")
            else:
                ec, msg = str(j.get("errorCode", "")), j.get("errorMessage", "")
        except ValueError:
            ec, msg = "", body
        if code == 401 and ec == "024" and "scope" in msg.lower():
            return ("이 키(개발자센터 앱)에 '검색' API가 없어요. 개발자센터는 이제 검색 API 신규 등록이 막혀서, "
                    "네이버 API HUB에서 새 키를 받아 NAVER_HUB_CLIENT_ID / NAVER_HUB_CLIENT_SECRET 에 넣어야 해요")
        if code == 401 or ec == "024":
            return f"키가 틀렸어요 (Client ID/Secret 확인, {ec} {msg})"
        if code == 403:
            return f"이 앱에 '검색' API 사용 권한이 없어요. 네이버 개발자센터 → 내 애플리케이션 → API 설정에서 '검색'을 추가하세요 ({ec} {msg})"
        if code == 429 or ec == "010":
            return f"하루 사용 한도를 넘었어요. 자정(한국시간)에 풀려요 ({ec} {msg})"
        return f"HTTP {code}: {ec} {msg}"
    return f"{type(e).__name__}: {e}"


def _api_route(kind: str) -> tuple[str, dict] | None:
    """(URL, 헤더). API HUB 키가 있으면 우선. 쇼핑 검색은 HUB에 없어서 개발자센터 키로만."""
    if settings.has_naver_hub and kind != "shop":
        return HUB_BASE + _API_PATH[kind], {
            "X-NCP-APIGW-API-KEY-ID": settings.naver_hub_id,
            "X-NCP-APIGW-API-KEY": settings.naver_hub_secret,
        }
    if settings.has_naver_devcenter:
        return API_BASE + _API_PATH[kind] + ".json", {
            "X-Naver-Client-Id": settings.naver_client_id,
            "X-Naver-Client-Secret": settings.naver_client_secret,
        }
    return None


async def search_api(kind: Kind, query: str, display: int = 10, sort: str = "sim") -> list[dict]:
    route = _api_route(kind)
    if not route:
        raise RuntimeError("네이버 쇼핑 검색 API는 종료돼서 API HUB 키로는 쓸 수 없어요 (브라우저로 대신 검색)."
                           if kind == "shop" else "네이버 검색 API 키가 없어요.")
    url, headers = route
    params = {"query": query, "display": max(1, min(display, 100)), "start": 1}
    if kind in ("blog", "news", "cafe", "kin", "shop"):
        params["sort"] = sort if (kind == "shop" or sort in ("sim", "date")) else "sim"
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(url, params=params, headers=headers)
        r.raise_for_status()
        return [_normalize(kind, it) for it in r.json().get("items", [])]


# ---- 브라우저 폴백 ----------------------------------------------------------

_BLOG_POST = re.compile(r"^https?://(m\.)?blog\.naver\.com/([A-Za-z0-9_\-]+)/(\d{6,})")
_SEARCH_URL = {
    "blog": "https://search.naver.com/search.naver?ssc=tab.blog.all&query={q}",
    "web": "https://search.naver.com/search.naver?ssc=tab.web.all&query={q}",
    "news": "https://search.naver.com/search.naver?ssc=tab.news.all&query={q}",
    "cafe": "https://search.naver.com/search.naver?ssc=tab.cafe.all&query={q}",
}


def parse_search_html(kind: str, html: str, base: str, limit: int) -> list[dict]:
    """검색 결과 HTML에서 링크를 뽑는다. 클래스명이 자주 바뀌므로 URL 모양으로 판별."""
    soup = BeautifulSoup(html, "lxml")
    seen: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        text = a.get_text(" ", strip=True)
        if kind == "blog":
            m = _BLOG_POST.match(href)
            if not m:
                continue
            key = f"https://blog.naver.com/{m.group(2)}/{m.group(3)}"
        else:
            if "naver.com" in href and kind != "cafe" and "news.naver.com" not in href:
                continue
            if kind == "cafe" and "cafe.naver.com" not in href:
                continue
            if not href.startswith("http"):
                continue
            key = href.split("#")[0]
        cur = seen.setdefault(key, {"title": "", "url": key, "snippet": "", "source": f"naver_{kind}"})
        if not cur["title"] and 4 <= len(text) <= 120:
            cur["title"] = text
        elif len(text) > 40 and len(text) > len(cur["snippet"]):
            cur["snippet"] = text[:300]
        if len(seen) >= limit * 3:
            break
    items = [v for v in seen.values() if v["title"] or v["snippet"]]
    for v in items:
        if not v["title"]:
            v["title"] = v["snippet"][:60]
    return items[:limit]


SHOP_URL = "https://search.shopping.naver.com/ns/search?query={q}"
_TITLE_KEYS = ("productTitle", "productName", "title", "name")
_PRICE_KEYS = ("lowPrice", "lprice", "discountedSalePrice", "salePrice", "price", "mobileLowPrice")
_URL_KEYS = ("crUrl", "mallProductUrl", "productUrl", "adcrUrl", "link", "url", "mobileProductUrl")


def _as_price(v) -> int | None:
    if isinstance(v, (int, float)) and v > 0:
        return int(v)
    if isinstance(v, str):
        d = re.sub(r"[^0-9]", "", v)
        return int(d) if d and len(d) < 11 else None
    return None


def _walk_products(node, out: list, depth: int = 0) -> None:
    if depth > 40 or len(out) > 300:
        return
    if isinstance(node, dict):
        title = next((node[k] for k in _TITLE_KEYS if isinstance(node.get(k), str) and len(node[k]) >= 4), None)
        price = next((p for k in _PRICE_KEYS if (p := _as_price(node.get(k)))), None)
        if title and price:
            url = next((node[k] for k in _URL_KEYS if isinstance(node.get(k), str) and node[k].startswith("http")), "")
            pid = str(node.get("nvMid") or node.get("productId") or node.get("id") or "")
            mall = node.get("mallName") or node.get("mallNm") or ""
            out.append({"title": strip_tags(title), "url": url or (f"https://search.shopping.naver.com/catalog/{pid}" if pid else ""),
                        "snippet": "", "source": "naver_shop", "price": price, "max_price": None,
                        "mall": mall if isinstance(mall, str) else "", "brand": node.get("brand") or "",
                        "maker": node.get("maker") or "", "category": "", "product_id": pid})
        for v in node.values():
            _walk_products(v, out, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _walk_products(v, out, depth + 1)


def parse_shop_html(html: str, limit: int) -> list[dict]:
    """네이버 쇼핑 검색 화면 속 JSON(상품 목록)을 읽는다. 화면 구조가 바뀌어도 '제목+가격' 묶음을 찾아냄."""
    import json

    soup = BeautifulSoup(html, "lxml")
    found: list[dict] = []
    for sc in soup.find_all("script"):
        txt = sc.string or sc.get_text() or ""
        if "rice" not in txt:
            continue
        txt = txt.strip()
        cand = [txt]
        m = re.search(r"=\s*(\{.*\})\s*;?\s*$", txt, re.S)
        if m:
            cand.append(m.group(1))
        for c in cand:
            try:
                _walk_products(json.loads(c), found)
                break
            except ValueError:
                continue
    seen, items = set(), []
    for it in found:
        key = (it["title"], it["price"])
        if key in seen:
            continue
        seen.add(key)
        items.append(it)
    return items[:limit]


async def search_browser(kind: Kind, query: str, display: int = 10) -> list[dict]:
    if kind == "shop":
        final, html = await pool.get_html(SHOP_URL.format(q=quote_plus(query)), settle_ms=1500)
        items = parse_shop_html(html, display)
        if not items:
            raise RuntimeError("네이버 쇼핑 화면에서 상품을 읽지 못했어요 (네이버가 자동 접속을 막았을 수 있어요).")
        return items
    if kind not in _SEARCH_URL:
        raise RuntimeError("네이버 지식iN 검색은 네이버 검색 API 키가 필요해요 (API HUB 키 추천).")
    url = _SEARCH_URL[kind].format(q=quote_plus(query))
    final, html = await pool.get_html(url)
    return parse_search_html(kind, html, final, display)


class NaverSearchOff(RuntimeError):
    """NAVER_SEARCH 가 꺼져 있어서 네이버 검색을 하지 않는다."""


async def search(kind: Kind, query: str, display: int = 10, sort: str = "sim") -> list[dict]:
    if not settings.naver_search_enabled:
        raise NaverSearchOff("네이버 검색은 꺼 두었어요 (NAVER_SEARCH). web_search 를 쓰세요.")
    if settings.has_naver_api:
        try:
            return await search_api(kind, query, display, sort)
        except Exception as e:  # noqa: BLE001
            why = explain_api_error(e)
            log.warning("네이버 API 실패(%s), 브라우저로 재시도: %s", kind, why)
            if kind not in _SEARCH_URL and kind != "shop":
                raise RuntimeError(f"네이버 검색 API 오류: {why}") from e
    try:
        items = await search_browser(kind, query, display)
        if items or kind not in _TAVILY_DOMAINS:
            return items
        err: Exception | None = None
    except Exception as e:  # noqa: BLE001
        if kind not in _TAVILY_DOMAINS:
            raise
        err = e
    # 네이버 화면도 막히면 → 다음(카카오) 검색 → Tavily(네이버 블로그/카페/뉴스만)
    from . import daum, tavily

    if daum.configured() and kind in ("blog", "cafe", "web"):
        try:
            items = await daum.search(kind, query, display, sort)
            if items:
                log.warning("네이버 %s 화면 검색 실패, 다음 검색으로 대신: %s", kind, err)
                return items
        except Exception as e:  # noqa: BLE001
            log.warning("다음 검색 실패: %s", e)
    if not tavily.configured():
        if err:
            raise err
        return []
    log.warning("네이버 %s 화면 검색 실패, Tavily로: %s", kind, err)
    return await tavily.search(query, display, domains=_TAVILY_DOMAINS[kind],
                               topic="news" if kind == "news" else "general", source=f"naver_{kind}")


_TAVILY_DOMAINS = {
    "web": [],
    "blog": ["blog.naver.com", "m.blog.naver.com"],
    "cafe": ["cafe.naver.com"],
    "news": ["n.news.naver.com", "news.naver.com"],
}
