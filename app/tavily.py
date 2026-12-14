"""Tavily 검색 API (무료 키: 월 1,000 크레딧 정도, 기본 검색 1회 = 1 크레딧)."""

from __future__ import annotations

import logging

import httpx

from .config import settings

log = logging.getLogger(__name__)
API = "https://api.tavily.com/search"


class TavilyError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.tavily_api_key)


def _check(r: httpx.Response) -> None:
    if r.status_code in (401, 403):
        raise TavilyError("Tavily 키가 잘못됐어요.")
    if r.status_code in (429, 432, 433):
        raise TavilyError("Tavily 무료 사용량을 다 썼어요 (다음 달에 다시 채워져요).")
    if r.status_code >= 400:
        raise TavilyError(f"Tavily 오류 {r.status_code}: {r.text[:200]}")


async def extract(url: str) -> str:
    """Tavily가 대신 페이지를 열어 본문(마크다운)을 돌려줌. 5페이지에 1 크레딧."""
    if not configured():
        raise TavilyError("TAVILY_API_KEY가 없어요.")
    async with httpx.AsyncClient(timeout=40) as c:
        r = await c.post(API.replace("/search", "/extract"), json={"urls": url, "format": "markdown"},
                         headers={"Authorization": f"Bearer {settings.tavily_api_key}"})
    _check(r)
    res = r.json().get("results") or []
    if not res:
        fail = (r.json().get("failed_results") or [{}])[0].get("error", "")
        raise TavilyError(f"Tavily도 이 페이지를 못 열었어요. {fail}".strip())
    return res[0].get("raw_content") or ""


async def search(query: str, limit: int = 10, domains: list[str] | None = None,
                 topic: str = "general", source: str = "web") -> list[dict]:
    if not configured():
        raise TavilyError("TAVILY_API_KEY가 없어요.")
    body: dict = {"query": query, "max_results": max(1, min(limit, 20)), "search_depth": "basic", "topic": topic}
    if topic == "general" and not domains:
        body["country"] = "south korea"
    if domains:
        body["include_domains"] = domains
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(API, json=body, headers={"Authorization": f"Bearer {settings.tavily_api_key}"})
    _check(r)
    return [
        {"title": it.get("title") or it.get("url", ""), "url": it.get("url", ""),
         "snippet": (it.get("content") or "")[:400], "source": source, "date": it.get("published_date") or ""}
        for it in r.json().get("results", []) if it.get("url")
    ]
