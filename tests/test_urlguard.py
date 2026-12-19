"""SSRF 방어(urlguard) 회귀 테스트: 사설망 차단, 리다이렉트 재검사, 크기 상한."""

import asyncio
import json

import httpx
import pytest

from app import browser, extract, oauth, urlguard, webcontrol


@pytest.fixture
def public_example(monkeypatch):
    """example.com만 공인으로 치고 나머지는 실제 검사 (테스트에서 DNS를 안 타게)."""
    real = urlguard.host_blocked
    monkeypatch.setattr(urlguard, "host_blocked", lambda h: False if h == "example.com" else real(h))


# ---- host_blocked / check_url ----

@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "192.168.0.20", "10.1.2.3", "172.16.0.1",
                                  "[::1]", "::ffff:127.0.0.1", "nas", "router.local", "169.254.1.1",
                                  "100.64.0.1", "0.0.0.0", "2130706433", ""])
def test_private_hosts_blocked(host):
    assert urlguard.host_blocked(host)


def test_public_ip_allowed_and_webcontrol_reexport():
    assert not urlguard.host_blocked("8.8.8.8")
    assert webcontrol.host_blocked is urlguard.host_blocked  # 기존 import 호환


@pytest.mark.parametrize("url", ["http://127.0.0.1/admin", "http://192.168.0.20:5000/", "http://localhost/",
                                 "file:///etc/passwd", "ftp://example.com/x", "https://user:pw@example.com/"])
def test_check_url_blocks(url):
    with pytest.raises(urlguard.BlockedUrlError):
        urlguard.check_url(url)


def test_check_url_https_only(public_example):
    assert urlguard.check_url("https://example.com/x", schemes=("https",))
    with pytest.raises(urlguard.BlockedUrlError):
        urlguard.check_url("http://example.com/x", schemes=("https",))


# ---- extract._http_get ----

def test_http_get_private_blocked_without_request():
    called = []

    def handler(req):
        called.append(str(req.url))
        return httpx.Response(200, text="<html>내부</html>", headers={"content-type": "text/html"})

    got = asyncio.run(extract._http_get("http://127.0.0.1:5000/admin",
                                        transport=httpx.MockTransport(handler)))
    assert got is None and called == []  # 요청 자체가 나가지 않음


def test_http_get_redirect_to_private_blocked(public_example):
    called = []

    def handler(req):
        called.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1:5000/admin"})

    got = asyncio.run(extract._http_get("https://example.com/a",
                                        transport=httpx.MockTransport(handler)))
    assert got is None
    assert called == ["https://example.com/a"]  # 사설망으로는 요청이 안 감


def test_http_get_redirect_to_public_ok(public_example):
    def handler(req):
        if req.url.path == "/a":
            return httpx.Response(302, headers={"location": "/b"})
        return httpx.Response(200, text="<html>본문</html>", headers={"content-type": "text/html"})

    got = asyncio.run(extract._http_get("https://example.com/a",
                                        transport=httpx.MockTransport(handler)))
    assert got == ("https://example.com/b", "<html>본문</html>")


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for c in self.chunks:
            yield c


def test_http_get_size_cap_streaming(public_example, monkeypatch):
    monkeypatch.setattr(extract, "MAX_HTML_BYTES", 100)

    def handler(req):  # content-length 없이 조금씩 흘려보내는 큰 응답
        return httpx.Response(200, stream=_Stream([b"<html>" + b"x" * 60, b"y" * 60]),
                              headers={"content-type": "text/html"})

    got = asyncio.run(extract._http_get("https://example.com/big",
                                        transport=httpx.MockTransport(handler)))
    assert got is None


def test_read_capped_declared_length():
    async def go():
        def handler(req):
            return httpx.Response(200, content=b"x" * 1000)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            async with c.stream("GET", "https://example.com/") as r:
                with pytest.raises(urlguard.ResponseTooLargeError):
                    await urlguard.read_capped(r, 100)

    asyncio.run(go())


# ---- browser.get_html / route ----

def test_get_html_private_blocked_before_launch():
    with pytest.raises(urlguard.BlockedUrlError):
        asyncio.run(browser.BrowserPool().get_html("http://192.168.0.20:5000/"))


class _Req:
    def __init__(self, url, resource_type="document"):
        self.url, self.resource_type = url, resource_type


class _Route:
    def __init__(self, url, resource_type="document"):
        self.request = _Req(url, resource_type)
        self.action = None

    async def abort(self, code=None):
        self.action = ("abort", code)

    async def continue_(self):
        self.action = ("continue", None)


def test_browser_route_blocks_private_and_assets(public_example):
    async def go():
        route = browser._make_route(block_assets=True)
        r = _Route("http://127.0.0.1:5000/admin")
        await route(r)
        assert r.action == ("abort", "blockedbyclient")
        r = _Route("https://example.com/img.png", "image")
        await route(r)
        assert r.action[0] == "abort"  # 자원 차단
        r = _Route("https://example.com/page")
        await route(r)
        assert r.action == ("continue", None)

        # 쿠키(네이버 로그인) 경로: 자원은 허용하되 사설망은 여전히 차단
        route = browser._make_route(block_assets=False)
        r = _Route("https://example.com/img.png", "image")
        await route(r)
        assert r.action == ("continue", None)
        r = _Route("http://10.0.0.1/internal", "image")
        await route(r)
        assert r.action == ("abort", "blockedbyclient")

    asyncio.run(go())


# ---- oauth.fetch_cimd ----

def test_fetch_cimd_https_and_public_only(public_example):
    doc = {"client_id": "https://example.com/cimd.json", "redirect_uris": ["https://example.com/cb"]}

    def handler(req):
        return httpx.Response(200, content=json.dumps(doc), headers={"content-type": "application/json"})

    transport = httpx.MockTransport(handler)
    assert asyncio.run(oauth.fetch_cimd("https://example.com/cimd.json", transport=transport)) == doc
    with pytest.raises(urlguard.BlockedUrlError):  # http 금지
        asyncio.run(oauth.fetch_cimd("http://example.com/cimd.json", transport=transport))
    with pytest.raises(urlguard.BlockedUrlError):  # 사설망 금지
        asyncio.run(oauth.fetch_cimd("https://127.0.0.1/cimd.json", transport=transport))


def test_fetch_cimd_size_cap_and_no_redirect(public_example):
    def big(req):
        return httpx.Response(200, stream=_Stream([b'{"x":"' + b"a" * 15000, b"b" * 15000 + b'"}']),
                              headers={"content-type": "application/json"})

    with pytest.raises(urlguard.ResponseTooLargeError):
        asyncio.run(oauth.fetch_cimd("https://example.com/cimd.json",
                                     transport=httpx.MockTransport(big)))

    def redir(req):
        return httpx.Response(302, headers={"location": "https://127.0.0.1/cimd.json"})

    with pytest.raises(ValueError):
        asyncio.run(oauth.fetch_cimd("https://example.com/cimd.json",
                                     transport=httpx.MockTransport(redir)))
