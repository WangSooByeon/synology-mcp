import asyncio
import json
import time

import httpx
import pytest

from app import gemini, openrouter, server


_REAL_CLIENT = httpx.AsyncClient


def _mock(handler):
    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return _REAL_CLIENT(*a, **kw)

    return factory


FREE_MODELS_PAYLOAD = {"data": [
    {"id": "deepseek/deepseek-v4:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 64000},
    {"id": "qwen/qwen3:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 32000},
    {"id": "paid/model", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
    {"id": "x/image-gen:free", "pricing": {"prompt": "0", "completion": "0"},
     "architecture": {"output_modalities": ["image"]}},
    {"id": "openrouter/free", "pricing": {"prompt": "0", "completion": "0"}},
]}


def test_free_catalog_router_and_cache(monkeypatch, setting):
    setting(openrouter_api_key="sk-or-x")
    openrouter._cache.update(t=0.0, free=[])
    hits = []

    def handler(req: httpx.Request):
        hits.append(req.url.path)
        return httpx.Response(200, json=FREE_MODELS_PAYLOAD)

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))

    async def run():
        async with httpx.AsyncClient() as c:
            a = await openrouter.free_catalog(c)
            b = await openrouter.free_catalog(c)
            return a, b

    a, b = asyncio.run(run())
    assert a == b == {"router": "openrouter/free", "models": ["deepseek/deepseek-v4:free", "qwen/qwen3:free"],
                      "ttl_seconds": 6 * 3600}
    assert openrouter.FREE_TTL_S == 6 * 3600
    assert hits == ["/api/v1/models"]  # 두 번째는 6시간 캐시에서
    # 무료 조건: :free + pricing.prompt == "0" (+completion 0), 텍스트 모델만, 라우터 자체는 목록에서 제외
    assert openrouter.is_free_model(FREE_MODELS_PAYLOAD["data"][0]) is True
    assert openrouter.is_free_model({"id": "foo/bar:free", "pricing": {"prompt": "0.001"}}) is False
    assert openrouter.is_free_model({"id": "foo/bar", "pricing": {"prompt": "0"}}) is False
    assert openrouter.is_free_model(FREE_MODELS_PAYLOAD["data"][4]) is False  # openrouter/free


def test_free_models_cache_expires(monkeypatch, setting):
    setting(openrouter_api_key="sk-or-x")
    openrouter._cache.update(t=time.time() - 7 * 3600, free=["old/model:free"])
    hits = []

    def handler(req: httpx.Request):
        hits.append(req.url.path)
        return httpx.Response(200, json=FREE_MODELS_PAYLOAD)

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))

    async def run():
        async with httpx.AsyncClient() as c:
            return await openrouter.free_models(c)

    ids = asyncio.run(run())
    assert ids == ["deepseek/deepseek-v4:free", "qwen/qwen3:free"] and hits == ["/api/v1/models"]


def test_ask_uses_free_router_as_last_resort(monkeypatch, setting):
    setting(openrouter_api_key="sk-or-x", openrouter_model="free")
    openrouter._cache.update(t=0.0, free=[])
    tried = []

    def handler(req: httpx.Request):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json=FREE_MODELS_PAYLOAD)
        body = json.loads(req.read())
        tried.append(body["model"])
        if body["model"] == "openrouter/free":
            return httpx.Response(200, json={"model": "openrouter/free",
                                             "choices": [{"message": {"content": "라우터 답"}}]})
        return httpx.Response(429, json={"error": {"message": "busy"}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_openrouter("안녕?"))
    assert "라우터 답" in out and tried == ["deepseek/deepseek-v4:free", "qwen/qwen3:free", "openrouter/free"]


def test_ask_free_router_when_models_list_fails(monkeypatch, setting):
    setting(openrouter_api_key="sk-or-x", openrouter_model="free")
    openrouter._cache.update(t=0.0, free=[])
    tried = []

    def handler(req: httpx.Request):
        if req.url.path.endswith("/models"):
            return httpx.Response(503, text="down")
        body = json.loads(req.read())
        tried.append(body["model"])
        return httpx.Response(200, json={"model": "openrouter/free",
                                         "choices": [{"message": {"content": "라우터 단독 답"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_openrouter("질문"))
    assert "라우터 단독 답" in out and tried == ["openrouter/free"]


def test_openrouter_ping(monkeypatch, setting):
    setting(openrouter_api_key="sk-or-x")

    def ok(req):
        assert req.url.path.endswith("/key") and req.headers["authorization"] == "Bearer sk-or-x"
        return httpx.Response(200, json={"data": {"label": "my-key"}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(ok))
    assert "my-key" in asyncio.run(openrouter.ping())

    monkeypatch.setattr(httpx, "AsyncClient", _mock(lambda req: httpx.Response(401, json={})))
    with pytest.raises(openrouter.OpenRouterError, match="키가 잘못"):
        asyncio.run(openrouter.ping())


def test_gemini_ping(monkeypatch, setting):
    setting(gemini_api_key="gk")
    monkeypatch.setattr(httpx, "AsyncClient",
                        _mock(lambda req: httpx.Response(200, json={"models": [{"name": "models/gemini-helium"}]})))
    assert "1건" in asyncio.run(gemini.ping())
    monkeypatch.setattr(httpx, "AsyncClient",
                        _mock(lambda req: httpx.Response(400, json={"error": {"message": "API key not valid"}})))
    with pytest.raises(gemini.GeminiError, match="API 키"):
        asyncio.run(gemini.ping())


# ---- Gemini → OpenRouter 자동 폴백 --------------------------------------------


def test_should_fallback():
    assert gemini.should_fallback(gemini.GeminiError("x", status=429))
    assert gemini.should_fallback(gemini.GeminiError("x", status=403))
    assert gemini.should_fallback(gemini.GeminiError("x", status=503))
    assert gemini.should_fallback(gemini.GeminiError("Gemini 사용 한도를 넘었어요 (무료 한도)."))
    assert not gemini.should_fallback(gemini.GeminiError("Gemini API 키가 잘못됐어요.", status=400))
    assert not gemini.should_fallback(gemini.GeminiError("GEMINI_API_KEY가 설정되지 않았어요."))
    assert gemini.should_fallback(httpx.ReadTimeout("timeout"))
    req = httpx.Request("GET", "https://x")
    assert gemini.should_fallback(httpx.HTTPStatusError("x", request=req, response=httpx.Response(503)))
    assert not gemini.should_fallback(httpx.HTTPStatusError("x", request=req, response=httpx.Response(400)))


def test_gemini_429_falls_back_to_openrouter(monkeypatch, setting, data_dir):
    setting(gemini_api_key="gk-1234", gemini_model="gemini-helium", openrouter_api_key="or-key-1234",
            openrouter_model="free")
    gemini._resolved.clear()
    openrouter._cache.update(t=0.0, free=[])
    hosts = []

    def handler(req: httpx.Request):
        hosts.append(req.url.host)
        if "generativelanguage" in req.url.host:
            return httpx.Response(429, json={"error": {"message": "Resource exhausted"}})
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json=FREE_MODELS_PAYLOAD)
        body = json.loads(req.read())
        return httpx.Response(200, json={"model": body["model"],
                                         "choices": [{"message": {"content": "오픈라우터 대체 답"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_gemini("오늘 날씨?"))
    assert "오픈라우터 대체 답" in out and "Gemini 대신" in out and "OpenRouter" in out
    assert "한도" in out
    assert "generativelanguage.googleapis.com" in hosts and "openrouter.ai" in hosts


def test_gemini_fallback_disabled(monkeypatch, setting, data_dir):
    setting(gemini_api_key="gk-1234", gemini_model="gemini-helium", openrouter_api_key="or-key-1234",
            openrouter_model="free")
    openrouter._cache.update(t=0.0, free=[])
    hosts = []

    def handler(req: httpx.Request):
        hosts.append(req.url.host)
        return httpx.Response(429, json={"error": {"message": "quota"}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_gemini("질문", fallback=False))
    assert out.startswith("❌") and "openrouter.ai" not in hosts


def test_gemini_fallback_without_openrouter_key(monkeypatch, setting, data_dir):
    setting(gemini_api_key="gk-1234", gemini_model="gemini-helium", openrouter_api_key="", openrouter_model="free")
    monkeypatch.setattr(httpx, "AsyncClient",
                        _mock(lambda req: httpx.Response(429, json={"error": {"message": "quota"}})))
    out = asyncio.run(server.ask_gemini("질문"))
    assert out.startswith("❌") and "한도" in out


def test_gemini_bad_key_does_not_fall_back(monkeypatch, setting, data_dir):
    setting(gemini_api_key="bad-key", gemini_model="gemini-helium", openrouter_api_key="or-key-1234",
            openrouter_model="free")
    openrouter._cache.update(t=0.0, free=[])
    hosts = []

    def handler(req: httpx.Request):
        hosts.append(req.url.host)
        return httpx.Response(400, json={"error": {"message": "API key not valid. Please pass a valid API key."}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_gemini("질문"))
    assert out.startswith("❌") and "API 키" in out and "openrouter.ai" not in hosts


def test_gemini_fallback_can_pick_openrouter_model(monkeypatch, setting, data_dir):
    setting(gemini_api_key="gk-1234", gemini_model="gemini-helium", openrouter_api_key="or-key-1234",
            openrouter_model="free")
    tried = []

    def handler(req: httpx.Request):
        if "generativelanguage" in req.url.host:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        body = json.loads(req.read())
        tried.append(body["model"])
        return httpx.Response(200, json={"model": body["model"],
                                         "choices": [{"message": {"content": "직접 고른 모델 답"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_gemini("질문", fallback_model="deepseek/deepseek-chat-v3.1:free"))
    assert "직접 고른 모델 답" in out and tried == ["deepseek/deepseek-chat-v3.1:free"]
