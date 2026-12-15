"""OpenRouter: 여러 회사 AI 모델(무료 모델 포함)에 물어보기. OPENROUTER_API_KEY 필요."""

from __future__ import annotations

import time

import httpx

from .config import settings

API = "https://openrouter.ai/api/v1"
# 무료 모델 중 이 이름이 들어간 것을 먼저 고름 (앞쪽이 우선)
_PREFER = ("deepseek", "qwen", "llama", "gemini", "gemma", "mistral", "glm", "kimi", "gpt-oss")
_cache: dict = {"t": 0.0, "free": []}


class OpenRouterError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.openrouter_api_key)


def _headers() -> dict:
    return {"Authorization": f"Bearer {settings.openrouter_api_key}", "Content-Type": "application/json",
            "HTTP-Referer": settings.public_url or "https://localhost", "X-Title": "synology-mcp"}


def rank_free(models: list[dict]) -> list[str]:
    free = []
    for m in models:
        mid = m.get("id", "")
        p = m.get("pricing") or {}
        if mid.endswith(":free") or (str(p.get("prompt")) in ("0", "0.0") and str(p.get("completion")) in ("0", "0.0")):
            if "text" in ((m.get("architecture") or {}).get("output_modalities") or ["text"]):
                free.append(m)

    def key(m):
        mid = m["id"].lower()
        pref = next((i for i, w in enumerate(_PREFER) if w in mid), len(_PREFER))
        return (pref, -(m.get("context_length") or 0), -(m.get("created") or 0))

    return [m["id"] for m in sorted(free, key=key)]


async def free_models(client: httpx.AsyncClient) -> list[str]:
    if _cache["free"] and time.time() - _cache["t"] < 6 * 3600:
        return _cache["free"]
    r = await client.get(f"{API}/models", headers=_headers())
    r.raise_for_status()
    _cache.update(t=time.time(), free=rank_free(r.json().get("data", [])))
    return _cache["free"]


async def ask(prompt: str, system: str = "", model: str = "", max_tokens: int = 4096) -> dict:
    if not configured():
        raise OpenRouterError("OPENROUTER_API_KEY가 설정되지 않았어요.")
    want = (model or settings.openrouter_model or "free").strip()
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    async with httpx.AsyncClient(timeout=180) as c:
        candidates = (await free_models(c))[:4] if want == "free" else [want]
        if not candidates:
            raise OpenRouterError("지금 쓸 수 있는 무료 모델을 못 찾았어요. OPENROUTER_MODEL 에 모델 이름을 넣어 주세요.")
        last = ""
        for mid in candidates:
            r = await c.post(f"{API}/chat/completions", headers=_headers(),
                             json={"model": mid, "messages": msgs, "max_tokens": max_tokens})
            if r.status_code == 401:
                raise OpenRouterError("OpenRouter 키가 잘못됐어요.")
            if r.status_code == 402:
                raise OpenRouterError("OpenRouter 크레딧이 부족해요 (유료 모델). 무료 모델은 model 을 비워 두세요.")
            try:
                data = r.json()
            except ValueError:
                data = {}
            if r.status_code >= 400 or data.get("error"):
                last = f"{mid}: {(data.get('error') or {}).get('message') or r.status_code}"
                continue  # 무료 모델은 붐비면 429 → 다음 모델로
            choice = (data.get("choices") or [{}])[0]
            text = ((choice.get("message") or {}).get("content") or "").strip()
            if text:
                return {"model": data.get("model") or mid, "text": text}
            last = f"{mid}: 빈 답변"
    raise OpenRouterError(f"OpenRouter 답을 못 받았어요 ({last}). 무료 모델이 붐빌 수 있어요, 잠시 후 다시 해 주세요.")
