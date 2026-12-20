"""일반 웹 검색 (DuckDuckGo HTML 버전, 키 불필요)."""

from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup

from .browser import pool
from .config import settings

DDG = "https://html.duckduckgo.com/html/"


def _unwrap(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    p = urlparse(href)
    if "duckduckgo.com" in p.netloc and p.path.startswith("/l/"):
        q = parse_qs(p.query).get("uddg")
        if q:
            return unquote(q[0])
    return href


def parse_ddg(html: str, limit: int) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    out = []
    for res in soup.select("div.result"):
        if "result--ad" in (res.get("class") or []):
            continue
        a = res.select_one("a.result__a")
        if not a or not a.get("href"):
            continue
        sn = res.select_one(".result__snippet")
        out.append(
            {
                "title": a.get_text(" ", strip=True),
                "url": _unwrap(a["href"]),
                "snippet": sn.get_text(" ", strip=True) if sn else "",
                "source": "web",
            }
        )
        if len(out) >= limit:
            break
    return out


async def search(query: str, limit: int = 10, region: str = "kr-kr") -> list[dict]:
    """Tavily → 다음(카카오) → DuckDuckGo 순서."""
    from . import tavily

    if tavily.configured():
        try:
            res = await tavily.search(query, limit)
            if res:
                return res
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).warning("Tavily 실패: %s", e)
    from . import daum

    if daum.configured():
        try:
            res = await daum.search("web", query, limit)
            if res:
                return res
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).warning("다음 웹 검색 실패, DuckDuckGo로: %s", e)
    data = {"q": query, "kl": region}
    try:
        async with httpx.AsyncClient(
            timeout=10, headers={"User-Agent": settings.user_agent}, follow_redirects=True
        ) as c:
            r = await c.post(DDG, data=data)
            r.raise_for_status()
            res = parse_ddg(r.text, limit)
            if res:
                return res
    except Exception:  # noqa: BLE001
        pass
    # 차단되면 브라우저로 재시도
    from urllib.parse import quote_plus

    _, html = await pool.get_html(f"{DDG}?q={quote_plus(query)}&kl={region}")
    return parse_ddg(html, limit)


async def news(query: str, limit: int = 7) -> list[dict]:
    """최신 뉴스: Tavily 뉴스 검색(키가 있으면) → 없거나 결과가 적으면 '검색어 + 뉴스' 웹 검색."""
    import logging

    from . import tavily

    if tavily.configured():
        try:
            res = await tavily.search(query, limit + 5, topic="news", source="news")
            # Tavily 뉴스는 나라를 고를 수 없어 영어 기사가 섞인다. 한국어 제목만 쓴다.
            res = [r for r in res if any("가" <= ch <= "힣" for ch in str(r.get("title") or ""))][:limit]
            if len(res) >= 3:
                return res
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("Tavily 뉴스 검색 실패, 웹 검색으로: %s", e)
    q = query if "뉴스" in query else f"{query} 뉴스"
    return await search(q, limit)
