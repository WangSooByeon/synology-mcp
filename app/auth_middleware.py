"""인증 앞단 미들웨어 (server.py에서 분리)."""

from __future__ import annotations

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import users
from .config import settings


class SecretPathAuth:
    """인증 앞단.

    - /mcp/<비밀키> 주소는 Authorization: Bearer <비밀키> 로 바꿔서 넘긴다 (예전 방식 지원).
    - OAuth가 켜져 있으면 나머지 확인(401 → 로그인 화면)은 MCP SDK가 한다.
    - OAuth가 꺼져 있으면 여기서 비밀키를 확인하고, 틀리면 404.
    """

    def __init__(self, app: ASGIApp, mcp_path: str = "/mcp", oauth: bool = False) -> None:
        self.app = app
        self.mcp_path = mcp_path
        self.oauth = oauth

    async def _metadata_with_cimd(self, scope: Scope, receive: Receive, send: Send) -> None:
        """인증 서버 정보에 CIMD 지원 표시를 덧붙인다 (Claude 커넥터의 기본 방식)."""
        import json as _json

        start: dict = {}
        chunks: list[bytes] = []

        async def capture(msg):
            if msg["type"] == "http.response.start":
                start.update(msg)
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        await self.app(scope, receive, capture)
        body = b"".join(chunks)
        try:
            d = _json.loads(body)
            d["client_id_metadata_document_supported"] = True
            methods = d.get("token_endpoint_auth_methods_supported") or []
            if "none" not in methods:
                d["token_endpoint_auth_methods_supported"] = methods + ["none"]
            body = _json.dumps(d).encode()
        except ValueError:
            pass
        headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
        headers.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": start.get("status", 200), "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path: str = scope["path"].rstrip("/") or "/"
        headers = list(scope.get("headers") or [])
        prefix = self.mcp_path + "/"
        if path.startswith(prefix):
            token = path[len(prefix):]
            headers = [(k, v) for k, v in headers if k != b"authorization"]
            headers.append((b"authorization", f"Bearer {token}".encode()))
            scope = dict(scope, path=self.mcp_path, raw_path=self.mcp_path.encode(), headers=headers)
            path = self.mcp_path
        if self.oauth:
            if path == "/.well-known/oauth-authorization-server":
                return await self._metadata_with_cimd(scope, receive, send)
            return await self.app(scope, receive, send)

        # ---- OAuth 꺼짐: 비밀키 방식만 ----
        if path != self.mcp_path or not settings.auth_token:
            return await self.app(scope, receive, send)
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
        user = users.by_token(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
        if not user:
            return await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
        tok = users.current.set(user)
        try:
            return await self.app(scope, receive, send)
        finally:
            users.current.reset(tok)

