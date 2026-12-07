import asyncio

import httpx

from app import gemini, server, users


def _mock(handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    return factory


def test_gemini_auto_model_and_answer(monkeypatch, setting, data_dir):
    setting(gemini_api_key="k123", gemini_model="auto")
    gemini._resolved.clear()
    seen = {}

    def handler(req: httpx.Request):
        assert req.headers["x-goog-api-key"] == "k123"
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.9-flash-preview", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-4-pro", "supportedGenerationMethods": ["generateContent"]},
            ]})
        seen["path"] = req.url.path
        seen["body"] = req.read().decode()
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "제미니 답"}]},
                                                         "groundingMetadata": {"groundingChunks": [
                                                             {"web": {"uri": "https://a.com", "title": "A"}}]}}]})

    monkeypatch.setattr(gemini.httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.ask_gemini("서울 날씨?"))
    assert "제미니 답" in out and "gemini-3.8-flash" in out and "https://a.com" in out
    assert seen["path"].endswith("gemini-3.8-flash:generateContent")
    assert "google_search" in seen["body"]


def test_gemini_not_configured_and_perm(setting, data_dir):
    setting(gemini_api_key="")
    assert asyncio.run(server.ask_gemini("hi")).startswith("❌")
    tok = users.current.set(users.User(name="엄마", token="t", perms=["research"]))
    try:
        assert asyncio.run(server.ask_gemini("hi")).startswith("🔒")
    finally:
        users.current.reset(tok)
