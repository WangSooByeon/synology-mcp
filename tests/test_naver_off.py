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
        return [{"title": f"기사 {i}", "url": f"https://n/{i}", "snippet": ""} for i in range(4)]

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


def test_tidy_news_filters_and_dedupes():
    from app import agent

    items = [
        {"title": "# 오늘의 주요뉴스", "url": "https://imnews.imbc.com/a"},
        {"title": "Hundreds Mourn at Funeral", "url": "https://www.youtube.com/watch?v=1"},
        {"title": "영상 뉴스", "url": "https://youtu.be/x"},
        {"title": "오늘의 주요뉴스", "url": "https://imnews.imbc.com/b"},
        {"title": "트럼프, 거래주의로 회귀", "url": "https://www.hani.co.kr/arti/1"},
    ]
    out = agent._tidy_news(items)
    assert [o["title"] for o in out] == ["오늘의 주요뉴스", "트럼프, 거래주의로 회귀"]
    assert out[1]["site"] == "hani.co.kr"


def test_news_drops_english_tavily_results(setting, monkeypatch):
    from app import tavily, websearch

    setting(tavily_api_key="k")

    async def fake_tavily(query, limit=10, domains=None, topic="general", source="web"):
        return [{"title": "English only", "url": "https://e/1", "snippet": ""}] * 3 + [
            {"title": f"한국 기사 {i}", "url": f"https://k/{i}", "snippet": ""} for i in range(3)]

    monkeypatch.setattr(tavily, "search", fake_tavily)
    items = asyncio.run(websearch.news("뉴스", 5))
    assert all("한국" in i["title"] for i in items) and len(items) == 3


def test_free_budget_covers_model_list_and_uses_prefetched_news(setting, monkeypatch):
    import time

    from app import agent, gemini, users

    setting(groq_api_key="", openrouter_api_key="", gemini_api_key="k")
    agent._last_win.clear()

    async def slow_pick(*a, **k):
        await asyncio.sleep(30)

    async def fake_news(user, text):
        return "뉴스 목록"

    monkeypatch.setattr(gemini, "pick_models", slow_pick)
    monkeypatch.setattr(agent, "_news_fallback", fake_news)

    async def boom(*a, **k):
        raise agent.AgentError("x: 503 busy")

    monkeypatch.setattr(agent, "_oai_loop", boom)
    t0 = time.time()
    out, engine = asyncio.run(agent._free(users.owner(), [], "최신 뉴스 찾아줘", [], budget=4))
    assert engine == "search-only" and out.startswith("뉴스 목록") and "AI 상태" in out
    assert time.time() - t0 < 12
