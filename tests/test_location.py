import asyncio
import datetime as dt
import xml.etree.ElementTree as ET

import pytest

from app import geocode, traccar, users

DEVICES = [{"id": 1, "name": "내폰", "uniqueId": "111", "status": "online", "lastUpdate": "2026-12-07T01:00:00.000+00:00"},
           {"id": 2, "name": "엄마폰", "uniqueId": "222", "status": "offline", "lastUpdate": None}]
STOPS = [
    # 최신 형식 (lat/lon)
    {"deviceId": 1, "startTime": "2026-12-06T03:00:00Z", "endTime": "2026-12-06T04:10:00Z", "lat": 33.4996, "lon": 126.5312, "address": None},
    # 예전 형식 (latitude/longitude, +0000)
    {"deviceId": 1, "startTime": "2026-12-06T05:00:00.000+0000", "endTime": "2026-12-06T05:05:00.000+0000", "latitude": 33.5, "longitude": 126.6},
    {"deviceId": 1, "startTime": "2026-12-06T06:00:00.000+0000", "endTime": "2026-12-06T06:40:00.000+0000", "latitude": 33.45, "longitude": 126.56},
]
TRIPS = [{"startTime": "2026-12-06T04:10:00Z", "endTime": "2026-12-06T04:50:00Z", "distance": 23456.0, "maxSpeed": 40}]
POS = [{"fixTime": f"2026-12-06T0{h}:00:00Z", "latitude": 33.4 + h / 100, "longitude": 126.5, "altitude": 10.0} for h in range(3, 7)]


@pytest.fixture
def fake(monkeypatch, data_dir, setting):
    setting(traccar_url="http://traccar:8082", traccar_user="a", timezone="Asia/Seoul")

    async def get(path, **params):
        return {"/devices": DEVICES, "/reports/stops": STOPS, "/reports/trips": TRIPS, "/positions": POS}[path]

    async def rev(lat, lon):
        return {"source": "kakao", "address": "제주특별자치도 제주시 어딘가",
                "places": [{"name": f"가게{lat:.2f}", "category": "카페", "distance_m": 5, "url": ""},
                           {"name": "옆집", "category": "음식점", "distance_m": 30, "url": ""}]}

    monkeypatch.setattr(traccar, "_get", get)
    monkeypatch.setattr(geocode, "reverse", rev)


def test_device_permissions(fake):
    owner = users.owner()
    mom = users.User(name="엄마", token="t", perms=["location"], devices=["엄마폰"])
    assert [d["name"] for d in asyncio.run(traccar.devices(owner))] == ["내폰", "엄마폰"]
    assert [d["name"] for d in asyncio.run(traccar.devices(mom))] == ["엄마폰"]
    with pytest.raises(traccar.TraccarError):
        asyncio.run(traccar.pick_device("내폰", mom))
    with pytest.raises(traccar.TraccarError, match="여러 개"):
        asyncio.run(traccar.pick_device("", owner))


def test_timeline(fake):
    d = DEVICES[0]
    start, end = traccar.day_range("2026-12-06")
    ss = asyncio.run(traccar.stops(d, start, end, 10))
    assert [s["minutes"] for s in ss] == [70, 40]  # 5분짜리는 제외
    assert ss[0]["start"].hour == 12  # UTC 03:00 → 서울 12:00
    ts = asyncio.run(traccar.trips(d, start, end))
    assert ts[0]["km"] == 23.5
    asyncio.run(traccar.name_stops(ss))
    md = traccar.timeline_md(d, ss, ts, start, end)
    assert "12:00–13:10 (1시간 10분) **가게33.50**" in md and "근처: 옆집" in md and "이동 23.5km" in md
    assert "map.kakao.com" in md


def test_day_range():
    a, b = traccar.day_range("2026-12-01", "2026-12-03")
    assert (a.date().isoformat(), b.date().isoformat()) == ("2026-12-01", "2026-12-03")
    y, _ = traccar.day_range("어제")
    assert y.date() == dt.datetime.now(traccar.tz()).date() - dt.timedelta(days=1)
    with pytest.raises(traccar.TraccarError):
        traccar.day_range("2026-01-01", "2026-03-01")


def test_gpx_and_map(fake):
    d = DEVICES[0]
    start, end = traccar.day_range("2026-12-06")
    pts = asyncio.run(traccar.positions(d, start, end))
    ss = asyncio.run(traccar.name_stops(asyncio.run(traccar.stops(d, start, end))))
    root = ET.fromstring(traccar.gpx(d, pts, ss))
    ns = {"g": "http://www.topografix.com/GPX/1/1"}
    assert len(root.findall(".//g:trkpt", ns)) == 4 and len(root.findall("g:wpt", ns)) == 2
    html = traccar.map_html(d, pts, ss, "제목<script>")
    assert "L.polyline" in html and "제목&lt;script&gt;" in html


def test_korea_bounds():
    assert geocode.in_korea(37.56, 126.97) and not geocode.in_korea(35.68, 139.76)
    assert "google.com" in geocode.map_link(35.68, 139.76)


def test_export_tool(fake, tmp_path, setting):
    root = tmp_path / "nas"
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    from app import server

    out = asyncio.run(server.location_export("2026-12-06", device="내폰", journal="# 제주 첫날"))
    assert out.startswith("✅"), out
    files = sorted(p.name for p in (root / "MCP" / "여행이동경로").iterdir())
    assert files == ["2026-12-06 내폰 기록.md", "2026-12-06 내폰 지도.html", "2026-12-06 내폰.gpx"]
    assert (root / "MCP" / "여행이동경로" / "2026-12-06 내폰 기록.md").read_text(encoding="utf-8").startswith("# 제주 첫날")
