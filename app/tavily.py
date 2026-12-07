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


async def search(query: str, limit: int = 10, domains: list[str] | None = None,
                 topic: str = "general", source: str = "web") -> list[dict]:
    if not configured():
        raise TavilyError("TAVILY_API_KEY가 없어요.")
    body: dict = {"query": query, "max_results": max(1, min(limit, 20)), "search_depth": "basic", "topic": topic}
    if topic == "general":
        body["country"] = "south korea"
    if domains:
        body["include_domains"] = domains
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(API, json=body, headers={"Authorization": f"Bearer {settings.tavily_api_key}"})
    if r.status_code in (401, 403):
        raise TavilyError("Tavily 키가 잘못됐어요.")
    if r.status_code in (429, 432, 433):
        raise TavilyError("Tavily 무료 사용량을 다 썼어요 (다음 달에 다시 채워져요).")
    if r.status_code >= 400:
        raise TavilyError(f"Tavily 오류 {r.status_code}: {r.text[:200]}")
    return [
        {"title": it.get("title") or it.get("url", ""), "url": it.get("url", ""),
         "snippet": (it.get("content") or "")[:400], "source": source, "date": it.get("published_date") or ""}
        for it in r.json().get("results", []) if it.get("url")
    ]
