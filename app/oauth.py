"""OAuth 로그인: Claude/Gemini 커넥터가 '연결' 버튼을 누르면 이 서버의 로그인 화면이 뜨고,
아이디/비밀번호로 로그인하면 사람별 토큰이 발급된다.

- 클라이언트 등록(DCR), 토큰, 리프레시 토큰은 SQLite에 저장 → 컨테이너를 재시작해도 로그인 유지
- 예전 방식(비밀 주소 /mcp/<토큰>, Bearer 토큰)도 load_access_token 에서 그대로 받아준다
"""

from __future__ import annotations

import html
import secrets
import time
from collections import defaultdict, deque

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from . import db, users

ACCESS_TTL = 24 * 3600
REFRESH_TTL = 180 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token TEXT PRIMARY KEY,
    kind TEXT NOT NULL,              -- access / refresh
    client_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    scopes TEXT NOT NULL DEFAULT '',
    resource TEXT,
    expires_at INTEGER,
    pair TEXT                        -- 같은 묶음의 다른 토큰 (refresh ↔ access)
);
CREATE INDEX IF NOT EXISTS oauth_tokens_subject ON oauth_tokens(subject);
"""


def _c():
    c = db.conn()
    c.executescript(SCHEMA)
    return c


async def fetch_cimd(url: str) -> dict:
    import httpx

    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as c:
        r = await c.get(url, headers={"Accept": "application/json"})
        r.raise_for_status()
        if len(r.content) > 20000:
            raise ValueError("too large")
        return r.json()


class Provider:
    def __init__(self) -> None:
        self.pending: dict[str, dict] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.fails: dict[str, deque] = defaultdict(deque)
        self.cimd_cache: dict[str, tuple[float, OAuthClientInformationFull]] = {}

    # ---- 클라이언트 등록 ----
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id.startswith("https://"):
            return await self._cimd_client(client_id)
        row = _c().execute("SELECT info FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None

    async def _cimd_client(self, url: str) -> OAuthClientInformationFull | None:
        """Client ID Metadata Document: client_id 가 URL이면 그 주소의 JSON을 읽어 클라이언트로 쓴다 (Claude 기본 방식)."""
        cached = self.cimd_cache.get(url)
        if cached and time.time() - cached[0] < 3600:
            return cached[1]
        try:
            doc = await fetch_cimd(url)
        except Exception:  # noqa: BLE001
            return None
        if doc.get("client_id") != url or not doc.get("redirect_uris"):
            return None
        info = OAuthClientInformationFull(
            client_id=url,
            client_name=doc.get("client_name") or "",
            redirect_uris=doc["redirect_uris"],
            token_endpoint_auth_method="none",
            grant_types=doc.get("grant_types") or ["authorization_code", "refresh_token"],
            response_types=doc.get("response_types") or ["code"],
            scope=doc.get("scope"),
        )
        self.cimd_cache[url] = (time.time(), info)
        return info

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        _c().execute(
            "INSERT OR REPLACE INTO oauth_clients(client_id, info, created) VALUES (?,?,?)",
            (client_info.client_id, client_info.model_dump_json(), time.time()),
        )

    # ---- 로그인 화면으로 보내기 ----
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        for k in [k for k, v in self.pending.items() if now - v["ts"] > PENDING_TTL]:
            self.pending.pop(k, None)
        rid = secrets.token_urlsafe(16)
        self.pending[rid] = {"ts": now, "client_id": client.client_id, "client_name": client.client_name or "", "params": params}
        from .config import settings

        return f"{settings.public_url}/login?req={rid}"

    def finish_login(self, rid: str, user: users.User) -> str:
        p = self.pending.pop(rid)
        params: AuthorizationParams = p["params"]
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + CODE_TTL,
            client_id=p["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=user.name,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    # ---- 코드 → 토큰 ----
    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        c = self.codes.get(authorization_code)
        if not c or c.client_id != client.client_id or c.expires_at < time.time():
            return None
        return c

    def _issue(self, client_id: str, subject: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        now = int(time.time())
        c = _c()
        sc = " ".join(scopes)
        c.execute(
            "INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?,?)",
            (access, "access", client_id, subject, sc, resource, now + ACCESS_TTL, refresh),
        )
        c.execute(
            "INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?,?)",
            (refresh, "refresh", client_id, subject, sc, resource, now + REFRESH_TTL, access),
        )
        c.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (now,))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=sc or None)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "이미 사용한 코드예요.")
        return self._issue(client.client_id, authorization_code.subject or "", authorization_code.scopes,
                           authorization_code.resource)

    # ---- 리프레시 ----
    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        row = _c().execute(
            "SELECT * FROM oauth_tokens WHERE token=? AND kind='refresh' AND client_id=?", (refresh_token, client.client_id)
        ).fetchone()
        if not row or (row["expires_at"] and row["expires_at"] < time.time()):
            return None
        if not users.get(row["subject"]):
            return None  # 삭제된 사용자
        return RefreshToken(token=row["token"], client_id=row["client_id"], scopes=row["scopes"].split(),
                            expires_at=row["expires_at"], resource=row["resource"], subject=row["subject"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        c = _c()
        row = c.execute("SELECT pair FROM oauth_tokens WHERE token=?", (refresh_token.token,)).fetchone()
        if not row:
            raise TokenError("invalid_grant", "만료된 토큰이에요.")
        c.execute("DELETE FROM oauth_tokens WHERE token IN (?, ?)", (refresh_token.token, row["pair"]))
        return self._issue(client.client_id, refresh_token.subject or "", scopes or refresh_token.scopes,
                           refresh_token.resource)

    # ---- 요청마다 토큰 확인 ----
    async def load_access_token(self, token: str) -> AccessToken | None:
        # 1) 예전 방식: 주인 비밀키 / 사용자별 비밀키
        u = users.by_token(token)
        if u:
            return AccessToken(token=token, client_id="static", scopes=[], subject=u.name)
        # 2) OAuth 로그인 토큰
        row = _c().execute("SELECT * FROM oauth_tokens WHERE token=? AND kind='access'", (token,)).fetchone()
        if not row or (row["expires_at"] and row["expires_at"] < time.time()):
            return None
        if not users.get(row["subject"]):
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                           expires_at=row["expires_at"], resource=row["resource"], subject=row["subject"])

    async def revoke_token(self, token) -> None:
        t = getattr(token, "token", token)
        c = _c()
        row = c.execute("SELECT pair FROM oauth_tokens WHERE token=?", (t,)).fetchone()
        c.execute("DELETE FROM oauth_tokens WHERE token IN (?, ?)", (t, row["pair"] if row else ""))

    def logout_user(self, name: str) -> None:
        _c().execute("DELETE FROM oauth_tokens WHERE subject=?", (name,))

    # ---- 로그인 실패 제한 (IP당 10분에 10번) ----
    def too_many(self, ip: str) -> bool:
        q = self.fails[ip]
        now = time.time()
        while q and now - q[0] > 600:
            q.popleft()
        return len(q) >= 10


provider = Provider()

PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>로그인 · 네이버 리서치 MCP</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:#f4f5f7;
margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center;color:#1f2328}}
.card{{background:#fff;padding:28px 24px;border-radius:16px;box-shadow:0 4px 24px rgba(0,0,0,.08);width:min(360px,90vw)}}
h1{{font-size:20px;margin:0 0 6px}} p{{color:#59636e;font-size:14px;margin:0 0 20px}}
label{{display:block;font-size:13px;margin:12px 0 6px;color:#59636e}}
input{{width:100%;box-sizing:border-box;padding:12px;border:1px solid #d0d7de;border-radius:10px;font-size:16px}}
button{{width:100%;margin-top:20px;padding:13px;border:0;border-radius:10px;background:#03c75a;color:#fff;font-size:16px;font-weight:600}}
.err{{background:#ffebe9;color:#cf222e;padding:10px;border-radius:8px;font-size:14px;margin-bottom:8px}}
</style></head><body><form class="card" method="post" action="/login">
<h1>🔎 네이버 리서치 MCP</h1><p>{client} 에서 연결을 요청했어요. 받은 아이디와 비밀번호로 로그인하세요.</p>
{error}<input type="hidden" name="req" value="{req}">
<label for="u">아이디</label><input id="u" name="username" autocomplete="username" autocapitalize="none" required value="{username}">
<label for="p">비밀번호</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button type="submit">로그인하고 연결</button></form></body></html>"""

GONE = """<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>만료</title></head><body style="font-family:sans-serif;padding:40px;text-align:center">
<h2>로그인 요청이 만료됐어요</h2><p>Claude(또는 Gemini)로 돌아가서 다시 '연결'을 눌러 주세요.</p></body></html>"""


def _page(rid: str, error: str = "", username: str = "") -> HTMLResponse:
    p = provider.pending.get(rid)
    if not p:
        return HTMLResponse(GONE, status_code=400)
    name = html.escape(p["client_name"] or "AI 앱")
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return HTMLResponse(
        PAGE.format(client=name, error=err, req=html.escape(rid), username=html.escape(username)),
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
    )


async def login_get(request: Request) -> Response:
    return _page(request.query_params.get("req", ""))


async def login_post(request: Request) -> Response:
    form = await request.form()
    rid, username, password = str(form.get("req", "")), str(form.get("username", "")), str(form.get("password", ""))
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    if rid not in provider.pending:
        return HTMLResponse(GONE, status_code=400)
    if provider.too_many(ip):
        return _page(rid, "로그인 실패가 너무 많아요. 10분 뒤에 다시 해 주세요.", username)
    u = users.login(username, password)
    if not u:
        provider.fails[ip].append(time.time())
        return _page(rid, "아이디 또는 비밀번호가 맞지 않아요.", username)
    return RedirectResponse(provider.finish_login(rid, u), status_code=302)
