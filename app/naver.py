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
            ec, msg = str(j.get("errorCode", "")), j.get("errorMessage", "")
        except ValueError:
            ec, msg = "", body
        if code == 401 or ec == "024":
            return f"키가 틀렸어요 (Client ID/Secret 확인, {ec} {msg})"
        if code == 403:
            return f"이 앱에 '검색' API 사용 권한이 없어요. 네이버 개발자센터 → 내 애플리케이션 → API 설정에서 '검색'을 추가하세요 ({ec} {msg})"
        if code == 429 or ec == "010":
            return f"하루 사용량(검색 25,000회)을 넘었어요. 자정(한국시간)에 풀려요 ({ec} {msg})"
        return f"HTTP {code}: {ec} {msg}"
    return f"{type(e).__name__}: {e}"


async def search_api(kind: Kind, query: str, display: int = 10, sort: str = "sim") -> list[dict]:
    params = {"query": query, "display": max(1, min(display, 100)), "start": 1}
    if kind in ("blog", "news", "cafe", "kin", "shop"):
        params["sort"] = sort
    headers = {
        "X-Naver-Client-Id": settings.naver_client_id,
        "X-Naver-Client-Secret": settings.naver_client_secret,
    }
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(API_BASE + _API_PATH[kind] + ".json", params=params, headers=headers)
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


async def search_browser(kind: Kind, query: str, display: int = 10) -> list[dict]:
    if kind not in _SEARCH_URL:
        raise RuntimeError(
            "네이버 쇼핑/지식iN 검색은 네이버 검색 API 키가 필요해요 (NAVER_CLIENT_ID / NAVER_CLIENT_SECRET)."
        )
    url = _SEARCH_URL[kind].format(q=quote_plus(query))
    final, html = await pool.get_html(url)
    return parse_search_html(kind, html, final, display)


async def search(kind: Kind, query: str, display: int = 10, sort: str = "sim") -> list[dict]:
    if settings.has_naver_api:
        try:
            return await search_api(kind, query, display, sort)
        except Exception as e:  # noqa: BLE001
            why = explain_api_error(e)
            log.warning("네이버 API 실패(%s), 브라우저로 재시도: %s", kind, why)
            if kind not in _SEARCH_URL:
                raise RuntimeError(f"네이버 검색 API 오류: {why}") from e
    return await search_browser(kind, query, display)
