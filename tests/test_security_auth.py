"""보안 하드닝 회귀 테스트: 무인증 기동 거부, XFF 스푸핑, CORS 기본값, 레이트리밋."""

import asyncio
import json
import sys
import types

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient

from app import admin, chat_web, invites, notesweb, server
from app.config import Settings
from app.oauth import provider
from app.ratelimit import LoginLimiter, client_ip


@pytest.fixture(autouse=True)
def _reset_limiters():
    for limiter in (admin._auth_limiter, chat_web._limiter, notesweb._limiter,
                    invites._limiter, provider.limiter):
        limiter.clear()
    yield
    for limiter in (admin._auth_limiter, chat_web._limiter, notesweb._limiter,
                    invites._limiter, provider.limiter):
        limiter.clear()


def _request(direct: str, xff: str = "") -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request({
        "type": "http", "method": "GET", "path": "/", "headers": headers,
        "client": (direct, 12345), "server": ("test", 80), "scheme": "http",
    })


# ---- 설정 기본값 ---------------------------------------------------------------

def test_config_security_defaults(monkeypatch):
    for name in ("ADMIN_CORS_ORIGINS", "ALLOW_NO_AUTH", "TRUSTED_PROXIES", "DSM_CERT_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)
    s = Settings()
    assert s.admin_cors_origins == ""
    assert s.allow_no_auth is False
    assert s.trusted_proxies == ""
    assert s.dsm_cert_fingerprint == ""


def test_config_security_env(monkeypatch):
    monkeypatch.setenv("ALLOW_NO_AUTH", "1")
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1, 172.17.0.0/16")
    monkeypatch.setenv("DSM_CERT_FINGERPRINT", "AA:BB:CC")
    monkeypatch.setenv("ADMIN_CORS_ORIGINS", "https://miniapp.example")
    s = Settings()
    assert s.allow_no_auth is True
    assert s.trusted_proxies == "127.0.0.1, 172.17.0.0/16"
    assert s.dsm_cert_fingerprint == "AA:BB:CC"
    assert s.admin_cors_origins == "https://miniapp.example"


# ---- 1. 무인증 fail-open 차단 ----------------------------------------------------

def _no_auth(setting, **kw):
    base = dict(transport="http", public_url="", owner_password="",
                auth_token="", allow_no_auth=False)
    base.update(kw)
    setting(**base)


def test_http_without_auth_refuses_to_start(setting):
    _no_auth(setting)
    with pytest.raises(SystemExit, match="MCP_AUTH_TOKEN"):
        server.ensure_http_auth()
    # OWNER_PASSWORD 만 있고 PUBLIC_URL 이 없으면 OAuth가 안 켜지므로 거부
    _no_auth(setting, owner_password="pw-1234")
    with pytest.raises(SystemExit):
        server.ensure_http_auth()
    # PUBLIC_URL 만 있어도 거부
    _no_auth(setting, public_url="https://example.com")
    with pytest.raises(SystemExit):
        server.ensure_http_auth()


def test_http_auth_variants_allowed(setting):
    _no_auth(setting, auth_token="secret-token")
    server.ensure_http_auth()
    _no_auth(setting, public_url="https://example.com", owner_password="pw-1234")
    server.ensure_http_auth()
    # stdio 는 예외
    _no_auth(setting, transport="stdio")
    server.ensure_http_auth()


def test_allow_no_auth_permits_with_warning(setting, caplog):
    _no_auth(setting, allow_no_auth=True)
    with caplog.at_level("WARNING"):
        server.ensure_http_auth()
    assert "ALLOW_NO_AUTH" in caplog.text


def test_main_refuses_and_forwarded_ips(setting, monkeypatch):
    calls = {}
    fake_uvicorn = types.SimpleNamespace(run=lambda app, **kw: calls.update(kw))
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(server, "build_app", lambda: object())

    _no_auth(setting, trusted_proxies="")
    with pytest.raises(SystemExit):
        server.main()
    assert calls == {}

    # ALLOW_NO_AUTH=1 이면 기동하되, 프록시 헤더는 신뢰하지 않는다
    _no_auth(setting, allow_no_auth=True, trusted_proxies="")
    server.main()
    assert calls["proxy_headers"] is False

    # TRUSTED_PROXIES 를 주면 그 범위만 forwarded_allow_ips 로 넘어간다
    _no_auth(setting, auth_token="secret-token", trusted_proxies="127.0.0.1, 10.0.0.0/8, bogus")
    server.main()
    assert calls["proxy_headers"] is True
    assert "127.0.0.1/32" in calls["forwarded_allow_ips"]
    assert "10.0.0.0/8" in calls["forwarded_allow_ips"]
    assert "bogus" not in calls["forwarded_allow_ips"]


# ---- 5. 클라이언트 IP / XFF ------------------------------------------------------

def test_client_ip_ignores_spoofed_xff():
    # TRUSTED_PROXIES 미설정: XFF 위조 무시
    assert client_ip(_request("203.0.113.9", "1.2.3.4"), trusted="") == "203.0.113.9"
    # 직접 연결 상대가 신뢰 프록시가 아니면 역시 무시
    assert client_ip(_request("203.0.113.9", "1.2.3.4"), trusted="10.0.0.0/8") == "203.0.113.9"


def test_client_ip_trusted_proxy():
    # 신뢰 프록시 뒤: 실제 클라이언트 인정
    req = _request("10.0.0.2", "198.51.100.7, 10.0.0.3")
    assert client_ip(req, trusted="10.0.0.0/8") == "198.51.100.7"
    # 체인 왼쪽에 끼운 가짜 IP는 쓰이지 않는다 (처음 만나는 비신뢰 주소가 클라이언트)
    req = _request("10.0.0.2", "1.1.1.1, 198.51.100.7")
    assert client_ip(req, trusted="10.0.0.0/8") == "198.51.100.7"
    # 전부 신뢰 프록시면 가장 왼쪽
    req = _request("10.0.0.2", "10.0.0.9, 10.0.0.3")
    assert client_ip(req, trusted="10.0.0.0/8") == "10.0.0.9"
    # 깨진 XFF는 헤더 전체를 믿지 않는다
    req = _request("10.0.0.2", "not-an-ip")
    assert client_ip(req, trusted="10.0.0.0/8") == "10.0.0.2"


def test_client_ip_uses_settings(setting):
    setting(trusted_proxies="127.0.0.1")
    assert client_ip(_request("127.0.0.1", "198.51.100.7")) == "198.51.100.7"
    setting(trusted_proxies="")
    assert client_ip(_request("127.0.0.1", "198.51.100.7")) == "127.0.0.1"


# ---- 5. LoginLimiter --------------------------------------------------------------

class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_login_limiter_ip_limit_and_expiry():
    clock = _Clock()
    lim = LoginLimiter(limit=3, window=600, clock=clock)
    for _ in range(3):
        assert lim.record_failure("1.2.3.4", "엄마") >= 0
    assert lim.is_blocked("1.2.3.4", "엄마")
    assert lim.is_blocked("1.2.3.4")  # IP 단위
    assert not lim.is_blocked("5.6.7.8", "아빠")
    clock.now += 601
    assert not lim.is_blocked("1.2.3.4", "엄마")
    assert len(lim) == 0  # 만료 정리


def test_login_limiter_account_lock_across_ips_progressive():
    clock = _Clock()
    lim = LoginLimiter(limit=100, window=3600, account_limit=3,
                       base_lock=60, max_lock=1000, clock=clock)
    # IP를 바꿔 가며 같은 계정 공격 → 계정 잠금
    for ip in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        lim.record_failure(ip, "admin")
    assert lim.is_blocked("9.9.9.9", "admin")
    assert lim.retry_after("9.9.9.9", "admin") == pytest.approx(60, abs=1)
    assert not lim.is_blocked("9.9.9.9", "엄마")
    # 잠금이 풀린 뒤 또 실패하면 잠금이 2배로 길어진다
    clock.now += 61
    lim.record_failure("4.4.4.4", "admin")
    assert lim.retry_after("9.9.9.9", "admin") == pytest.approx(120, abs=1)
    # 성공하면 계정 잠금 해제
    lim.record_success("9.9.9.9", "admin")
    assert not lim.is_blocked("9.9.9.9", "admin")


def test_login_limiter_caps_records():
    clock = _Clock()
    lim = LoginLimiter(limit=10, window=600, max_keys=5, clock=clock)
    for i in range(50):
        clock.now += 1
        lim.record_failure(f"10.0.0.{i}", f"user{i}")
    assert len(lim._by_ip) <= 5
    assert len(lim._by_pair) <= 5
    assert len(lim._by_account) <= 5


# ---- 7. CORS 기본값 + admin 레이트리밋 ---------------------------------------------

def test_admin_cors_default_empty(setting):
    setting(admin_cors_origins="")
    assert admin._cors_headers("https://miniapp.example") == {}
    assert admin._cors_headers(None) == {}
    setting(admin_cors_origins="https://miniapp.example")
    assert admin._cors_headers("https://miniapp.example")["Access-Control-Allow-Origin"] == \
        "https://miniapp.example"
    assert admin._cors_headers("https://evil.example") == {}


def test_admin_auth_rate_limited_and_xff_spoof_ignored(setting, data_dir):
    setting(admin_api_token="adm-token-1234", admin_cors_origins="", trusted_proxies="")
    app = Starlette(routes=[Route("/api/admin/users", admin.users_endpoint, methods=["GET"])])
    c = TestClient(app, base_url="http://localhost")
    # XFF를 매번 바꿔도 직접 연결 IP 기준이라 제한을 피할 수 없다
    for i in range(10):
        r = c.get("/api/admin/users", headers={
            "Authorization": "Bearer wrong", "X-Forwarded-For": f"1.2.3.{i}",
            "Origin": "https://miniapp.example",
        })
        assert r.status_code == 401
        assert "access-control-allow-origin" not in r.headers  # CORS 기본 비어 있음
    r = c.get("/api/admin/users", headers={"Authorization": "Bearer adm-token-1234"})
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0


def test_admin_auth_success_clears_failures(setting, data_dir):
    setting(admin_api_token="adm-token-1234", admin_cors_origins="", trusted_proxies="")
    app = Starlette(routes=[Route("/api/admin/users", admin.users_endpoint, methods=["GET"])])
    c = TestClient(app, base_url="http://localhost")
    for _ in range(9):
        assert c.get("/api/admin/users", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/api/admin/users", headers={"Authorization": "Bearer adm-token-1234"}).status_code == 200
    for _ in range(9):
        assert c.get("/api/admin/users", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/api/admin/users", headers={"Authorization": "Bearer adm-token-1234"}).status_code == 200


# ---- 로그인 경로 통합 (XFF 스푸핑으로 제한 우회 불가) ------------------------------

def test_chat_login_xff_spoof_does_not_bypass_limit(setting, data_dir):
    setting(admin_api_token="", owner_id="admin", owner_password="pw-1234",
            public_url="", trusted_proxies="")
    chat_web._sessions.clear()
    app = Starlette(routes=[Route("/api/chat/login", chat_web.api_login, methods=["POST"])])
    c = TestClient(app, base_url="http://localhost")
    for i in range(chat_web.LOGIN_FAIL_LIMIT):
        r = c.post("/api/chat/login", json={"username": "admin", "password": "bad"},
                   headers={"X-Forwarded-For": f"1.2.3.{i}"})
        assert r.status_code == 401
    r = c.post("/api/chat/login", json={"username": "admin", "password": "pw-1234"})
    assert r.status_code == 429


def test_notes_login_rate_limited(setting, data_dir):
    setting(owner_id="admin", owner_password="pw-1234", trusted_proxies="")
    app = Starlette(routes=[Route("/notes/login", notesweb.notes_login, methods=["POST"])])
    c = TestClient(app, base_url="http://localhost")
    for i in range(10):
        r = c.post("/notes/login", data={"username": "admin", "password": "bad"},
                   headers={"X-Forwarded-For": f"1.2.3.{i}"}, follow_redirects=False)
        assert r.status_code == 401
    r = c.post("/notes/login", data={"username": "admin", "password": "pw-1234"},
               follow_redirects=False)
    assert r.status_code == 429


def test_invite_invalid_code_rate_limited(setting, data_dir):
    setting(trusted_proxies="")
    app = Starlette(routes=[Route("/join/{code}", invites.join_post, methods=["POST"])])
    c = TestClient(app, base_url="http://localhost")
    for i in range(10):
        r = c.post("/join/nope", data={"username": "x", "password": "password1",
                                       "password2": "password1"},
                   headers={"X-Forwarded-For": f"1.2.3.{i}"})
        assert r.status_code == 410
    r = c.post("/join/nope", data={"username": "x", "password": "password1",
                                   "password2": "password1"})
    assert r.status_code == 429


def test_oauth_login_rate_limited(setting, data_dir):
    from app import oauth

    setting(owner_id="admin", owner_password="pw-1234", trusted_proxies="")
    provider.pending["rid1"] = {"ts": 0, "client_id": "c", "client_name": "테스트", "params": None}
    try:
        app = Starlette(routes=[Route("/login", oauth.login_post, methods=["POST"])])
        c = TestClient(app, base_url="http://localhost")
        for i in range(10):
            r = c.post("/login", data={"req": "rid1", "username": "admin", "password": "bad"},
                       headers={"X-Forwarded-For": f"1.2.3.{i}"}, follow_redirects=False)
            assert r.status_code == 200 and "맞지 않아요" in r.text
        r = c.post("/login", data={"req": "rid1", "username": "admin", "password": "pw-1234"},
                   follow_redirects=False)
        assert "실패가 너무 많아요" in r.text
    finally:
        provider.pending.pop("rid1", None)


# ---- 10. /health 최소화 -------------------------------------------------------------

def test_health_minimal():
    resp = asyncio.run(server.health(_request("1.2.3.4")))
    assert resp.status_code == 200
    assert json.loads(resp.body) == {"ok": True}
