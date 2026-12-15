import asyncio
import json
from urllib.parse import parse_qs, urlparse

import httpx
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import kakaotalk, notify, server, users


def test_kakao_link_and_send(monkeypatch, setting, data_dir):
    setting(kakao_rest_key="rk", kakao_client_secret="sec", public_url="https://mcp.example", telegram_bot_token="",
            telegram_chat_id="", ntfy_url="")
    sent = []

    def handler(req):
        if req.url.host == "kauth.kakao.com":
            form = parse_qs(req.read().decode())
            assert form["client_secret"] == ["sec"] and form["client_id"] == ["rk"]
            return httpx.Response(200, json={"access_token": "at", "expires_in": 43199, "refresh_token": "rt",
                                             "refresh_token_expires_in": 5184000})
        assert req.headers["authorization"] == "Bearer at"
        tmpl = json.loads(parse_qs(req.read().decode())["template_object"][0])
        sent.append(tmpl["text"])
        return httpx.Response(200, json={"result_code": 0})

    real = httpx.AsyncClient
    monkeypatch.setattr(kakaotalk.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler), **k))
    asyncio.run(server.user_add("엄마", password="pass12345"))
    tok = users.current.set(users.get("엄마"))
    try:
        out = asyncio.run(server.kakao_alert_connect())
    finally:
        users.current.reset(tok)
    start = urlparse(out.split("\n")[1])
    app = Starlette(routes=[Route("/kakao/start", kakaotalk.start), Route("/kakao/callback", kakaotalk.callback)])
    with TestClient(app) as c:
        r = c.get(start.path + "?" + start.query, follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["scope"] == ["talk_message"] and q["redirect_uri"] == ["https://mcp.example/kakao/callback"]
        done = c.get("/kakao/callback", params={"code": "c1", "state": q["state"][0]})
        assert "연결 완료" in done.text
    assert kakaotalk.linked("엄마") and not kakaotalk.linked("owner")
    asyncio.run(notify.send("💸 가격 알림", "39,000원", "https://shop/1", user="엄마"))
    assert any("39,000원" in t for t in sent)
    assert kakaotalk.unlink("엄마")
