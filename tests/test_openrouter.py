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
