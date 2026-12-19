"""관리 HTTP API (/api/admin/...): 피클 미니앱 대시보드에서 부르는 엔드포인트.

- GET  /api/admin/status : 서버·NAS·도커 요약, 연동 키 활성 여부(비밀 값은 마지막 4자리만)
- GET  /api/admin/config : 현재 설정(마스킹)
- POST /api/admin/config : 런타임 설정·API 키 저장 (DATA_DIR/runtime_config.json, 즉시 반영)
- POST /api/admin/test   : Gemini·OpenRouter·Naver·DataLab·Kakao·DSM·도커·Tavily 연결 테스트

인증: Authorization: Bearer <ADMIN_API_TOKEN>. ADMIN_API_TOKEN 이 비어 있으면 503 으로 꺼진다.
CORS: ADMIN_CORS_ORIGINS (기본 "*", 쉼표로 허용 Origin 지정 가능).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import logging
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import datalab, daum, dsm, gemini, naver, openrouter, runtime_config, tavily
from .config import settings

log = logging.getLogger(__name__)

VERSION = "0.3.0"
STARTED_AT = time.time()


# ---- 응답·인증·CORS -----------------------------------------------------------


def _iso(ts: float | None = None) -> str:
    d = dt.datetime.fromtimestamp(ts if ts is not None else time.time(), tz=dt.timezone.utc)
    return d.astimezone().isoformat(timespec="seconds")


def _cors_headers(origin: str | None) -> dict[str, str]:
    raw = settings.admin_cors_origins or "*"
    allowed = [o.strip() for o in raw.split(",") if o.strip()]
    if "*" in allowed:
        allow = "*"
    elif origin and origin in allowed:
        allow = origin
    else:
        allow = ""
    if not allow:
        return {}
    return {
        "Access-Control-Allow-Origin": allow,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin",
    }


def _json(payload: dict[str, Any], status: int, request: Request | None = None) -> JSONResponse:
    origin = request.headers.get("origin") if request is not None else None
    return JSONResponse(payload, status_code=status, headers=_cors_headers(origin))


def _preflight(request: Request) -> Response:
    return Response(status_code=204, headers=_cors_headers(request.headers.get("origin")))


def admin_token() -> str:
    return (settings.admin_api_token or "").strip()


def _check_auth(request: Request) -> tuple[bool, Response | None]:
    token = admin_token()
    if not token:
        return False, _json(
            {
                "ok": False,
                "error": "disabled",
                "message": "ADMIN_API_TOKEN 이 설정되지 않아 관리 API가 꺼져 있어요. .env 에 ADMIN_API_TOKEN 을 넣고 컨테이너를 다시 시작하세요.",
            },
            503,
            request,
        )
    header = request.headers.get("authorization", "")
    given = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not given or not hmac.compare_digest(given.encode(), token.encode()):
        resp = _json(
            {"ok": False, "error": "unauthorized", "message": "Authorization: Bearer <ADMIN_API_TOKEN> 헤더가 필요해요."},
            401,
            request,
        )
        resp.headers["WWW-Authenticate"] = "Bearer"
        return False, resp
    return True, None


# ---- GET /api/admin/status ----------------------------------------------------


async def _with_timeout(coro, timeout: float = 10.0):
    return await asyncio.wait_for(coro, timeout)


async def build_status(include_nas: bool = True) -> dict[str, Any]:
    now = time.time()
    out: dict[str, Any] = {
        "ok": True,
        "server": {
            "name": "naver-research",
            "version": VERSION,
            "time": _iso(now),
            "uptime_sec": int(now - STARTED_AT),
            "host": settings.host,
            "port": settings.port,
            "transport": settings.transport,
            "public_url": settings.public_url,
            "admin_token_configured": bool(admin_token()),
        },
        "integrations": runtime_config.services(),
        "config": runtime_config.describe(),
        "nas": {"configured": dsm.configured(), "reachable": False, "system": None, "error": None},
        "docker": {
            "configured": dsm.configured(),
            "reachable": False,
            "containers": [],
            "counts": {"total": 0, "running": 0, "stopped": 0},
            "projects": [],
            "error": None,
        },
    }
    if not include_nas or not dsm.configured():
        if not dsm.configured():
            msg = "DSM_URL / DSM_USER / DSM_PASSWORD 미설정"
            out["nas"]["error"] = msg
            out["docker"]["error"] = msg
        return out

    st_res, dock_res = await asyncio.gather(
        _with_timeout(dsm.status()), _with_timeout(dsm.containers()), return_exceptions=True
    )
    if isinstance(st_res, BaseException):
        out["nas"]["error"] = str(st_res)
    else:
        out["nas"].update(reachable=True, system=dsm.summarize(st_res))
    if isinstance(dock_res, BaseException):
        out["docker"]["error"] = (
            dsm.explain_docker_error(dock_res) if isinstance(dock_res, dsm.DsmError) else str(dock_res)
        )
    else:
        cons = dock_res
        out["docker"].update(
            reachable=True,
            containers=cons,
            counts={
                "total": len(cons),
                "running": sum(1 for c in cons if c.get("running")),
                "stopped": sum(1 for c in cons if not c.get("running")),
            },
        )
        try:
            out["docker"]["projects"] = await _with_timeout(dsm.projects(), 5)
        except BaseException as e:  # noqa: BLE001
            out["docker"]["projects_error"] = str(e)
    return out


async def status_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    include_nas = request.query_params.get("nas", "1").lower() not in ("0", "false", "no")
    return _json(await build_status(include_nas=include_nas), 200, request)


# ---- /api/admin/config --------------------------------------------------------


async def config_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    if request.method == "GET":
        return _json({"ok": True, "config": runtime_config.describe()}, 200, request)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "bad_request", "message": "JSON 본문이 필요해요."}, 400, request)
    if isinstance(body, dict) and isinstance(body.get("values"), dict):
        body = body["values"]
    if not isinstance(body, dict) or not body:
        return _json(
            {"ok": False, "error": "bad_request", "message": "바꿀 설정을 {\"gemini_api_key\": \"...\"} 처럼 보내 주세요."},
            400,
            request,
        )
    try:
        keys = [runtime_config.normalize_key(k) for k in body]
        runtime_config.apply(body)
    except ValueError as e:
        return _json({"ok": False, "error": "bad_request", "message": str(e)}, 400, request)
    except OSError as e:
        return _json({"ok": False, "error": "storage_error", "message": f"설정을 저장하지 못했어요: {e}"}, 500, request)
    return _json(
        {"ok": True, "updated": keys, "restart_required": False, "config": runtime_config.describe()},
        200,
        request,
    )


# ---- POST /api/admin/test -----------------------------------------------------


async def _test_gemini() -> str:
    return await gemini.ping()


async def _test_openrouter() -> str:
    return await openrouter.ping()


async def _test_naver_search() -> str:
    if not settings.has_naver_api:
        raise RuntimeError("네이버 검색 API 키가 없어요.")
    items = await naver.search_api("blog", "테스트", 1)
    return f"블로그 검색 API 정상 ({len(items)}건)"


async def _test_datalab() -> str:
    return await datalab.ping()


async def _test_kakao() -> str:
    ps = await daum.places("서울역", 1)
    return f"카카오 장소 검색 정상 ({len(ps)}건)"


async def _test_dsm() -> str:
    d = await dsm.status()
    sm = dsm.summarize(d)
    return f"DSM 연결 정상 ({sm['model'] or 'NAS'} · DSM {sm['firmware'] or '?'})"


async def _test_docker() -> str:
    cons = await dsm.containers()
    return f"Container Manager 정상 (컨테이너 {len(cons)}개)"


async def _test_tavily() -> str:
    items = await tavily.search("네이버 블로그 후기", 1)
    return f"Tavily 검색 정상 ({len(items)}건)"


# service 이름 → (표시 이름, 설정 여부 함수, 테스트 함수)
TESTERS: dict[str, tuple[str, Any, Any]] = {
    "gemini": ("Google Gemini", gemini.configured, _test_gemini),
    "openrouter": ("OpenRouter", openrouter.configured, _test_openrouter),
    "naver_search": ("네이버 검색", lambda: settings.has_naver_api, _test_naver_search),
    "naver_datalab": ("네이버 데이터랩(쇼핑인사이트)", datalab.configured, _test_datalab),
    "kakao": ("카카오(다음·지도)", daum.configured, _test_kakao),
    "dsm": ("시놀로지 DSM", dsm.configured, _test_dsm),
    "docker": ("Container Manager(도커)", dsm.configured, _test_docker),
    "tavily": ("Tavily 웹 검색", tavily.configured, _test_tavily),
}


async def _one_test(name: str) -> dict[str, Any]:
    label, is_conf, fn = TESTERS[name]
    if not is_conf():
        return {"service": name, "label": label, "configured": False, "ok": False, "skipped": True,
                "message": "키·설정이 없어 건너뜀", "ms": 0}
    t0 = time.monotonic()
    try:
        msg = await asyncio.wait_for(fn(), 20)
        ok = True
    except dsm.DsmError as e:
        ok = False
        msg = dsm.explain_docker_error(e) if name == "docker" else str(e)
    except Exception as e:  # noqa: BLE001
        ok = False
        msg = str(e) or type(e).__name__
    return {"service": name, "label": label, "configured": True, "ok": ok, "skipped": False,
            "message": msg, "ms": int((time.monotonic() - t0) * 1000)}


async def test_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    body: Any = {}
    raw = await request.body()
    if raw.strip():
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _json({"ok": False, "error": "bad_request", "message": "JSON 본문이 올바르지 않아요."}, 400, request)
    wanted = body.get("services") if isinstance(body, dict) else None
    if wanted is None:
        names = list(TESTERS)
    else:
        if isinstance(wanted, str):
            wanted = [wanted]
        if not isinstance(wanted, list):
            return _json({"ok": False, "error": "bad_request", "message": "services 는 이름 목록이어야 해요."}, 400, request)
        names = [str(n).strip().lower() for n in wanted if str(n).strip()]
        unknown = [n for n in names if n not in TESTERS]
        if unknown:
            return _json(
                {"ok": False, "error": "bad_request",
                 "message": f"모르는 서비스: {', '.join(unknown)} (가능: {', '.join(TESTERS)})"},
                400,
                request,
            )
    results = list(await asyncio.gather(*(_one_test(n) for n in names)))
    return _json(
        {
            "ok": True,
            "tested_at": _iso(),
            "all_ok": all(r["ok"] for r in results if not r["skipped"]),
            "results": results,
        },
        200,
        request,
    )


# ---- 라우트 등록 ---------------------------------------------------------------


def register(mcp) -> None:
    mcp.custom_route("/api/admin/status", methods=["GET", "OPTIONS"])(status_endpoint)
    mcp.custom_route("/api/admin/config", methods=["GET", "POST", "OPTIONS"])(config_endpoint)
    mcp.custom_route("/api/admin/test", methods=["POST", "OPTIONS"])(test_endpoint)
