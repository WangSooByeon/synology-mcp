import asyncio

import pytest

from app import naver, research, server, shopping


def test_naver_search_off_raises(setting):
    setting(naver_search_enabled=False)
    with pytest.raises(naver.NaverSearchOff):
        asyncio.run(naver.search("news", "날씨"))


def test_naver_tool_off_message(setting, data_dir):
    setting(naver_search_enabled=False)
    out = asyncio.run(server.naver_search("날씨"))
    assert "꺼 두었어요" in out


def test_has_naver_api_follows_switch(setting):
    setting(naver_search_enabled=False, naver_hub_id="a", naver_hub_secret="b")
    assert not naver.settings.has_naver_api
    setting(naver_search_enabled=True)
    assert naver.settings.has_naver_api


def test_research_skips_naver_when_off(setting, monkeypatch):
    setting(naver_search_enabled=False)
    called = []

    async def fake_naver(*a, **k):
        called.append(a)
        return []

    async def fake_web(query, n=10):
        return []

    monkeypatch.setattr(naver, "search", fake_naver)
    monkeypatch.setattr(research.websearch, "search", fake_web)
    from app import quota

    monkeypatch.setattr(quota, "check_and_count", lambda *a, **k: None)
    asyncio.run(research.gather("오늘 뉴스"))
    assert called == []


def test_shopping_skips_naver_when_off(setting, monkeypatch):
    setting(naver_search_enabled=False)
    called = []

    async def fake_naver(*a, **k):
        called.append(a)
        return [{"title": "x"}]

    async def fake_danawa(query, limit):
        return [{"title": "다나와 결과"}]

    monkeypatch.setattr(naver, "search", fake_naver)
    monkeypatch.setattr(shopping, "danawa_search", fake_danawa)
    monkeypatch.setattr(shopping, "_skip", lambda name: False)
    items = asyncio.run(shopping.search("마우스"))
    assert called == [] and items[0]["title"] == "다나와 결과"


def test_news_uses_tavily_news_first(setting, monkeypatch):
    from app import tavily, websearch

    setting(tavily_api_key="k")
    seen = {}

    async def fake_tavily(query, limit=10, domains=None, topic="general", source="web"):
        seen["topic"] = topic
        return [{"title": f"t{i}", "url": f"https://n/{i}", "snippet": ""} for i in range(4)]

    monkeypatch.setattr(tavily, "search", fake_tavily)
    items = asyncio.run(websearch.news("오늘 주요 뉴스", 5))
    assert seen["topic"] == "news" and len(items) == 4


def test_news_falls_back_without_tavily(setting, monkeypatch):
    from app import websearch

    setting(tavily_api_key="")
    seen = {}

    async def fake_search(query, limit=10, region="kr-kr"):
        seen["q"] = query
        return [{"title": "x", "url": "https://x", "snippet": ""}]

    monkeypatch.setattr(websearch, "search", fake_search)
    asyncio.run(websearch.news("경제", 5))
    assert seen["q"] == "경제 뉴스"
