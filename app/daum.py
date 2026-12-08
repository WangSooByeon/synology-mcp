"""카카오(다음) 검색 API: 블로그·카페·웹 문서, 장소(키워드) 검색. KAKAO_REST_KEY 하나로 씀 (무료, 카드 불필요)."""

from __future__ import annotations

import httpx

from .config import settings
from .text import strip_tags

API = "https://dapi.kakao.com"
_PATH = {"blog": "/v2/search/blog", "cafe": "/v2/search/cafe", "web": "/v2/search/web"}


class DaumError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.kakao_rest_key)


async def _get(path: str, params: dict) -> dict:
    if not configured():
        raise DaumError("KAKAO_REST_KEY가 없어요.")
    async with httpx.AsyncClient(timeout=10, base_url=API,
                                 headers={"Authorization": f"KakaoAK {settings.kakao_rest_key}"}) as c:
        r = await c.get(path, params=params)
    if r.status_code == 401:
        raise DaumError("카카오 REST API 키가 잘못됐어요.")
    if r.status_code == 403:
        raise DaumError(f"카카오 앱에서 이 API를 쓸 수 없어요 (앱 설정에서 사용 설정 확인): {r.text[:150]}")
    if r.status_code == 429:
        raise DaumError("카카오 API 하루 사용량을 넘었어요.")
    if r.status_code >= 400:
        raise DaumError(f"카카오 API 오류 {r.status_code}: {r.text[:150]}")
    return r.json()


async def search(kind: str, query: str, limit: int = 10, sort: str = "accuracy") -> list[dict]:
    """kind: blog / cafe / web. 결과 형식은 naver.search 와 같음."""
    if kind not in _PATH:
        raise DaumError(f"다음 검색은 {kind} 를 지원하지 않아요.")
    data = await _get(_PATH[kind], {"query": query, "size": max(1, min(limit, 50)),
                                    "sort": "recency" if sort == "date" else "accuracy"})
    out = []
    for d in data.get("documents", []):
        it = {"title": strip_tags(d.get("title")), "url": d.get("url", ""), "snippet": strip_tags(d.get("contents")),
              "source": f"daum_{kind}", "date": (d.get("datetime") or "")[:10]}
        if d.get("blogname") or d.get("cafename"):
            it["author"] = d.get("blogname") or d.get("cafename")
        if it["url"]:
            out.append(it)
    return out


async def places(query: str, limit: int = 10, x: float | None = None, y: float | None = None) -> list[dict]:
    """카카오 장소(키워드) 검색. x=경도, y=위도를 주면 가까운 순."""
    params: dict = {"query": query, "size": max(1, min(limit, 15))}
    if x is not None and y is not None:
        params.update(x=x, y=y, sort="distance")
    data = await _get("/v2/local/search/keyword.json", params)
    return [
        {"name": d.get("place_name", ""), "category": d.get("category_name", ""), "address": d.get("road_address_name")
         or d.get("address_name", ""), "phone": d.get("phone", ""), "url": d.get("place_url", ""),
         "distance_m": int(d["distance"]) if str(d.get("distance", "")).isdigit() else None}
        for d in data.get("documents", [])
    ]
