import asyncio
import datetime as dt
import json

import httpx
import pytest

from app import datalab, server


_REAL_CLIENT = httpx.AsyncClient


def _mock(handler):
    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return _REAL_CLIENT(*a, **kw)

    return factory


def test_configured(setting):
    setting(naver_client_id="", naver_client_secret="")
    assert not datalab.configured()
    setting(naver_client_id="id")
    assert not datalab.configured()
    setting(naver_client_secret="sec")
    assert datalab.configured()


def test_resolve_category():
    assert datalab.resolve_category("디지털/가전") == ("디지털/가전", "50000003")
    assert datalab.resolve_category("50005542") == ("도서", "50005542")
    assert datalab.resolve_category(" 생활 / 건강 ") == ("생활/건강", "50000008")
    with pytest.raises(datalab.DatalabError, match="모르는 분야"):
        datalab.resolve_category("없는분야")


def test_parse_limits_and_filters():
    with pytest.raises(datalab.DatalabError, match="3개"):
        datalab.parse_categories("식품,도서,면세점,패션의류")
    with pytest.raises(datalab.DatalabError, match="5개"):
        datalab.parse_keywords("a,b,c,d,e,f")
    assert datalab.parse_filters(device="mo", gender="F", ages="20, 30대,60+") == {
        "device": "mo", "gender": "f", "ages": ["20", "30", "60"]}
    with pytest.raises(datalab.DatalabError, match="pc 또는 mo"):
        datalab.parse_filters(device="tablet")
    with pytest.raises(datalab.DatalabError, match="m\\(남성\\)"):
        datalab.parse_filters(gender="x")
    with pytest.raises(datalab.DatalabError, match="ages"):
        datalab.parse_filters(ages="20,70")


def test_resolve_dates_defaults():
    today = dt.date(2026, 12, 19)
    assert datalab.resolve_dates(time_unit="week", today=today) == ("2026-09-26", "2026-12-19")
    assert datalab.resolve_dates(time_unit="month", today=today) == ("2025-12-19", "2026-12-19")
    assert datalab.resolve_dates(time_unit="date", today=today) == ("2026-11-19", "2026-12-19")
    # 2017-08-01 이전은 자동으로 잘라 줌 (API 최소 날짜)
    assert datalab.resolve_dates("2015-01-01", "2017-09-01", "month")[0] == "2017-08-01"
    with pytest.raises(datalab.DatalabError, match="늦을 수 없어요"):
        datalab.resolve_dates("2026-12-10", "2026-12-01")
    with pytest.raises(datalab.DatalabError, match="YYYY-MM-DD"):
        datalab.resolve_dates("20261201")
    with pytest.raises(datalab.DatalabError, match="time_unit"):
        datalab.resolve_dates(time_unit="year")


def test_build_request_modes():
    today = dt.date(2026, 12, 19)
    path, body, target = datalab.build_request(
        "category", categories="디지털/가전, 50000008", time_unit="week", today=today)
    assert path == "/categories"
    assert body["category"] == [{"name": "디지털/가전", "param": ["50000003"]},
                                {"name": "생활/건강", "param": ["50000008"]}]
    assert body["startDate"] == "2026-09-26" and body["endDate"] == "2026-12-19" and body["timeUnit"] == "week"
    assert "디지털/가전" in target and "생활/건강" in target

    path, body, target = datalab.build_request(
        "keyword", category="디지털/가전", keywords="무선마우스, 로지텍 마우스", device="mo", gender="f", ages="20,30",
        today=today)
    assert path == "/category/keywords" and body["category"] == "50000003"
    assert body["keyword"] == [{"name": "무선마우스", "param": ["무선마우스"]},
                               {"name": "로지텍 마우스", "param": ["로지텍 마우스"]}]
    assert body["device"] == "mo" and body["gender"] == "f" and body["ages"] == ["20", "30"]

    path, body, _ = datalab.build_request("age", category="디지털/가전", keyword="무선마우스", today=today)
    assert path == "/category/keyword/age" and body["keyword"] == "무선마우스" and body["category"] == "50000003"
    path, body, target = datalab.build_request("gender", category="디지털/가전", today=today)
    assert path == "/category/gender" and "keyword" not in body and target == "디지털/가전 전체"
    path, body, _ = datalab.build_request("device", category="디지털/가전", keyword="무선마우스", today=today)
    assert path == "/category/keyword/device" and body["keyword"] == "무선마우스"
    # keyword 파라미터 하나만 줘도 keyword 모드가 된다
    path, body, _ = datalab.build_request("keyword", category="식품", keyword="감국", today=today)
    assert path == "/category/keywords" and body["keyword"][0]["param"] == ["감국"]

    with pytest.raises(datalab.DatalabError, match="하나만"):
        datalab.build_request("age", category="식품", keyword="a", keywords="a,b", today=today)
    with pytest.raises(datalab.DatalabError, match="mode"):
        datalab.build_request("forecast", category="식품", today=today)
    with pytest.raises(datalab.DatalabError, match="분야"):
        datalab.build_request("keyword", category="", keywords="a", today=today)


def test_query_keyword_and_fmt(monkeypatch, setting):
    setting(naver_client_id="nid", naver_client_secret="nsec")
    seen = {}

    def handler(req: httpx.Request):
        seen["method"] = req.method
        seen["url"] = str(req.url)
        seen["id"] = req.headers["x-naver-client-id"]
        seen["secret"] = req.headers["x-naver-client-secret"]
        seen["body"] = json.loads(req.read())
        return httpx.Response(200, json={"results": [
            {"title": "무선마우스", "keyword": ["무선마우스"],
             "data": [{"period": p, "ratio": r} for p, r in (
                 ("2026-09-26", 40.0), ("2026-10-24", 50.0), ("2026-11-21", 60.0), ("2026-12-12", 70.0),
                 ("2026-12-19", 100.0))]},
            {"title": "로지텍 마우스", "keyword": ["로지텍 마우스"],
             "data": [{"period": "2026-09-26", "ratio": 80.0}, {"period": "2026-12-19", "ratio": 20.0}]},
        ]})

    monkeypatch.setattr(datalab.httpx, "AsyncClient", _mock(handler))
    res = asyncio.run(datalab.query("keyword", category="디지털/가전", keywords="무선마우스,로지텍 마우스",
                                    start_date="2026-09-26", end_date="2026-12-19", time_unit="week"))
    assert seen["method"] == "POST"
    assert seen["url"] == "https://openapi.naver.com/v1/datalab/shopping/category/keywords"
    assert seen["id"] == "nid" and seen["secret"] == "nsec"
    assert seen["body"]["category"] == "50000003" and len(seen["body"]["keyword"]) == 2

    out = datalab.fmt(res)
    assert out.startswith("# 네이버 쇼핑인사이트: 키워드별 트렌드 — 디지털/가전: 무선마우스, 로지텍 마우스")
    assert "2026-09-26 ~ 2026-12-19 · 주간" in out and "기간 내 최고=100" in out
    assert "1. **무선마우스**" in out and "평균 64.0" in out and "최고 100 (12-19)" in out
    assert "▲ +60.0 (+150%)" in out
    assert "2. **로지텍 마우스**" in out and "▼ -60.0" in out
    assert "최근 5개: 09-26 40.0" in out and "12-19 100.0" in out


def test_query_age_grouped_fmt(monkeypatch, setting):
    setting(naver_client_id="nid", naver_client_secret="nsec")

    def handler(req: httpx.Request):
        body = json.loads(req.read())
        assert req.url.path.endswith("/category/keyword/age")
        assert body["keyword"] == "무선마우스" and body["category"] == "50000003"
        return httpx.Response(200, json={"results": [{"title": "무선마우스", "data": [
            {"period": "2026-11-01", "group": "20", "ratio": 50.0},
            {"period": "2026-11-01", "group": "30", "ratio": 80.0},
            {"period": "2026-11-01", "group": "60", "ratio": 10.0},
            {"period": "2026-11-08", "group": "20", "ratio": 70.0},
            {"period": "2026-11-08", "group": "30", "ratio": 60.0},
            {"period": "2026-11-08", "group": "60", "ratio": 20.0},
        ]}]})

    monkeypatch.setattr(datalab.httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.naver_shopping_trend(mode="age", category="50000003", keyword="무선마우스",
                                                  start_date="2026-11-01", end_date="2026-11-08"))
    assert "연령별 추이" in out and "## 무선마우스" in out
    assert "- **20대**" in out and "- **30대**" in out and "- **60대+**" in out
    # 나이 순서(20 → 30 → 60) 로 나온다
    assert out.index("20대") < out.index("30대") < out.index("60대+")


def test_datalab_error_mapping():
    r401 = httpx.Response(401, json={"errorMessage": "Authentication failed"})
    assert "데이터랩(쇼핑인사이트)" in datalab.explain_error(r401)
    r429 = httpx.Response(429, text="too many")
    assert "한도" in datalab.explain_error(r429)
    r400 = httpx.Response(400, json={"errorMessage": "Invalid category"})
    assert "Invalid category" in datalab.explain_error(r400)


def test_datalab_query_errors(monkeypatch, setting):
    setting(naver_client_id="nid", naver_client_secret="nsec")
    monkeypatch.setattr(datalab.httpx, "AsyncClient",
                        _mock(lambda req: httpx.Response(401, json={"errorMessage": "bad key"})))
    with pytest.raises(datalab.DatalabError, match="데이터랩"):
        asyncio.run(datalab.query("category", categories="식품"))


def test_server_shopping_trend_tool(monkeypatch, setting):
    setting(naver_client_id="", naver_client_secret="")
    assert asyncio.run(server.naver_shopping_trend(mode="category", categories="식품")).startswith("❌")

    setting(naver_client_id="nid", naver_client_secret="nsec")

    def handler(req: httpx.Request):
        body = json.loads(req.read())
        assert req.url.path.endswith("/categories") and body["device"] == "mo"
        return httpx.Response(200, json={"results": [
            {"title": "식품", "data": [{"period": "2026-11-01", "ratio": 50.0},
                                       {"period": "2026-11-08", "ratio": 100.0}]}]})

    monkeypatch.setattr(datalab.httpx, "AsyncClient", _mock(handler))
    out = asyncio.run(server.naver_shopping_trend(mode="category", categories="식품", device="mo",
                                                  start_date="2026-11-01", end_date="2026-11-08"))
    assert "분야별 트렌드" in out and "**식품**" in out and "필터 모바일" in out
    out = asyncio.run(server.naver_shopping_trend(mode="category", categories="없는분야"))
    assert out.startswith("❌") and "모르는 분야" in out
