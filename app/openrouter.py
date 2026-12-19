"""OpenRouter: 여러 회사 AI 모델(무료 모델 포함)에 물어보기. OPENROUTER_API_KEY 필요."""

from __future__ import annotations

import asyncio
import time

import httpx

from .config import settings

API = "https://openrouter.ai/api/v1"
# OpenRouter 무료 자동 라우터: 요청을 무료 모델 중 하나로 알아서 보내 준다.
AUTO_FREE_MODEL = "openrouter/free"
# 무료 모델 목록·라우터 정보 캐시 시간 (6시간)
FREE_TTL_S = 6 * 3600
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


def is_free_model(m: dict) -> bool:
    """pricing.prompt == "0" 인 :free 모델인지 (이미지 등 텍스트가 아닌 모델은 제외)."""
    mid = str(m.get("id") or "")
    if not mid or mid == AUTO_FREE_MODEL or not mid.endswith(":free"):
        return False
    p = m.get("pricing") or {}
    if str(p.get("prompt")) not in ("0", "0.0"):
        return False
    if str(p.get("completion")) not in ("0", "0.0"):
        return False
    return "text" in ((m.get("architecture") or {}).get("output_modalities") or ["text"])


def rank_free(models: list[dict]) -> list[str]:
    free = [m for m in models if is_free_model(m)]

    def key(m):
        mid = m["id"].lower()
        pref = next((i for i, w in enumerate(_PREFER) if w in mid), len(_PREFER))
        return (pref, -(m.get("context_length") or 0), -(m.get("created") or 0))

    return [m["id"] for m in sorted(free, key=key)]


async def free_models(client: httpx.AsyncClient) -> list[str]:
    if _cache["free"] and time.time() - _cache["t"] < FREE_TTL_S:
        return _cache["free"]
    r = await client.get(f"{API}/models", headers=_headers())
    r.raise_for_status()
    _cache.update(t=time.time(), free=rank_free(r.json().get("data", [])))
    return _cache["free"]


async def free_catalog(client: httpx.AsyncClient) -> dict:
    """무료 자동 라우터(openrouter/free)와 무료(:free) 모델 목록 — 6시간 캐시."""
    ids = await free_models(client)
    return {"router": AUTO_FREE_MODEL, "models": ids, "ttl_seconds": FREE_TTL_S}


async def ping() -> str:
    """관리 API 연결 테스트용: 키 확인 + 쓸 수 있는 무료 모델 수."""
    if not configured():
        raise OpenRouterError("OPENROUTER_API_KEY가 없어요.")
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(f"{API}/key", headers=_headers())
        if r.status_code == 401:
            raise OpenRouterError("OpenRouter 키가 잘못됐어요.")
        if r.status_code < 400:
            label = (r.json().get("data") or {}).get("label") or "확인됨"
            return f"키 확인됨 ({label})"
        r2 = await c.get(f"{API}/models", headers=_headers())
        if r2.status_code == 401:
            raise OpenRouterError("OpenRouter 키가 잘못됐어요.")
        r2.raise_for_status()
        return f"키 확인됨 (무료 모델 {len(rank_free(r2.json().get('data', [])))}개)"


def _vendor(mid: str) -> str:
    return mid.split("/", 1)[0].lower()


def pick_diverse(ids: list[str], n: int = 3, per_vendor: int = 2) -> list[list[str]]:
    """순위 순서대로 회사(벤더)가 서로 다른 모델 n개 고르기. 칸마다 같은 회사 예비 모델을 붙여 둠."""
    groups: dict[str, list[str]] = {}
    for mid in ids:
        g = groups.setdefault(_vendor(mid), [])
        if len(g) < per_vendor:
            g.append(mid)
    return list(groups.values())[:n]


def _msgs(prompt: str, system: str) -> list[dict]:
    return ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]


async def _try(c: httpx.AsyncClient, candidates: list[str], msgs: list[dict], max_tokens: int) -> dict:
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


async def ask(prompt: str, system: str = "", model: str = "", max_tokens: int = 4096) -> dict:
    if not configured():
        raise OpenRouterError("OPENROUTER_API_KEY가 설정되지 않았어요.")
    from . import quota

    try:
        quota.check_and_count("openrouter")
    except quota.QuotaError as e:
        raise OpenRouterError(str(e)) from e
    want = (model or settings.openrouter_model or "free").strip()
    async with httpx.AsyncClient(timeout=180) as c:
        if want == "free":
            try:
                candidates = (await free_models(c))[:4]
            except httpx.HTTPError:
                candidates = []
            # 무료 모델 목록을 못 받았거나 모두 바쁠 때 마지막으로 무료 자동 라우터
            if AUTO_FREE_MODEL not in candidates:
                candidates.append(AUTO_FREE_MODEL)
        else:
            candidates = [want]
        if not candidates:
            raise OpenRouterError("지금 쓸 수 있는 무료 모델을 못 찾았어요. OPENROUTER_MODEL 에 모델 이름을 넣어 주세요.")
        return await _try(c, candidates, _msgs(prompt, system), max_tokens)


def _resolve(words: list[str], free: list[str]) -> list[list[str]]:
    """'deepseek' 같은 짧은 이름은 그 이름이 들어간 무료 모델로, '/'가 있으면 그 모델 ID 그대로 (유료 가능)."""
    slots = []
    for w in words:
        if "/" in w:
            slots.append([w])
        else:
            hit = [m for m in free if w.lower() in m.lower()][:2]
            slots.append(hit or [f"{w} (무료 모델 없음)"])
    return slots


async def ask_many(prompt: str, system: str = "", models: list[str] | None = None, n: int = 3,
                   max_tokens: int = 3000) -> list[dict]:
    """같은 질문을 여러 모델에 동시에, 서로의 답을 모르게 따로 물어봄. 칸마다 {model, text} 또는 {model, error}."""
    if not configured():
        raise OpenRouterError("OPENROUTER_API_KEY가 설정되지 않았어요.")
    from . import quota

    try:
        quota.check_and_count("openrouter")
    except quota.QuotaError as e:
        raise OpenRouterError(str(e)) from e
    words = [m.strip() for m in (models or []) if m.strip()]
    msgs = _msgs(prompt, system)
    async with httpx.AsyncClient(timeout=180) as c:
        free = await free_models(c) if (not words or any("/" not in w for w in words)) else []
        slots = _resolve(words, free) if words else pick_diverse(free, max(1, min(n, 5)))
        if not slots:
            raise OpenRouterError("지금 쓸 수 있는 무료 모델을 못 찾았어요.")

        async def one(cands: list[str]) -> dict:
            if cands[0].endswith("(무료 모델 없음)"):
                return {"model": cands[0], "error": "이 이름의 무료 모델을 못 찾았어요. 전체 모델 ID를 써 주세요."}
            try:
                return await _try(c, cands, msgs, max_tokens)
            except OpenRouterError as e:
                return {"model": cands[0], "error": str(e)}
            except Exception as e:  # noqa: BLE001
                return {"model": cands[0], "error": f"{type(e).__name__}: {e}"}

        return list(await asyncio.gather(*(one(s) for s in slots)))
