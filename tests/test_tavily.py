import asyncio

import httpx

from app import naver, tavily, websearch


def _patch(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(tavily.httpx, "AsyncClient", factory)


def test_web_search_prefers_tavily(monkeypatch, setting):
    setting(tavily_api_key="tvly-x")
    seen = {}

    def handler(req):
        import json

        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.read())
        return httpx.Response(200, json={"results": [{"title": "T", "url": "https://a.kr", "content": "내용"}]})

    _patch(monkeypatch, handler)
    items = asyncio.run(websearch.search("제주 맛집", 5))
    assert items[0]["url"] == "https://a.kr" and seen["auth"] == "Bearer tvly-x"
    assert seen["body"]["country"] == "south korea" and seen["body"]["max_results"] == 5


def test_naver_blog_falls_back_to_tavily(monkeypatch, setting):
    setting(tavily_api_key="tvly-x", naver_client_id="", naver_client_secret="", naver_hub_id="", naver_hub_secret="")

    async def blocked(*a, **k):
        return []

    monkeypatch.setattr(naver, "search_browser", blocked)
    bodies = []

    def handler(req):
        import json

        bodies.append(json.loads(req.read()))
        return httpx.Response(200, json={"results": [{"title": "후기", "url": "https://blog.naver.com/a/123", "content": "x"}]})

    _patch(monkeypatch, handler)
    items = asyncio.run(naver.search("blog", "로봇청소기 후기", 5))
    assert items[0]["source"] == "naver_blog" and "blog.naver.com" in bodies[0]["include_domains"]


def test_tavily_quota_error(monkeypatch, setting):
    setting(tavily_api_key="tvly-x")
    _patch(monkeypatch, lambda req: httpx.Response(432, json={"detail": "limit"}))
    try:
        asyncio.run(tavily.search("q"))
        raise AssertionError
    except tavily.TavilyError as e:
        assert "사용량" in str(e)
