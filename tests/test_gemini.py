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


# ---- 최신 Gemini 4 세대 모델 인식 -------------------------------------------------
GEN4 = [
    "gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash",
    "gemini-3.9-flash-preview", "gemini-3.1-pro-preview", "gemini-4-pro",
    "gemini-helium", "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-4-argon",
    # 대화용이 아닌 모델은 골라서는 안 된다
    "gemini-4-live", "gemini-4-live-translate", "gemini-3.8-flash-tts", "gemini-3.1-flash-image",
    "gemini-omni-1.2-flash", "gemini-3.8-live-extended-thinking", "gemini-3.5-transcribe",
]


def _pick(names, want="flash", limit=5):
    def handler(req: httpx.Request):
        return httpx.Response(200, json={"models": [
            {"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]} for n in names
        ]})

    real = httpx.AsyncClient

    async def run():
        async with real(transport=httpx.MockTransport(handler)) as c:
            return await gemini.pick_models(c, want, limit)

    gemini._resolved.clear()
    gemini._resolved_at.clear()
    return asyncio.run(run())


def test_gemini_picks_gemini4_names_for_auto_and_pro():
    auto = _pick(GEN4, "flash")
    assert auto[0] == "gemini-helium"
    assert auto[1] == "gemini-4-hydrogen"
    assert "gemini-3.8-flash" in auto
    assert not any(x in auto for x in ("gemini-4-live", "gemini-3.8-flash-tts", "gemini-3.1-flash-image",
                                        "gemini-omni-1.2-flash", "gemini-3.5-transcribe"))
    pro = _pick(GEN4, "pro")
    assert pro[0] == "gemini-4-carbon"
    assert pro[1] == "gemini-4-neon"


def test_gemini_model_fallbacks():
    # Helium·Hydrogen 이 없으면 최신 안정판 Flash 를 고른다 (미리보기보다 안정판 우선)
    assert _pick([n for n in GEN4 if n not in ("gemini-helium",)], "flash")[0] == "gemini-4-hydrogen"
    flash = _pick(["gemini-3.9-flash-preview", "gemini-3.8-flash", "gemini-3.8-flash-lite"], "flash")
    assert flash[0] == "gemini-3.8-flash"
    # 유료 고성능 모델이 없으면 옛 Pro를 고른다
    pro = _pick(["gemini-3.9-flash-preview", "gemini-3.1-pro-preview", "gemini-3.5-flash-lite"], "pro")
    assert pro[0] == "gemini-3.1-pro-preview"


def test_gemini_auto_retries_next_candidate_on_404(monkeypatch, setting, data_dir):
    setting(gemini_api_key="k123", gemini_model="auto")
    gemini._resolved.clear()
    gemini._resolved_at.clear()
    tried = []

    def handler(req: httpx.Request):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-helium", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
            ]})
        tried.append(req.url.path)
        if "gemini-helium" in req.url.path:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "차선 답"}]}}]})

    monkeypatch.setattr(gemini.httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(gemini.ask("안녕"))
    assert out["model"] == "gemini-3.8-flash" and out["text"] == "차선 답"
    assert len(tried) == 2 and "gemini-helium" in tried[0]


def test_gemini_retries_without_google_search_when_unsupported(monkeypatch, setting):
    setting(gemini_api_key="k123", gemini_model="gemini-helium")
    gemini._resolved.clear()
    bodies = []

    def handler(req: httpx.Request):
        body = req.read().decode()
        bodies.append(body)
        if "google_search" in body:
            return httpx.Response(400, json={"error": {"message": "google_search is not supported for this model"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "검색 없이 답"}]}}]})

    monkeypatch.setattr(gemini.httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(gemini.ask("날씨", google_search=True))
    assert out["text"] == "검색 없이 답" and len(bodies) == 2 and "google_search" not in bodies[1]
