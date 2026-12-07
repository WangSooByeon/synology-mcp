"""MCP 서버 진입점."""

from __future__ import annotations

import hmac
import logging
from typing import Literal

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.mcpserver import MCPServer

from . import extract, naver, websearch
from . import research as rs
from .config import settings
from .text import truncate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("naver-mcp")

mcp = MCPServer(
    name="naver-research",
    title="네이버·웹 리서치",
    version="0.1.0",
    instructions=(
        "한국어 상품/정보 리서치용 도구입니다. 제품 추천·비교·후기 질문에는 research(mode='product')를, "
        "일반 정보 질문에는 research(mode='general')를 먼저 쓰세요. 결과의 [번호]로 출처를 달고, "
        "협찬 표시 글은 신뢰도를 낮게 보세요. 특정 글을 더 자세히 보려면 read_page를 쓰세요."
    ),
)


@mcp.tool()
async def research(
    query: str,
    mode: Literal["general", "product"] = "general",
    max_sources: int = 8,
    include_sponsored: bool = False,
) -> str:
    """네이버 블로그·웹·쇼핑을 함께 검색하고 상위 글 본문까지 읽어, 협찬글과 중복을 걸러낸 근거 자료를 돌려줍니다.

    제품 추천/비교/후기 질문이면 mode='product' (쇼핑 최저가, 카페 글 포함).
    결과에는 출처 번호, 링크, 협찬 여부, 본문 발췌가 들어 있으니 이를 근거로 정리해서 답하세요.

    Args:
        query: 검색어 (예: "로봇청소기 물걸레 추천 2026")
        mode: general(일반 정보) 또는 product(상품 비교)
        max_sources: 본문까지 읽을 글 수 (3~12)
        include_sponsored: True면 협찬 표기 글도 포함
    """
    max_sources = max(3, min(max_sources, 12))
    r = await rs.gather(query, mode, max_sources, include_sponsored)
    return rs.to_markdown(r)


@mcp.tool()
async def naver_search(
    query: str,
    kind: Literal["blog", "shop", "web", "news", "cafe", "kin"] = "blog",
    count: int = 10,
    sort: Literal["sim", "date", "asc", "dsc"] = "sim",
) -> str:
    """네이버 검색 결과 목록(제목·링크·요약)을 가져옵니다. 본문은 읽지 않습니다.

    Args:
        query: 검색어
        kind: blog(블로그), shop(쇼핑), web(웹문서), news(뉴스), cafe(카페), kin(지식iN)
        count: 결과 수 (최대 50)
        sort: sim(정확도), date(최신순). 쇼핑은 asc(낮은 가격순), dsc(높은 가격순)도 가능
    """
    items = await naver.search(kind, query, max(1, min(count, 50)), sort)
    if not items:
        return f"'{query}' 네이버 {kind} 검색 결과가 없어요."
    lines = [f"# 네이버 {kind} 검색: {query}", ""]
    for i, it in enumerate(items, 1):
        extra = ""
        if kind == "shop":
            price = f"{it['price']:,}원" if it.get("price") else "-"
            extra = f" | {price} | {it.get('mall', '')}"
        elif it.get("date") or it.get("author"):
            extra = " | " + " · ".join(x for x in (it.get("author"), it.get("date")) if x)
        lines.append(f"{i}. [{it['title']}]({it['url']}){extra}")
        if it.get("snippet"):
            lines.append(f"   {truncate(it['snippet'], 200)}")
    return "\n".join(lines)


@mcp.tool()
async def web_search(query: str, count: int = 10) -> str:
    """일반 웹 검색(DuckDuckGo) 결과 목록을 가져옵니다. 해외 사이트나 공식 홈페이지를 찾을 때 쓰세요.

    Args:
        query: 검색어
        count: 결과 수 (최대 30)
    """
    items = await websearch.search(query, max(1, min(count, 30)))
    if not items:
        return f"'{query}' 웹 검색 결과가 없어요."
    lines = [f"# 웹 검색: {query}", ""]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. [{it['title']}]({it['url']})")
        if it.get("snippet"):
            lines.append(f"   {truncate(it['snippet'], 200)}")
    return "\n".join(lines)


@mcp.tool()
async def read_page(url: str, max_chars: int = 8000, use_browser: bool = False) -> str:
    """웹 페이지(네이버 블로그 포함)를 열어 광고·메뉴를 뺀 본문만 가져옵니다. 협찬 표기도 알려줍니다.

    Args:
        url: 읽을 페이지 주소
        max_chars: 최대 글자 수 (최대 30000)
        use_browser: True면 처음부터 헤드리스 브라우저로 엽니다 (자바스크립트로 그리는 페이지용)
    """
    if not url.startswith(("http://", "https://")):
        return "http:// 또는 https:// 로 시작하는 주소를 주세요."
    p = await extract.read(url, use_browser=True if use_browser else None, max_chars=max(500, min(max_chars, 30000)))
    head = [f"# {p['title'] or url}", p["url"]]
    if p["date"]:
        head.append(f"작성일: {p['date']}")
    if p["sponsored"]:
        head.append(f"⚠️ 협찬/광고 표기 있음: {', '.join(p['signals'])}")
    elif p["genuine_signals"]:
        head.append(f"✅ {', '.join(p['genuine_signals'])}")
    body = p["text"] or "(본문을 찾지 못했어요. use_browser=True로 다시 시도해 보세요.)"
    if p["truncated"]:
        body += f"\n\n…(전체 {p['length']:,}자 중 일부)"
    return "\n".join(head) + "\n\n" + body


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request):
    return JSONResponse({"ok": True, "naver_api": settings.has_naver_api})


class SecretPathAuth:
    """/mcp/<비밀키> 경로 또는 Authorization: Bearer <비밀키> 헤더로만 /mcp 접속을 허용."""

    def __init__(self, app: ASGIApp, token: str, mcp_path: str = "/mcp") -> None:
        self.app = app
        self.token = token
        self.mcp_path = mcp_path

    def _ok(self, candidate: str) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate.encode(), self.token.encode())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.token:
            return await self.app(scope, receive, send)
        path: str = scope["path"].rstrip("/") or "/"
        if path == "/health":
            return await self.app(scope, receive, send)
        prefix = self.mcp_path + "/"
        if path.startswith(prefix) and self._ok(path[len(prefix):]):
            scope = dict(scope, path=self.mcp_path, raw_path=self.mcp_path.encode())
            return await self.app(scope, receive, send)
        if path == self.mcp_path:
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
            if auth.lower().startswith("bearer ") and self._ok(auth[7:].strip()):
                return await self.app(scope, receive, send)
        # 401이면 클라이언트가 OAuth를 시도하므로, 주소가 틀리면 404로 답한다
        return await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)


def build_app():
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host=settings.host,
    )
    if not settings.auth_token:
        log.warning("MCP_AUTH_TOKEN이 비어 있어요! 외부에 공개하기 전에 꼭 설정하세요.")
    return SecretPathAuth(app, settings.auth_token)


def main() -> None:
    if settings.transport == "stdio":
        mcp.run("stdio")
        return
    import uvicorn

    log.info("MCP 서버 시작: http://%s:%s/mcp/<MCP_AUTH_TOKEN>", settings.host, settings.port)
    uvicorn.run(build_app(), host=settings.host, port=settings.port, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
