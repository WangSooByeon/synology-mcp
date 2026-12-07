"""Traccar 위치 서버 연동: 기기, 머문 곳(stops), 이동(trips), 경로(positions)."""

from __future__ import annotations

import datetime as dt
import html
import json
from zoneinfo import ZoneInfo

import httpx

from . import geocode
from .config import settings
from .users import User, me


class TraccarError(RuntimeError):
    pass


def tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001
        return ZoneInfo("Asia/Seoul")


def _client() -> httpx.AsyncClient:
    if not settings.traccar_url:
        raise TraccarError("TRACCAR_URL 이 설정되지 않았어요. README의 '위치 기록(Traccar)'을 참고하세요.")
    kw: dict = {"base_url": settings.traccar_url + "/api", "timeout": 30, "headers": {"Accept": "application/json"}}
    if settings.traccar_token:
        kw["headers"]["Authorization"] = f"Bearer {settings.traccar_token}"
    elif settings.traccar_user:
        kw["auth"] = (settings.traccar_user, settings.traccar_password)
    else:
        raise TraccarError("TRACCAR_TOKEN 또는 TRACCAR_USER/TRACCAR_PASSWORD 를 설정하세요.")
    return httpx.AsyncClient(**kw)


async def _get(path: str, **params) -> list | dict:
    async with _client() as c:
        r = await c.get(path, params=params)
        if r.status_code == 401:
            raise TraccarError("Traccar 로그인 실패 (아이디/비밀번호 또는 토큰 확인).")
        r.raise_for_status()
        return r.json()


def parse_time(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    if len(s) > 5 and s[-5] in "+-" and s[-3] != ":":  # +0000 → +00:00
        s = s[:-2] + ":" + s[-2:]
    try:
        return dt.datetime.fromisoformat(s).astimezone(tz())
    except ValueError:
        return None


def iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day_range(date_from: str, date_to: str = "") -> tuple[dt.datetime, dt.datetime]:
    """'2026-12-07' 또는 '오늘'/'어제' → (시작, 끝) (현지 시간 기준 하루 단위)."""
    today = dt.datetime.now(tz()).date()

    def one(s: str) -> dt.date:
        s = (s or "").strip()
        if s in ("", "오늘", "today"):
            return today
        if s in ("어제", "yesterday"):
            return today - dt.timedelta(days=1)
        if s in ("그제", "그저께"):
            return today - dt.timedelta(days=2)
        try:
            return dt.date.fromisoformat(s)
        except ValueError as e:
            raise TraccarError("날짜는 2026-12-07 같은 형식이나 '오늘', '어제'로 주세요.") from e

    a = one(date_from)
    b = one(date_to) if date_to else a
    if b < a:
        a, b = b, a
    if (b - a).days > 31:
        raise TraccarError("한 번에 31일까지만 볼 수 있어요.")
    start = dt.datetime.combine(a, dt.time.min, tz())
    end = dt.datetime.combine(b, dt.time.max, tz())
    return start, end


# ---- 기기 / 권한 ----------------------------------------------------------------

def allowed(u: User, device: dict) -> bool:
    if u.name == "owner":
        return True
    return str(device.get("id")) in u.devices or device.get("name") in u.devices or device.get("uniqueId") in u.devices


async def devices(user: User | None = None) -> list[dict]:
    u = user or me()
    ds = await _get("/devices")
    return [d for d in ds if allowed(u, d)]


async def pick_device(name_or_id: str = "", user: User | None = None) -> dict:
    ds = await devices(user)
    if not ds:
        raise TraccarError("볼 수 있는 기기가 없어요. (주인에게 기기 권한을 요청하거나 Traccar에 기기를 등록하세요)")
    if not name_or_id:
        if len(ds) == 1:
            return ds[0]
        raise TraccarError("기기가 여러 개예요. device 에 이름을 넣어 주세요: " + ", ".join(d["name"] for d in ds))
    for d in ds:
        if name_or_id in (str(d["id"]), d["name"], d.get("uniqueId")):
            return d
    for d in ds:
        if name_or_id.lower() in d["name"].lower():
            return d
    raise TraccarError(f"'{name_or_id}' 기기를 못 찾았어요 (또는 볼 권한이 없어요).")


# ---- 머문 곳 / 이동 --------------------------------------------------------------

def _lat(x: dict, *keys: str) -> float | None:
    for k in keys:
        if x.get(k) is not None:
            return float(x[k])
    return None


async def stops(device: dict, start: dt.datetime, end: dt.datetime, min_minutes: int = 10) -> list[dict]:
    raw = await _get("/reports/stops", deviceId=device["id"], **{"from": iso(start), "to": iso(end)})
    out = []
    for s in raw:
        st, en = parse_time(s.get("startTime")), parse_time(s.get("endTime"))
        if not st or not en:
            continue
        minutes = (en - st).total_seconds() / 60
        if minutes < min_minutes:
            continue
        lat, lon = _lat(s, "lat", "latitude"), _lat(s, "lon", "longitude")
        if lat is None or lon is None:
            continue
        out.append({"start": st, "end": en, "minutes": round(minutes), "lat": lat, "lon": lon, "address": s.get("address") or ""})
    return out


async def trips(device: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    raw = await _get("/reports/trips", deviceId=device["id"], **{"from": iso(start), "to": iso(end)})
    out = []
    for t in raw:
        st, en = parse_time(t.get("startTime")), parse_time(t.get("endTime"))
        if not st or not en:
            continue
        out.append({
            "start": st, "end": en, "km": round((t.get("distance") or 0) / 1000, 1),
            "minutes": round((en - st).total_seconds() / 60),
            "max_kmh": round((t.get("maxSpeed") or 0) * 1.852),
        })
    return out


async def positions(device: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    raw = await _get("/positions", deviceId=device["id"], **{"from": iso(start), "to": iso(end)})
    out = []
    for p in raw:
        t = parse_time(p.get("fixTime") or p.get("deviceTime"))
        if t and p.get("latitude") is not None:
            out.append({"time": t, "lat": float(p["latitude"]), "lon": float(p["longitude"]),
                        "ele": p.get("altitude"), "speed": p.get("speed")})
    return out


async def name_stops(ss: list[dict]) -> list[dict]:
    for s in ss:
        g = await geocode.reverse(s["lat"], s["lon"])
        s["geo"] = g
        best = g["places"][0] if g.get("places") else None
        s["place"] = best["name"] if best else (g.get("building") or "")
        s["place_category"] = best["category"] if best else ""
        s["nearby"] = [p["name"] for p in g.get("places", [])[1:4]]
        s["addr"] = g.get("address") or s["address"]
        s["map"] = geocode.map_link(s["lat"], s["lon"], s["place"])
    return ss


def _hm(d: dt.datetime) -> str:
    return d.strftime("%H:%M")


def _dur(m: int) -> str:
    return f"{m // 60}시간 {m % 60}분" if m >= 60 else f"{m}분"


def timeline_md(device: dict, ss: list[dict], ts: list[dict], start: dt.datetime, end: dt.datetime) -> str:
    lines = [f"# 위치 기록: {device['name']} ({start:%Y-%m-%d} ~ {end:%Y-%m-%d})", ""]
    events = [("stop", s["start"], s) for s in ss] + [("trip", t["start"], t) for t in ts]
    events.sort(key=lambda e: e[1])
    day = None
    total_km = sum(t["km"] for t in ts)
    for kind, when, e in events:
        if when.date() != day:
            day = when.date()
            wd = "월화수목금토일"[day.weekday()]
            lines += ["", f"## {day:%m월 %d일} ({wd})"]
        if kind == "stop":
            label = e["place"] or "(이름 없는 곳)"
            cat = f" · {e['place_category']}" if e["place_category"] else ""
            near = f" · 근처: {', '.join(e['nearby'])}" if e["nearby"] else ""
            lines.append(f"- 📍 {_hm(e['start'])}–{_hm(e['end'])} ({_dur(e['minutes'])}) **{label}**{cat}")
            lines.append(f"  {e['addr']}{near}  [지도]({e['map']})")
        else:
            lines.append(f"- 🚗 {_hm(e['start'])}–{_hm(e['end'])} 이동 {e['km']}km ({_dur(e['minutes'])})")
    if not events:
        lines.append("이 기간에는 기록이 없어요. (휴대폰 Traccar Client가 켜져 있었는지 확인)")
    lines += ["", f"_머문 곳 {len(ss)}곳 · 이동 {len(ts)}번 · 총 {total_km:.1f}km_",
              "_가게 이름은 좌표 근처에서 찾은 것이라 바로 옆 가게일 수 있어요. '근처' 후보도 함께 보세요._"]
    return "\n".join(lines)


# ---- 파일로 내보내기 -------------------------------------------------------------

def gpx(device: dict, pts: list[dict], ss: list[dict]) -> str:
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gpx version="1.1" creator="synology-naver-mcp" xmlns="http://www.topografix.com/GPX/1/1">']
    for s in ss:
        name = html.escape(s.get("place") or s.get("addr") or "머문 곳")
        out.append(f'<wpt lat="{s["lat"]:.6f}" lon="{s["lon"]:.6f}"><time>{iso(s["start"])}</time><name>{name}</name>'
                   f'<desc>{_hm(s["start"])}-{_hm(s["end"])} {_dur(s["minutes"])}</desc></wpt>')
    out.append(f"<trk><name>{html.escape(device['name'])}</name><trkseg>")
    for p in pts:
        ele = f"<ele>{p['ele']:.1f}</ele>" if isinstance(p.get("ele"), (int, float)) else ""
        out.append(f'<trkpt lat="{p["lat"]:.6f}" lon="{p["lon"]:.6f}">{ele}<time>{iso(p["time"])}</time></trkpt>')
    out += ["</trkseg></trk>", "</gpx>"]
    return "\n".join(out)


def map_html(device: dict, pts: list[dict], ss: list[dict], title: str) -> str:
    line = [[round(p["lat"], 6), round(p["lon"], 6)] for p in pts]
    marks = [{"lat": s["lat"], "lon": s["lon"], "t": f"{_hm(s['start'])}–{_hm(s['end'])} ({_dur(s['minutes'])})",
              "n": s.get("place") or s.get("addr") or ""} for s in ss]
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>html,body,#m{{height:100%;margin:0}}</style></head><body><div id="m"></div><script>
const line={json.dumps(line)};const marks={json.dumps(marks, ensure_ascii=False)};
const m=L.map('m');L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',{{maxZoom:19,attribution:'© OpenStreetMap'}}).addTo(m);
const pl=L.polyline(line,{{color:'#e8590c',weight:4}}).addTo(m);
marks.forEach((s,i)=>L.marker([s.lat,s.lon]).addTo(m).bindPopup('<b>'+(i+1)+'. '+s.n.replace(/</g,'&lt;')+'</b><br>'+s.t));
const pts=line.concat(marks.map(s=>[s.lat,s.lon]));
if(pts.length)m.fitBounds(pts,{{padding:[20,20]}});else m.setView([37.56,126.97],11);
</script></body></html>"""
