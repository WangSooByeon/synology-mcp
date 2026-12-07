"""좌표 → 장소 이름. 국내는 카카오 로컬 API(가게 이름까지), 해외/키 없음은 OpenStreetMap Nominatim.
결과는 SQLite에 캐시 (약 10m 단위)."""

from __future__ import annotations

import asyncio
import json
import math
import time

import httpx

from . import db
from .config import settings

_nominatim_lock = asyncio.Lock()
_last_nominatim = 0.0

# 카카오 장소 분류: 음식점, 카페, 관광명소, 숙박, 문화시설, 대형마트, 편의점, 주차장 제외
KAKAO_CATS = ["FD6", "CE7", "AT4", "AD5", "CT1", "MT1"]
CAT_LABEL = {"FD6": "음식점", "CE7": "카페", "AT4": "관광명소", "AD5": "숙박", "CT1": "문화시설", "MT1": "대형마트"}


def _table():
    c = db.conn()
    c.execute("CREATE TABLE IF NOT EXISTS geocache (k TEXT PRIMARY KEY, v TEXT NOT NULL, ts REAL NOT NULL)")
    return c


def in_korea(lat: float, lon: float) -> bool:
    return 33.0 <= lat <= 38.7 and 124.5 <= lon <= 132.0


def dist_m(lat1, lon1, lat2, lon2) -> float:
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


async def _kakao(lat: float, lon: float) -> dict:
    h = {"Authorization": f"KakaoAK {settings.kakao_rest_key}"}
    out: dict = {"source": "kakao", "address": "", "places": []}
    async with httpx.AsyncClient(timeout=10, headers=h, base_url="https://dapi.kakao.com") as c:
        r = await c.get("/v2/local/geo/coord2address.json", params={"x": lon, "y": lat})
        if r.is_success and r.json().get("documents"):
            d = r.json()["documents"][0]
            road, jibun = d.get("road_address") or {}, d.get("address") or {}
            out["address"] = road.get("address_name") or jibun.get("address_name", "")
            if road.get("building_name"):
                out["building"] = road["building_name"]

        async def cat(code: str):
            rr = await c.get(
                "/v2/local/search/category.json",
                params={"category_group_code": code, "x": lon, "y": lat, "radius": 60, "sort": "distance", "size": 3},
            )
            return rr.json().get("documents", []) if rr.is_success else []

        for docs in await asyncio.gather(*(cat(code) for code in KAKAO_CATS)):
            for d in docs:
                out["places"].append(
                    {
                        "name": d.get("place_name", ""),
                        "category": d.get("category_name", "").split(" > ")[-1] or CAT_LABEL.get(d.get("category_group_code"), ""),
                        "distance_m": int(d.get("distance") or 0),
                        "url": d.get("place_url", ""),
                    }
                )
    out["places"].sort(key=lambda p: p["distance_m"])
    out["places"] = out["places"][:5]
    return out


async def _nominatim(lat: float, lon: float) -> dict:
    global _last_nominatim
    async with _nominatim_lock:  # 이용 정책: 초당 1회
        wait = 1.1 - (time.time() - _last_nominatim)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_nominatim = time.time()
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": "synology-naver-mcp/0.3 (self-hosted)"}) as c:
            r = await c.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 18, "accept-language": "ko,en", "namedetails": 1},
            )
    out: dict = {"source": "osm", "address": "", "places": []}
    if r.is_success:
        d = r.json()
        out["address"] = d.get("display_name", "")
        if d.get("name"):
            out["places"].append({"name": d["name"], "category": d.get("type", ""), "distance_m": 0, "url": ""})
    return out


async def reverse(lat: float, lon: float) -> dict:
    k = f"{lat:.4f},{lon:.4f}"
    c = _table()
    row = c.execute("SELECT v FROM geocache WHERE k=?", (k,)).fetchone()
    if row:
        return json.loads(row["v"])
    try:
        if settings.kakao_rest_key and in_korea(lat, lon):
            res = await _kakao(lat, lon)
        else:
            res = await _nominatim(lat, lon)
    except Exception as e:  # noqa: BLE001
        return {"source": "error", "address": "", "places": [], "error": str(e)}
    c.execute("INSERT OR REPLACE INTO geocache VALUES (?,?,?)", (k, json.dumps(res, ensure_ascii=False), time.time()))
    return res


def map_link(lat: float, lon: float, name: str = "") -> str:
    if in_korea(lat, lon):
        return f"https://map.kakao.com/link/map/{(name or '여기').replace(',', ' ')},{lat:.6f},{lon:.6f}"
    return f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"
