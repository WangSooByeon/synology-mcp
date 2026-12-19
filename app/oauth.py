"""OAuth 로그인: Claude/Gemini 커넥터가 '연결' 버튼을 누르면 이 서버의 로그인 화면이 뜨고,
아이디/비밀번호로 로그인하면 사람별 토큰이 발급된다.

- 클라이언트 등록(DCR), 토큰, 리프레시 토큰은 SQLite에 저장 → 컨테이너를 재시작해도 로그인 유지
- access/refresh 토큰은 DB에 SHA-256 해시로만 저장한다 (pair 도 해시). 옛 평문 행은
  읽을 때 해시로 마이그레이션한다. 이미 교환한 refresh 토큰이 다시 오면 재사용으로 보고
  그 사용자의 토큰을 전부 폐기한다 (사용된 refresh 해시는 원래 만료까지 보관).
- 예전 방식(비밀 주소 /mcp/<토큰>, Bearer 토큰)도 load_access_token 에서 그대로 받아준다
"""

from __future__ import annotations

import html
import logging
import os
import secrets
import time
from pathlib import Path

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

from . import db, statefile, users
from .ratelimit import LoginLimiter, client_ip

log = logging.getLogger(__name__)

ACCESS_TTL = 24 * 3600
REFRESH_TTL = 180 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 900
CIMD_TTL = 3600
CLEANUP_INTERVAL = 300  # 주기 정리를 실제로 돌리는 최소 간격(초)

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token TEXT PRIMARY KEY,          -- 토큰 평문이 아니라 SHA-256 해시
    kind TEXT NOT NULL,              -- access / refresh
    client_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    scopes TEXT NOT NULL DEFAULT '',
    resource TEXT,
    expires_at INTEGER,
    pair TEXT                        -- 같은 묶음의 다른 토큰 해시 (refresh ↔ access)
);
CREATE INDEX IF NOT EXISTS oauth_tokens_subject ON oauth_tokens(subject);
CREATE TABLE IF NOT EXISTS oauth_used_refresh (
    token_hash TEXT PRIMARY KEY,     -- 이미 교환된 refresh 토큰 해시 (재사용 탐지용)
    subject TEXT NOT NULL,
    client_id TEXT NOT NULL DEFAULT '',
    used_at REAL NOT NULL,
    expires_at INTEGER               -- 원래 refresh 만료까지 보관 후 정리
);
CREATE INDEX IF NOT EXISTS oauth_used_refresh_subject ON oauth_used_refresh(subject);
"""


def _migrate_plaintext(c) -> None:
    """옛 평문 토큰 행을 해시로 바꾼다. 해시(64자 hex)가 아닌 값만 대상."""
    rows = c.execute(
        "SELECT token, pair FROM oauth_tokens WHERE length(token) != 64 OR token GLOB '*[^0-9a-f]*'"
        " OR (pair IS NOT NULL AND pair != '' AND (length(pair) != 64 OR pair GLOB '*[^0-9a-f]*'))"
    ).fetchall()
    for row in rows:
        token, pair = row["token"], row["pair"]
        new_token = token if statefile.is_token_hash(token) else statefile.token_hash(token)
        new_pair = pair if not pair or statefile.is_token_hash(pair) else statefile.token_hash(pair)
        if new_token != token:
            c.execute("UPDATE OR IGNORE oauth_tokens SET token=?, pair=? WHERE token=?",
                      (new_token, new_pair, token))
            # 해시가 이미 있는 행과 겹치면(같은 토큰 중복) 평문 행을 지운다
            c.execute("DELETE FROM oauth_tokens WHERE token=?", (token,))
        elif new_pair != pair:
            c.execute("UPDATE oauth_tokens SET pair=? WHERE token=?", (new_pair, token))
    if rows:
        log.info("OAuth 토큰 %d건을 해시 저장으로 마이그레이션함", len(rows))


_last_chmod = 0.0


def _chmod_db() -> None:
    """토큰이 든 SQLite 파일(+WAL)을 0o600 으로 (best effort, 1분에 한 번만)."""
    global _last_chmod
    if time.time() - _last_chmod < 60:
        return
    _last_chmod = time.time()
    try:
        from .config import settings

        base = Path(settings.data_dir) / "mcp.db"
        for suffix in ("", "-wal", "-shm"):
            p = base.with_name(base.name + suffix)
            if p.exists():
                os.chmod(p, 0o600)
    except OSError:
        pass


def _c():
    c = db.conn()
    c.executescript(SCHEMA)
    _migrate_plaintext(c)
    _chmod_db()
    return c


async def fetch_cimd(url: str, transport=None) -> dict:
    """CIMD 문서 읽기: https 공인 주소만, 리다이렉트 없음, 스트리밍으로 20KB 상한."""
    import asyncio
    import json

    import httpx

    from . import urlguard

    await asyncio.to_thread(urlguard.check_url, url, ("https",))
    async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=transport) as c:
        async with c.stream("GET", url, headers={"Accept": "application/json"}) as r:
            if r.status_code != 200:
                raise ValueError(f"CIMD 응답 오류: HTTP {r.status_code}")
            data = await urlguard.read_capped(r, 20 * 1024)
    return json.loads(data)


class Provider:
    def __init__(self) -> None:
        self.pending: dict[str, dict] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.limiter = LoginLimiter(limit=10, window=600.0)
        self.fails = self.limiter  # 하위 호환 별칭 (clear() 로 초기화 가능)
        self.cimd_cache: dict[str, tuple[float, OAuthClientInformationFull]] = {}
        self._last_cleanup = 0.0

    # ---- 만료 정리 ----
    def cleanup(self, now: float | None = None) -> dict[str, int]:
        """만료된 인메모리 세션(pending/codes/cimd_cache)과 DB 토큰을 정리한다."""
        now = time.time() if now is None else now
        counts = {"pending": 0, "codes": 0, "cimd_cache": 0, "tokens": 0, "used_refresh": 0}
        for k in [k for k, v in self.pending.items() if now - v.get("ts", 0) > PENDING_TTL]:
            self.pending.pop(k, None)
            counts["pending"] += 1
        for k in [k for k, v in self.codes.items() if v.expires_at < now]:
            self.codes.pop(k, None)
            counts["codes"] += 1
        for k in [k for k, v in self.cimd_cache.items() if now - v[0] >= CIMD_TTL]:
            self.cimd_cache.pop(k, None)
            counts["cimd_cache"] += 1
        # 로그인 실패 기록도 만료분을 비우게 한다 (제한기 내부 정리 유도)
        try:
            self.limiter.is_blocked("", "")
        except Exception:  # noqa: BLE001
            pass
        c = _c()
        counts["tokens"] = c.execute(
            "DELETE FROM oauth_tokens WHERE expires_at IS NOT NULL AND expires_at < ?", (now,)
        ).rowcount
        counts["used_refresh"] = c.execute(
            "DELETE FROM oauth_used_refresh WHERE expires_at IS NOT NULL AND expires_at < ?", (now,)
        ).rowcount
        self._last_cleanup = now
        return counts

    def _maybe_cleanup(self) -> None:
        """요청 경로에서 주기적으로만 정리 (CLEANUP_INTERVAL 간격)."""
        if time.time() - self._last_cleanup >= CLEANUP_INTERVAL:
            try:
                self.cleanup()
            except Exception as e:  # noqa: BLE001 - 정리는 실패해도 요청을 막지 않음
                log.warning("OAuth 세션 정리 실패: %s", e)

    # ---- 클라이언트 등록 ----
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        self._maybe_cleanup()
        from .config import settings

        if client_id == f"{settings.public_url}/songi-client.json":
            return OAuthClientInformationFull(
                client_id=client_id, client_name="Songi (Muse)",
                redirect_uris=["https://agent.meta.ai/api/hatch/oauth/callback"],
                token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"])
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
        self._maybe_cleanup()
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
        self._maybe_cleanup()
        c = self.codes.get(authorization_code)
        if not c or c.client_id != client.client_id or c.expires_at < time.time():
            return None
        return c

    def _issue(self, client_id: str, subject: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        now = int(time.time())
        c = _c()
        sc = " ".join(scopes)
        # DB에는 해시만 (pair 도 상대 토큰의 해시)
        c.execute(
            "INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?,?)",
            (statefile.token_hash(access), "access", client_id, subject, sc, resource,
             now + ACCESS_TTL, statefile.token_hash(refresh)),
        )
        c.execute(
            "INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?,?)",
            (statefile.token_hash(refresh), "refresh", client_id, subject, sc, resource,
             now + REFRESH_TTL, statefile.token_hash(access)),
        )
        c.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (now,))
        c.execute("DELETE FROM oauth_used_refresh WHERE expires_at IS NOT NULL AND expires_at < ?", (now,))
        self._maybe_cleanup()
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=sc or None)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "이미 사용한 코드예요.")
        return self._issue(client.client_id, authorization_code.subject or "", authorization_code.scopes,
                           authorization_code.resource)

    # ---- 리프레시 ----
    def _check_refresh_reuse(self, c, digest: str) -> bool:
        """이미 교환된 refresh 토큰이 다시 오면 재사용(탈취 의심)으로 보고
        그 사용자의 토큰을 전부 폐기한다. 재사용이면 True."""
        used = c.execute("SELECT subject FROM oauth_used_refresh WHERE token_hash=?", (digest,)).fetchone()
        if not used:
            return False
        log.warning("사용된 refresh 토큰 재사용 감지: %s 의 토큰 전부 폐기", used["subject"])
        c.execute("DELETE FROM oauth_tokens WHERE subject=?", (used["subject"],))
        return True

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        self._maybe_cleanup()
        digest = statefile.token_hash(refresh_token)
        c = _c()
        row = c.execute(
            "SELECT * FROM oauth_tokens WHERE token=? AND kind='refresh' AND client_id=?", (digest, client.client_id)
        ).fetchone()
        if not row:
            self._check_refresh_reuse(c, digest)
            return None
        if row["expires_at"] and row["expires_at"] < time.time():
            return None
        if not users.get(row["subject"]):
            return None  # 삭제된 사용자
        # token 에는 평문을 돌려준다 (DB 해시를 그대로 주면 교환 때 다시 해시돼 어긋남)
        return RefreshToken(token=refresh_token, client_id=row["client_id"], scopes=row["scopes"].split(),
                            expires_at=row["expires_at"], resource=row["resource"], subject=row["subject"])

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        c = _c()
        digest = statefile.token_hash(refresh_token.token)
        row = c.execute("SELECT * FROM oauth_tokens WHERE token=? AND kind='refresh'", (digest,)).fetchone()
        if not row:
            self._check_refresh_reuse(c, digest)
            raise TokenError("invalid_grant", "만료된 토큰이에요.")
        if row["client_id"] != client.client_id:
            raise TokenError("invalid_grant", "다른 클라이언트에 발급된 토큰이에요.")
        # 재사용 탐지용으로 사용 기록을 원래 만료까지 보관
        c.execute(
            "INSERT OR REPLACE INTO oauth_used_refresh(token_hash, subject, client_id, used_at, expires_at)"
            " VALUES (?,?,?,?,?)",
            (digest, row["subject"], row["client_id"], time.time(),
             row["expires_at"] or int(time.time()) + REFRESH_TTL),
        )
        c.execute("DELETE FROM oauth_tokens WHERE token IN (?, ?)", (digest, row["pair"] or ""))
        return self._issue(client.client_id, refresh_token.subject or "", scopes or refresh_token.scopes,
                           refresh_token.resource)

    # ---- 요청마다 토큰 확인 ----
    async def load_access_token(self, token: str) -> AccessToken | None:
        self._maybe_cleanup()
        # 1) 예전 방식: 주인 비밀키 / 사용자별 비밀키
        u = users.by_token(token)
        if u:
            return AccessToken(token=token, client_id="static", scopes=[], subject=u.name)
        # 2) OAuth 로그인 토큰 (DB에는 해시만 있음)
        row = _c().execute("SELECT * FROM oauth_tokens WHERE token=? AND kind='access'",
                           (statefile.token_hash(token),)).fetchone()
        if not row or (row["expires_at"] and row["expires_at"] < time.time()):
            return None
        if not users.get(row["subject"]):
            return None
        return AccessToken(token=token, client_id=row["client_id"], scopes=row["scopes"].split(),
                           expires_at=row["expires_at"], resource=row["resource"], subject=row["subject"])

    async def revoke_token(self, token) -> None:
        t = getattr(token, "token", token)
        c = _c()
        # 평문으로 오면 해시로, 이미 해시인 값으로 오면 그대로 찾는다
        digest = statefile.token_hash(t)
        row = c.execute("SELECT token, pair FROM oauth_tokens WHERE token IN (?, ?)", (digest, t)).fetchone()
        if row:
            c.execute("DELETE FROM oauth_tokens WHERE token IN (?, ?)", (row["token"], row["pair"] or ""))

    def logout_user(self, name: str) -> None:
        _c().execute("DELETE FROM oauth_tokens WHERE subject=?", (name,))

    # ---- 로그인 실패 제한 (IP·계정 기준, app/ratelimit.py) ----
    def too_many(self, ip: str, account: str = "") -> bool:
        return self.limiter.is_blocked(ip, account)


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
    ip = client_ip(request)
    if rid not in provider.pending:
        return HTMLResponse(GONE, status_code=400)
    if provider.too_many(ip, username):
        return _page(rid, "로그인 실패가 너무 많아요. 잠시 뒤에 다시 해 주세요.", username)
    try:
        u = users.login(username, password)
    except statefile.StateCorruptError:
        log.exception("로그인 중 상태 파일 읽기 실패")
        return _page(rid, "서버 데이터 파일을 읽을 수 없어요. 관리자에게 알려 주세요.", username)
    if not u:
        provider.limiter.record_failure(ip, username)
        return _page(rid, "아이디 또는 비밀번호가 맞지 않아요.", username)
    provider.limiter.record_success(ip, username)
    return RedirectResponse(provider.finish_login(rid, u), status_code=302)
