import asyncio
import json

import httpx

from app import openrouter, server, users


def test_rank_free():
    models = [
        {"id": "openai/gpt-5", "pricing": {"prompt": "0.00001", "completion": "0.00003"}},
        {"id": "meta-llama/llama-4:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 100000},
        {"id": "deepseek/deepseek-v4:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 64000},
        {"id": "x/image-gen:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"output_modalities": ["image"]}},
    ]
    assert openrouter.rank_free(models) == ["deepseek/deepseek-v4:free", "meta-llama/llama-4:free"]


def test_ask_falls_through_busy_model(monkeypatch, setting, data_dir):
    setting(openrouter_api_key="sk-or-x", openrouter_model="free")
    openrouter._cache.update(t=0, free=[])
    tried = []

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [
                {"id": "deepseek/a:free", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "qwen/b:free", "pricing": {"prompt": "0", "completion": "0"}}]})
        body = json.loads(req.read())
        tried.append(body["model"])
        if body["model"] == "deepseek/a:free":
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        return httpx.Response(200, json={"model": "qwen/b:free", "choices": [{"message": {"content": "큐웬 답"}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(openrouter.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler), **k))
    out = asyncio.run(server.ask_openrouter("안녕?"))
    assert "큐웬 답" in out and tried == ["deepseek/a:free", "qwen/b:free"]
    tok = users.current.set(users.User(name="엄마", token="t", perms=["research"]))
    try:
        assert asyncio.run(server.ask_openrouter("hi")).startswith("🔒")
    finally:
        users.current.reset(tok)


def test_pick_diverse_one_per_vendor():
    ids = ["deepseek/a:free", "deepseek/b:free", "deepseek/c:free", "qwen/q:free", "meta-llama/l:free", "google/g:free"]
    assert openrouter.pick_diverse(ids, 3) == [["deepseek/a:free", "deepseek/b:free"], ["qwen/q:free"], ["meta-llama/l:free"]]


def test_compare_ai_asks_separately(monkeypatch, setting, data_dir):
    setting(openrouter_api_key="sk-or-x")
    openrouter._cache.update(t=0, free=[])
    seen = []

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [
                {"id": f"{v}/m:free", "pricing": {"prompt": "0", "completion": "0"}}
                for v in ("deepseek", "qwen", "meta-llama", "mistralai")]})
        body = json.loads(req.read())
        seen.append(body)
        if body["model"] == "qwen/m:free":
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        return httpx.Response(200, json={"model": body["model"], "choices": [{"message": {"content": f"{body['model']} 답"}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(openrouter.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler), **k))
    out = asyncio.run(server.compare_ai("서울 맛집?"))
    assert "deepseek/m:free 답" in out and "meta-llama/m:free 답" in out and "❌" in out  # qwen 실패도 표시
    assert "mistralai" not in out  # 기본 3곳
    assert all(len(b["messages"]) == 2 for b in seen)  # 각자 따로 (다른 AI 답이 섞이지 않음)

    seen.clear()
    out = asyncio.run(server.compare_ai("hi", models="mistral, openai/gpt-5-mini, nope"))
    assert [b["model"] for b in seen] and "mistralai/m:free" in [b["model"] for b in seen]
    assert "openai/gpt-5-mini 답" in out and "무료 모델을 못 찾았어요" in out

    tok = users.current.set(users.User(name="엄마", token="t", perms=["research"]))
    try:
        assert asyncio.run(server.compare_ai("hi")).startswith("🔒")
    finally:
        users.current.reset(tok)
