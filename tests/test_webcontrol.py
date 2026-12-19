import asyncio
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import webcontrol as wc


# ---- 주소 검사 ----
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "192.168.0.20", "10.1.2.3", "172.16.0.1", "[::1]",
                                  "nas", "router.local", "169.254.1.1", "100.64.0.1", "0.0.0.0"])
def test_private_hosts_blocked(host):
    assert wc.host_blocked(host)


def test_public_ip_allowed():
    assert not wc.host_blocked("8.8.8.8")


def test_check_url():
    with pytest.raises(wc.WebError):
        wc.check_url("http://192.168.0.20:5000")
    with pytest.raises(wc.WebError):
        wc.check_url("file:///etc/passwd")
    with pytest.raises(wc.WebError):
        wc.check_url("javascript:alert(1)")
    assert wc.check_url("https://8.8.8.8/x") == "https://8.8.8.8/x"


# ---- 위험 동작 판정 ----
def _info(**kw):
    base = dict(text="", submit=False, formSubmits="", hasPw=False, hasText=False, search=False, secret=False, file=False)
    base.update(kw)
    return base


def test_risky_click():
    assert wc._risky_click(_info(text="결제하기"))
    assert wc._risky_click(_info(text="바로 구매"))
    assert wc._risky_click(_info(text="댓글 등록"))
    assert wc._risky_click(_info(text="Place order"))
    assert wc._risky_click(_info(text="예약하기"))
    assert wc._risky_click(_info(text="보내기", submit=True))
    assert wc._risky_click(_info(text="확인", submit=True, hasText=True))
    assert not wc._risky_click(_info(text="검색"))
    assert not wc._risky_click(_info(text="다음 페이지"))
    assert not wc._risky_click(_info(text="장바구니 보기"))
    assert not wc._risky_click(_info(text="조회", submit=True, formSubmits="조회"))


def test_risky_enter():
    assert not wc._risky_enter(_info(search=True))
    assert wc._risky_enter(_info(hasPw=True))
    assert wc._risky_enter(_info(hasText=True))
    assert not wc._risky_enter(_info())


# ---- 실제 브라우저로 끝까지 (Chromium 있을 때만) ----
PAGE = """<!doctype html><html><head><title>테스트 가게</title></head><body>
<h1>테스트 가게</h1><p>오늘의 상품은 사과입니다.</p>
<form id=s action="/search" role=search><input type=search name=q placeholder="상품 검색"><button>검색</button></form>
<a href="/next">다음 페이지</a>
<select name=size><option>작음</option><option>큼</option></select>
<input type=password name=pw aria-label="비밀번호">
<button onclick="document.body.dataset.paid='1'">결제하기</button>
<div style="display:none"><button>숨은 버튼</button></div>
</body></html>"""


class _H(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PAGE if not self.path.startswith(("/next", "/search")) else (
            f"<html><head><title>결과</title></head><body><p>주소 {self.path}</p></body></html>")
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def _chromium() -> str:
    for p in (os.environ.get("BROWSER_PATH", ""), "/opt/pw-browsers/chromium"):
        if p and os.path.isfile(p):
            return p
    return ""


@pytest.mark.skipif(not _chromium() and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), reason="Chromium 없음")
def test_browser_flow(setting, monkeypatch):
    setting(browser_path=_chromium())
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    real = wc.host_blocked
    monkeypatch.setattr(wc, "host_blocked", lambda h: False if h == "127.0.0.1" else real(h))

    from app.browser import BrowserPool

    pool = BrowserPool()  # 다른 테스트의 이벤트 루프에 묶인 브라우저와 섞이지 않게 새로 만든다
    monkeypatch.setattr(wc, "pool", pool)

    async def run():
        monkeypatch.setattr(wc, "_lock", asyncio.Lock())
        try:
            s = await wc.open_session("owner", base + "/")
            snap = await wc.snapshot(s)
            assert "테스트 가게" in snap and "사과" in snap
            assert "숨은 버튼" not in snap
            assert '검색칸 "상품 검색"' in snap and "비밀번호칸" in snap
            assert "옵션: 작음 / 큼" in snap

            def ref(word):
                line = next(ln for ln in snap.splitlines() if word in ln and ln.startswith("["))
                return int(line[1:line.index("]")])

            # 비밀번호 칸 입력 거부
            out = await wc.run_action(s, "type", ref("비밀번호칸"), "1234")
            assert out.startswith("🔒")
            # 결제 버튼은 확인 없이 안 누름
            out = await wc.run_action(s, "click", ref("결제하기"))
            assert "멈췄어요" in out
            assert await s.page.evaluate("document.body.dataset.paid") is None
            out = await wc.run_action(s, "click", ref("결제하기"), confirmed=True, show="none")
            assert await s.page.evaluate("document.body.dataset.paid") == "1"
            # 고르기
            await wc.run_action(s, "select", ref("옵션:"), "큼", show="none")
            assert await s.page.evaluate("document.querySelector('select').value") == "큼"
            # 검색 + 엔터 (검색칸은 확인 없이 됨)
            out = await wc.run_action(s, "type", ref("검색칸"), "사과", submit=True)
            assert "q=%EC%82%AC%EA%B3%BC" in out or "q=사과" in out
            # 링크 누르기
            await wc.run_action(s, "back", show="none")
            snap = await wc.snapshot(s)
            out = await wc.run_action(s, "click", ref("다음 페이지"))
            assert "/next" in out
            # 집 안 주소로는 이동 불가
            with pytest.raises(wc.WebError):
                await wc.run_action(s, "goto", text="http://192.168.0.20:5000")
            # 남의 세션은 못 씀
            with pytest.raises(wc.WebError):
                await wc.get("someone", s.id)
            assert await wc.close_session("owner", s.id)
            with pytest.raises(wc.WebError):
                await wc.get("owner", s.id)
        finally:
            await wc.close_all()
            await pool.close()

    try:
        asyncio.run(run())
    finally:
        srv.shutdown()


def test_idle_sessions_expire(monkeypatch):
    s = wc.Session(id="x", user="owner", ctx=None, page=None)
    now = s.used
    assert not wc._expired(s, now + 60)
    assert wc._expired(s, now + wc.IDLE_S + 1)
    s.used = now + wc.LIFETIME_S
    assert wc._expired(s, now + wc.LIFETIME_S + 1)


def test_cleanup_closes_only_expired_sessions(monkeypatch):
    class FakeCtx:
        def __init__(self):
            self.closed = 0

        async def close(self):
            self.closed += 1

    now = time.time()
    fresh_ctx, old_ctx = FakeCtx(), FakeCtx()
    fresh = wc.Session(id="fresh", user="owner", ctx=fresh_ctx, page=None, used=now, created=now)
    old = wc.Session(id="old", user="owner", ctx=old_ctx, page=None,
                     used=now - wc.IDLE_S - 1, created=now - wc.IDLE_S - 1)

    async def run():
        monkeypatch.setattr(wc, "_lock", asyncio.Lock())
        wc._sessions.clear()
        wc._sessions.update({"fresh": fresh, "old": old})
        try:
            n = await wc.cleanup()
            assert n == 1 and "old" not in wc._sessions and "fresh" in wc._sessions
            assert old_ctx.closed == 1 and fresh_ctx.closed == 0
        finally:
            wc._sessions.clear()

    asyncio.run(run())


def test_cleanup_loop_starts_and_stops_with_sessions(monkeypatch):
    class FakeCtx:
        async def close(self):
            pass

    async def run():
        monkeypatch.setattr(wc, "_lock", asyncio.Lock())
        wc._sessions.clear()
        wc._stop_cleanup_loop()
        wc._sessions["a"] = wc.Session(id="a", user="owner", ctx=FakeCtx(), page=None)
        wc._ensure_cleanup_loop()
        task = wc._cleanup_task
        assert task is not None and not task.done()
        await wc.close_all()
        assert wc._cleanup_task is None and not wc._sessions
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
