"""OAuth 로그인 전체 흐름 확인 (test_oauth.py 가 환경변수를 넣고 별도 프로세스로 실행)."""

import base64
import hashlib
import re
import secrets
import sys
from urllib.parse import parse_qs, urlparse

from starlette.testclient import TestClient

from app.server import build_app

H = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
     "MCP-Protocol-Version": "2025-06-18"}


def call(c, token, name, args=None, path="/mcp"):
    h = dict(H)
    if token:
        h["Authorization"] = f"Bearer {token}"
    r = c.post(path, headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args or {}}})
    assert r.status_code == 200, (r.status_code, r.text)
    return r.json()["result"]["content"][0]["text"]


def login(c, username, password):
    reg = c.post("/register", json={"redirect_uris": ["http://localhost/cb"], "token_endpoint_auth_method": "none",
                                    "grant_types": ["authorization_code", "refresh_token"], "client_name": "테스트앱"})
    assert reg.status_code == 201, reg.text
    cid = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = c.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": "http://localhost/cb",
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "st1"},
              follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = urlparse(r.headers["location"])
    assert loc.path == "/login"
    rid = parse_qs(loc.query)["req"][0]
    page = c.get("/login", params={"req": rid})
    assert "테스트앱" in page.text and "비밀번호" in page.text
    bad = c.post("/login", data={"req": rid, "username": username, "password": "wrong-pass"}, follow_redirects=False)
    assert bad.status_code == 200 and "맞지 않아요" in bad.text
    ok = c.post("/login", data={"req": rid, "username": username, "password": password}, follow_redirects=False)
    assert ok.status_code == 302, ok.text
    q = parse_qs(urlparse(ok.headers["location"]).query)
    assert q["state"] == ["st1"]
    tok = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "client_id": cid,
                                 "redirect_uri": "http://localhost/cb", "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    t = tok.json()
    # 리프레시
    ref = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"], "client_id": cid})
    assert ref.status_code == 200, ref.text
    return ref.json()["access_token"]


def main():
    with TestClient(build_app(), base_url="http://localhost") as c:
        # 인증 없이 → 401 + 로그인 안내
        r = c.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401 and "resource_metadata" in r.headers.get("www-authenticate", ""), r.headers
        assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
        assert c.get("/.well-known/oauth-authorization-server").json()["registration_endpoint"]

        owner = login(c, "admin", "owner-pass-123")
        assert "주인" in call(c, owner, "whoami")
        added = call(c, owner, "user_add", {"login_id": "엄마"})
        pw = re.search(r"비밀번호: (\S+)", added).group(1)
        assert "/mcp" in added

        mom = login(c, "엄마", pw)
        assert "엄마" in call(c, mom, "whoami")
        assert call(c, mom, "nas_find_files", {"keyword": "x"}).startswith("🔒")
        assert call(c, mom, "user_list").startswith("🔒")
        # 기억은 사람별로 분리
        call(c, owner, "memory_save", {"content": "주인은 커피를 좋아함", "kind": "preference"})
        call(c, mom, "memory_save", {"content": "엄마는 녹차를 좋아함", "kind": "preference"})
        mine = call(c, mom, "memory_search", {"query": ""})
        assert "녹차" in mine and "커피" not in mine
        # 예전 비밀 주소 방식도 주인으로 동작
        assert "주인" in call(c, None, "whoami", path="/mcp/static-owner-token")
        # 삭제하면 바로 끊김
        call(c, owner, "user_remove", {"login_id": "엄마"})
        h = dict(H, Authorization=f"Bearer {mom}")
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401
        # 초대 링크로 가입
        out = call(c, owner, "user_invite", {"note": "동생", "days": 2})
        link = re.search(r"(http://localhost/join/\S+)", out).group(1)
        path = urlparse(link).path
        assert "가입" in c.get(path).text
        bad = c.post(path, data={"username": "동생", "password": "pass12345", "password2": "pass99999"})
        assert "서로 달라요" in bad.text
        ok = c.post(path, data={"username": "동생", "password": "pass12345", "password2": "pass12345"})
        assert "가입 완료" in ok.text and "/mcp" in ok.text
        assert c.get(path).status_code == 410  # 한 번만
        sib = login(c, "동생", "pass12345")
        assert "동생" in call(c, sib, "whoami")
        assert call(c, sib, "invite_list").startswith("🔒")
        lst = call(c, owner, "invite_list")
        assert "가입 완료 (동생)" in lst
        out2 = call(c, owner, "user_invite", {"note": "삼촌"})
        assert "1개" in call(c, owner, "invite_revoke", {"code_or_note": "삼촌"})
        assert c.get(urlparse(re.search(r"(http://localhost/join/\S+)", out2).group(1)).path).status_code == 410
        assert c.get("/join/nonexistent").status_code == 410
    print("OAUTH_FLOW_OK")




def cimd_check():
    """client_id 가 URL인 경우(CIMD) 전체 흐름."""
    from app import oauth

    url = "https://claude.ai/oauth/mcp-oauth-client-metadata"

    async def fake_fetch(u):
        assert u == url
        return {"client_id": url, "client_name": "Claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"]}

    oauth.fetch_cimd = fake_fetch
    with TestClient(build_app(), base_url="http://localhost") as c:
        meta = c.get("/.well-known/oauth-authorization-server").json()
        assert meta["client_id_metadata_document_supported"] is True and "none" in meta["token_endpoint_auth_methods_supported"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        r = c.get("/authorize", params={"response_type": "code", "client_id": url,
                                        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                                        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"},
                  follow_redirects=False)
        assert r.status_code == 302, r.text
        rid = parse_qs(urlparse(r.headers["location"]).query)["req"][0]
        ok = c.post("/login", data={"req": rid, "username": "admin", "password": "owner-pass-123"}, follow_redirects=False)
        code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
        tok = c.post("/token", data={"grant_type": "authorization_code", "code": code, "client_id": url,
                                     "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "code_verifier": verifier})
        assert tok.status_code == 200, tok.text
        assert "주인" in call(c, tok.json()["access_token"], "whoami")
    print("CIMD_OK")


if __name__ == "__main__":
    main()
    cimd_check()
    sys.exit(0)
