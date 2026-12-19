"""Google Gemini API 호출 (두 번째 의견 받기)."""

from __future__ import annotations

import logging
import re
import time

import httpx

from .config import settings

log = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com/v1beta"

# 고른 모델을 오래 캐시하지 않는다 (새 모델이 나오면 몇 시간 안에 반영되게)
_RESOLVED_TTL_S = 6 * 3600
_resolved: dict[str, str] = {}
_resolved_at: dict[str, float] = {}

# 이름에 들어 있으면 대화용(generateContent) 모델이 아닌 것들
# (이미지·음성·실시간 Live·검색 전용·임베딩 등)
_NON_CHAT = (
    "image", "tts", "audio", "live", "thinking", "transcribe", "embedding",
    "robotics", "decision", "banana", "omni", "genie", "lyria", "veo", "imagen",
    "native-audio", "computer-use", "deep-research", "antigravity",
)

# Gemini 4 세대부터는 모델 이름에 flash/pro 대신 고유 이름을 쓴다 (2026-12 기준).
# - 자동(auto) 기본값은 무료 티어에서 쓸 수 있는 빠른 모델부터:
#   Gemini Helium(2026-12-18 GA, Gemini 4 계열) → Gemini Hydrogen → 최신 Flash → Flash-Lite
# - pro 는 가장 똑똑한 모델부터:
#   Gemini Carbon(가장 강한 추론, 유료) → Gemini Neon(유료) → Gemini Argon(폐지·Carbon 자동 연결)
_FLASH_TIER = {"gemini-helium": 15, "gemini-4-hydrogen": 14}
_PRO_TIER = {"gemini-4-carbon": 25, "gemini-4-neon": 24, "gemini-4-argon": 23}
_GEN4_PAID = {"gemini-4-neon": 11, "gemini-4-carbon": 10, "gemini-4-argon": 9}


class GeminiError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def should_fallback(err: Exception) -> bool:
    """Gemini 무료 한도(429)·제한(403)·장애(5xx)·네트워크 오류면 OpenRouter 무료 모델로 대신 답할 수 있다."""
    if isinstance(err, GeminiError):
        if err.status in (403, 429, 500, 502, 503, 504):
            return True
        msg = str(err).lower()
        return any(k in msg for k in ("한도", "quota", "resource exhausted", "429", "503", "과부하", "오류 5"))
    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code in (403, 429, 500, 502, 503, 504)
    return isinstance(err, httpx.HTTPError)


def configured() -> bool:
    return bool(settings.gemini_api_key)


def _headers() -> dict:
    return {"x-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"}


def _version_key(name: str) -> tuple:
    """같은 등급 안에서 안정판·최신 버전을 고르는 키."""
    base = name.split("/")[-1].lower()
    nums = tuple(int(x) for x in re.findall(r"\d+", base)[:3]) or (0,)
    stable = not any(x in base for x in ("preview", "exp", "alpha", "beta"))
    return (1 if stable else 0, nums)


def _is_chat_model(name: str) -> bool:
    n = name.lower()
    return not any(x in n for x in _NON_CHAT)


def _sort_key(name: str, want: str) -> tuple:
    """클수록 먼저 고를 모델. 최신 세대 이름(Helium 등)과 옛 flash/pro 이름을 모두 다룬다."""
    n = name.lower()
    vk = _version_key(n)
    if want == "pro":
        if n in _PRO_TIER:
            tier = _PRO_TIER[n]
        elif "pro" in n and "lite" not in n:
            tier = 22
        elif n == "gemini-helium":
            tier = 21
        elif n == "gemini-4-hydrogen":
            tier = 20
        elif "flash" in n and "lite" not in n:
            tier = 19
        elif "lite" in n:
            tier = 1
        else:
            tier = 0
        return (tier, vk)

    # auto / flash: 돈이 안 드는 빠른 모델 우선
    if n in _FLASH_TIER:
        tier = _FLASH_TIER[n]
    elif "flash" in n and "lite" not in n:
        tier = 13
    elif "lite" in n:
        tier = 12
    elif n in _GEN4_PAID:
        tier = _GEN4_PAID[n]
    else:
        tier = 0
    return (tier, vk)


def _chat_models(models: list[dict]) -> list[str]:
    out = []
    for m in models:
        name = (m.get("name") or "").removeprefix("models/")
        if not name:
            continue
        if "generateContent" not in (m.get("supportedGenerationMethods") or []):
            continue
        if _is_chat_model(name):
            out.append(name)
    return out


async def pick_models(client: httpx.AsyncClient, want: str = "flash", limit: int = 3) -> list[str]:
    """쓸 수 있는 모델 목록을 최신 세대 우선순위로 정렬해 앞쪽 limit 개를 돌려준다."""
    want = "pro" if str(want).lower() == "pro" else "flash"
    r = await client.get(f"{API}/models", headers=_headers(), params={"pageSize": 1000})
    r.raise_for_status()
    names = _chat_models(r.json().get("models", []))
    if not names:
        raise GeminiError(f"쓸 수 있는 Gemini {want} 모델을 찾지 못했어요.")
    ranked = sorted(dict.fromkeys(names), key=lambda n: _sort_key(n, want), reverse=True)
    _resolved[want] = ranked[0]
    _resolved_at[want] = time.time()
    return ranked[: max(1, limit)]


async def pick_model(client: httpx.AsyncClient, want: str = "flash") -> str:
    """사용 가능한 모델 중 가장 알맞은 최신 모델 하나를 고릅니다."""
    want = "pro" if str(want).lower() == "pro" else "flash"
    cached = _resolved.get(want)
    if cached and time.time() - _resolved_at.get(want, 0.0) < _RESOLVED_TTL_S:
        return cached
    return (await pick_models(client, want, 1))[0]


def _text(data: dict) -> tuple[str, list[dict]]:
    cands = data.get("candidates") or []
    if not cands:
        why = (data.get("promptFeedback") or {}).get("blockReason", "")
        raise GeminiError(f"Gemini가 답하지 않았어요. {why}".strip())
    c = cands[0]
    text = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts", []) if not p.get("thought"))
    sources = []
    for ch in (c.get("groundingMetadata") or {}).get("groundingChunks", []) or []:
        w = ch.get("web") or {}
        if w.get("uri"):
            sources.append({"title": w.get("title", ""), "url": w["uri"]})
    return text.strip(), sources


def _request_body(prompt: str, system: str, google_search: bool, max_tokens: int) -> dict:
    body: dict = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if google_search:
        body["tools"] = [{"google_search": {}}]
    return body


def _error(resp: httpx.Response) -> GeminiError:
    if resp.status_code == 429:
        return GeminiError("Gemini 사용 한도를 넘었어요 (무료 한도). 잠시 후 다시 해 주세요.", status=429)
    if resp.status_code in (400, 401, 403) and "API key" in resp.text:
        return GeminiError("Gemini API 키가 잘못됐어요. 키를 다시 확인해 주세요.", status=resp.status_code)
    msg = ""
    try:
        msg = resp.json().get("error", {}).get("message", "")
    except ValueError:
        pass
    return GeminiError(f"Gemini 오류 {resp.status_code}: {msg[:300]}", status=resp.status_code)


async def ping() -> str:
    """관리 API 연결 테스트용: 모델 목록을 1개만 받아 키가 살아 있는지 확인한다."""
    if not configured():
        raise GeminiError("GEMINI_API_KEY가 없어요.")
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(f"{API}/models", headers=_headers(), params={"pageSize": 1})
    if r.status_code >= 400:
        raise _error(r)
    n = len(r.json().get("models", []))
    return f"키 확인됨 (모델 목록 조회 {n}건)"


def _retry_next(resp: httpx.Response) -> bool:
    """이 모델이 없어졌거나(404) 한도·혼잡(429/503), 또는 이 키로 못 쓰는 모델(403)이면 다음 후보로."""
    if resp.status_code in (404, 429, 503):
        return True
    return resp.status_code == 403 and "API key" not in resp.text


async def _post(client: httpx.AsyncClient, name: str, body: dict) -> httpx.Response:
    return await client.post(f"{API}/models/{name}:generateContent", headers=_headers(), json=body)


async def ask(prompt: str, system: str = "", model: str = "", google_search: bool = False,
              max_tokens: int = 4096) -> dict:
    if not configured():
        raise GeminiError("GEMINI_API_KEY가 설정되지 않았어요. README의 '제미니 연결'을 보고 키를 넣어 주세요.")
    from . import quota

    try:
        quota.check_and_count("gemini")
    except quota.QuotaError as e:
        raise GeminiError(str(e)) from e
    body = _request_body(prompt, system, google_search, max_tokens)
    async with httpx.AsyncClient(timeout=180) as client:
        wanted = (model or settings.gemini_model or "auto").strip()
        auto = wanted.lower() in ("", "auto", "flash", "pro")
        want = "pro" if wanted.lower() == "pro" else "flash"
        candidates = await pick_models(client, want, 3) if auto else [wanted]

        name, r = "", None
        last: tuple[str, httpx.Response] | None = None
        for i, cand in enumerate(candidates):
            resp = await _post(client, cand, body)
            last = (cand, resp)
            if _retry_next(resp) and i + 1 < len(candidates):
                log.info("Gemini 모델 %s(%s) 대신 다음 후보를 시도합니다", cand, resp.status_code)
                if _resolved.get(want) == cand:
                    _resolved.pop(want, None)
                continue
            name, r = cand, resp
            break
        if r is None and last is not None:
            name, r = last

        if r.status_code == 404 and not auto:
            # 지정한 모델이 없어졌으면 최신 flash 후보로 한 번 더 시도
            _resolved.pop("flash", None)
            for fb in await pick_models(client, "flash", 2):
                if fb == wanted:
                    continue
                r2 = await _post(client, fb, body)
                name, r = fb, r2
                if r2.status_code < 400 or not _retry_next(r2):
                    break

        if r.status_code == 400 and google_search and any(
            k in r.text.lower() for k in ("google_search", "grounding", "tool")
        ):
            # 이 모델/플랜이 구글 검색 도구를 못 쓰면 검색 없이 한 번 더
            plain = dict(body)
            plain.pop("tools", None)
            r2 = await _post(client, name, plain)
            if r2.status_code < 400:
                r = r2

        if r.status_code >= 400:
            raise _error(r)
        text, sources = _text(r.json())
        if auto:
            _resolved[want] = name
            _resolved_at[want] = time.time()
    return {"model": name, "text": text, "sources": sources}


async def describe_image(image_bytes: bytes, mime_type: str = "image/jpeg", prompt: str = "") -> dict:
    """사진 한 장을 Gemini 비전으로 설명한다 (사진 의미 검색 색인용).

    쿼터는 호출한 쪽(photo_semantic)이 photo_vision 종류로 센다. 여기서는 세지 않는다.
    반환: {model, text}
    """
    if not configured():
        raise GeminiError("GEMINI_API_KEY가 설정되지 않았어요.")
    import base64

    body = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": prompt or "이 사진을 한국어로 설명해 주세요."},
                {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}},
            ],
        }],
        "generationConfig": {"maxOutputTokens": 512},
    }
    async with httpx.AsyncClient(timeout=120) as client:
        candidates = await pick_models(client, "flash", 3)
        name, r = "", None
        for i, cand in enumerate(candidates):
            resp = await _post(client, cand, body)
            name, r = cand, resp
            if _retry_next(resp) and i + 1 < len(candidates):
                continue
            break
        if r is None or r.status_code >= 400:
            raise _error(r) if r is not None else GeminiError("Gemini 응답이 없어요.")
        text, _sources = _text(r.json())
    return {"model": name, "text": text}
