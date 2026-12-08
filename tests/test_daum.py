import asyncio

import httpx

from app import daum, naver, websearch


def _patch(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(daum.httpx, "AsyncClient", factory)


def handler(req):
    assert req.headers["authorization"] == "KakaoAK kk"
    if "local" in req.url.path:
        return httpx.Response(200, json={"documents": [{"place_name": "카페A", "category_name": "음식점 > 카페",
                                                        "road_address_name": "제주 애월읍", "phone": "064", "place_url": "http://place.map.kakao.com/1",
                                                        "distance": "120"}]})
    return httpx.Response(200, json={"documents": [{"title": "<b>후기</b>", "contents": "내용", "url": "https://x.tistory.com/1",
                                                    "blogname": "블로그", "datetime": "2026-11-01T10:00:00.000+09:00"}]})


def test_naver_blocked_uses_daum(monkeypatch, setting):
    setting(kakao_rest_key="kk", tavily_api_key="", naver_client_id="", naver_client_secret="", naver_hub_id="", naver_hub_secret="")

    async def blocked(*a, **k):
        raise RuntimeError("막힘")

    monkeypatch.setattr(naver, "search_browser", blocked)
    _patch(monkeypatch, handler)
    items = asyncio.run(naver.search("blog", "후기", 5))
    assert items[0]["source"] == "daum_blog" and items[0]["title"] == "후기" and items[0]["date"] == "2026-11-01"


def test_web_search_daum_and_places(monkeypatch, setting):
    setting(kakao_rest_key="kk", tavily_api_key="")
    _patch(monkeypatch, handler)
    assert asyncio.run(websearch.search("q", 3))[0]["source"] == "daum_web"
    from app import server

    out = asyncio.run(server.place_search("애월 카페"))
    assert "카페A" in out and "120m" in out
