import asyncio

from app import extract, server, users


def test_naver_login_read(monkeypatch, setting, data_dir):
    setting(naver_cookies="NID_AUT=aaa; NID_SES=bbb")
    seen = {}

    async def fake_get_html(url, wait_selector=None, cookies=None, settle_ms=0):
        seen["cookies"] = cookies
        return url, "<html><head><title>1화</title></head><body><article>" + "<p>소설 본문 문장입니다. 주인공이 길을 걷는다.</p>" * 30 + "</article></body></html>"

    monkeypatch.setattr(extract.pool, "get_html", fake_get_html)
    out = asyncio.run(server.read_page("https://series.naver.com/novel/detail.series?productNo=1", use_naver_login=True))
    assert "소설 본문" in out
    assert {c["name"] for c in seen["cookies"]} == {"NID_AUT", "NID_SES"}
    # 네이버가 아닌 주소에는 쿠키를 보내지 않음
    out = asyncio.run(server.read_page("https://example.com/x", use_naver_login=True))
    assert out.startswith("❌")
    # 가족(권한 없음)은 주인 로그인을 못 씀
    tok = users.current.set(users.User(name="엄마", token="t", perms=["research"]))
    try:
        out = asyncio.run(server.read_page("https://series.naver.com/x", use_naver_login=True))
    finally:
        users.current.reset(tok)
    assert out.startswith("🔒")


def test_naver_login_redirect_to_login(monkeypatch, setting, data_dir):
    setting(naver_cookies="NID_AUT=old")

    async def fake_get_html(url, wait_selector=None, cookies=None, settle_ms=0):
        return "https://nid.naver.com/nidlogin.login", "<html></html>"

    monkeypatch.setattr(extract.pool, "get_html", fake_get_html)
    out = asyncio.run(server.read_page("https://series.naver.com/x", use_naver_login=True))
    assert "로그인이 풀렸" in out
