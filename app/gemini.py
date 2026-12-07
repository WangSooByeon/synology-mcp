"""Google Gemini API 호출 (두 번째 의견 받기)."""

from __future__ import annotations

import re

import httpx

from .config import settings

API = "https://generativelanguage.googleapis.com/v1beta"
_resolved: dict[str, str] = {}


class GeminiError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.gemini_api_key)


def _headers() -> dict:
    return {"x-goog-api-key": settings.gemini_api_key, "Content-Type": "application/json"}


def _version_key(name: str) -> tuple:
    nums = tuple(int(x) for x in re.findall(r"\d+", name.split("/")[-1])[:3])
    stable = "preview" not in name and "exp" not in name
    return (stable, nums)


async def pick_model(client: httpx.AsyncClient, want: str = "flash") -> str:
    """사용 가능한 모델 중 가장 최신 flash(또는 pro) 모델을 고릅니다."""
    if want in _resolved:
        return _resolved[want]
    r = await client.get(f"{API}/models", headers=_headers(), params={"pageSize": 1000})
    r.raise_for_status()
    names = [
        m["name"].removeprefix("models/")
        for m in r.json().get("models", [])
        if "generateContent" in m.get("supportedGenerationMethods", [])
        and want in m["name"] and not any(x in m["name"] for x in ("lite", "image", "tts", "audio", "live", "thinking"))
    ]
    if not names:
        raise GeminiError(f"쓸 수 있는 Gemini {want} 모델을 찾지 못했어요.")
    _resolved[want] = max(names, key=_version_key)
    return _resolved[want]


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


async def ask(prompt: str, system: str = "", model: str = "", google_search: bool = False,
              max_tokens: int = 4096) -> dict:
    if not configured():
        raise GeminiError("GEMINI_API_KEY가 설정되지 않았어요. README의 '제미니 연결'을 보고 키를 넣어 주세요.")
    body: dict = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if google_search:
        body["tools"] = [{"google_search": {}}]
    async with httpx.AsyncClient(timeout=180) as client:
        name = model or settings.gemini_model
        auto = name in ("", "auto", "flash", "pro")
        if auto:
            name = await pick_model(client, "pro" if name == "pro" else "flash")
        r = await client.post(f"{API}/models/{name}:generateContent", headers=_headers(), json=body)
        if r.status_code == 404 and not auto:
            # 지정한 모델이 없어졌으면 최신 flash로
            name = await pick_model(client, "flash")
            r = await client.post(f"{API}/models/{name}:generateContent", headers=_headers(), json=body)
        if r.status_code == 429:
            raise GeminiError("Gemini 사용 한도를 넘었어요 (무료 한도). 잠시 후 다시 해 주세요.")
        if r.status_code in (400, 401, 403) and "API key" in r.text:
            raise GeminiError("Gemini API 키가 잘못됐어요. 키를 다시 확인해 주세요.")
        if r.status_code >= 400:
            msg = ""
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                pass
            raise GeminiError(f"Gemini 오류 {r.status_code}: {msg[:300]}")
        text, sources = _text(r.json())
    return {"model": name, "text": text, "sources": sources}
