"""관리 HTTP API (/api/admin/...): 피클 미니앱 대시보드에서 부르는 엔드포인트.

- GET  /api/admin/status : 서버·NAS·도커 요약, 연동 키 활성 여부(비밀 값은 마지막 4자리만)
- GET  /api/admin/config : 현재 설정(마스킹)
- POST /api/admin/config : 런타임 설정·API 키 저장 (DATA_DIR/runtime_config.json, 즉시 반영)
- POST /api/admin/test   : Gemini·OpenRouter·Naver·DataLab·Kakao·DSM·도커·Tavily 연결 테스트
- GET  /api/admin/users  : 권한 목록(PERMS)·기본 권한·저장된 사용자 목록 (token·password_hash 는 절대 안 보냄)
- POST /api/admin/users  : 사용자 생성/수정(권한·활성·비밀번호·위치 기기). 'owner' 는 만들거나 바꿀 수 없음
- DELETE /api/admin/users/{name} (또는 POST /api/admin/users/delete {"name": ...}) : 사용자 삭제. 'owner' 는 삭제 불가
- GET/POST /api/admin/a2a-tokens : A2A 전용 토큰 목록/발급(평문은 발급 응답 1회만), POST .../revoke·DELETE .../{id} 폐기
- GET  /api/admin/audit  : 감사 로그·사용량 집계 (?days=7&user=&tool=&limit=100)
- POST /api/admin/chat   : 웹/미니앱 AI 채팅. {"message": "...", "session_id": "miniapp", "reset": false}
- DELETE /api/admin/chat : 세션 대화 기록 초기화 (?session_id=... 또는 {"session_id": "..."})

인증: Authorization: Bearer <ADMIN_API_TOKEN>. ADMIN_API_TOKEN 이 비어 있으면 503 으로 꺼진다.
인증 실패는 IP 기준으로 제한한다(10분에 10번 실패하면 429).
CORS: ADMIN_CORS_ORIGINS (기본 비어 있음 = 허용 안 함, 쉼표로 허용 Origin 지정 가능).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import logging
import re
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import a2a, agent, audit, datalab, daum, db, dsm, gemini, naver, openrouter, runtime_config, tavily, users
from .config import settings
from .ratelimit import LoginLimiter, client_ip

log = logging.getLogger(__name__)

def _version() -> str:
    """APP_VERSION 환경변수 → 패키지 메타데이터 → git describe → 폴백 순."""
    import os
    import subprocess
    from importlib import metadata

    if os.environ.get("APP_VERSION"):
        return os.environ["APP_VERSION"].strip()
    for name in ("synology-mcp", "naver-mcp"):
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            pass
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always"], capture_output=True,
                             text=True, timeout=3)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "0.4.0+unknown"


VERSION = _version()
STARTED_AT = time.time()


# ---- 응답·인증·CORS -----------------------------------------------------------


def _iso(ts: float | None = None) -> str:
    d = dt.datetime.fromtimestamp(ts if ts is not None else time.time(), tz=dt.timezone.utc)
    return d.astimezone().isoformat(timespec="seconds")


def _cors_headers(origin: str | None) -> dict[str, str]:
    raw = settings.admin_cors_origins or ""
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
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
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


# 관리 API 인증 실패 제한 (IP 기준, 10분에 10번). XFF 위조로는 IP를 바꿀 수 없다.
_auth_limiter = LoginLimiter(limit=10, window=600.0)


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
    ip = client_ip(request)
    wait = _auth_limiter.retry_after(ip)
    if wait > 0:
        resp = _json(
            {"ok": False, "error": "too_many_attempts",
             "message": "인증 실패가 너무 많아요. 잠시 뒤에 다시 해 주세요.",
             "retry_after": int(wait) + 1},
            429,
            request,
        )
        resp.headers["Retry-After"] = str(int(wait) + 1)
        return False, resp
    header = request.headers.get("authorization", "")
    given = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not given or not hmac.compare_digest(given.encode(), token.encode()):
        _auth_limiter.record_failure(ip)
        resp = _json(
            {"ok": False, "error": "unauthorized", "message": "Authorization: Bearer <ADMIN_API_TOKEN> 헤더가 필요해요."},
            401,
            request,
        )
        resp.headers["WWW-Authenticate"] = "Bearer"
        return False, resp
    _auth_limiter.record_success(ip, clear_ip=True)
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


# ---- /api/admin/users ----------------------------------------------------------
#
# 가족·사용자 계정 관리. 저장은 app/users.py 의 add/update/remove/reactivate 를 그대로 쓰고,
# 응답에는 token·password_hash·ntfy_url·telegram_chat_id 를 절대 넣지 않는다.


def _public_user(u: users.User) -> dict[str, Any]:
    """대시보드에 돌려줄 안전한 사용자 정보 (비밀 값 제외)."""
    return {
        "name": u.name,
        "perms": list(u.perms),
        "active": bool(u.active),
        "created": u.created,
        "devices": list(u.devices),
        "has_password": bool(u.password_hash),
    }


def _is_owner_name(name: str) -> bool:
    return name == users.OWNER or (bool(settings.owner_id) and name == settings.owner_id)


def _logout_sessions(name: str) -> None:
    """OAuth 로그인이 켜져 있으면 그 사람의 세션 토큰을 모두 끊는다."""
    if not (settings.public_url and settings.owner_password):
        return
    try:
        from .oauth import provider

        provider.logout_user(name)
    except Exception as e:  # noqa: BLE001
        log.warning("OAuth 세션 정리 실패(%s): %s", name, e)


def _users_payload() -> dict[str, Any]:
    records = sorted(users.all_records(), key=lambda u: u.created)
    return {
        "ok": True,
        "perms": dict(users.PERMS),
        "default_perms": list(users.DEFAULT_PERMS),
        "users": [_public_user(u) for u in records],
    }


def _bad(request: Request, message: str, error: str = "bad_request", status: int = 400) -> Response:
    return _json({"ok": False, "error": error, "message": message}, status, request)


def _parse_user_body(body: Any) -> tuple[dict[str, Any] | None, str | None, str]:
    """POST /api/admin/users 본문 검사. 문제가 있으면 (None, 오류 메시지, 오류 코드)."""
    if isinstance(body, dict) and isinstance(body.get("user"), dict):
        body = body["user"]
    if not isinstance(body, dict):
        return None, "JSON 객체({...})가 필요해요.", "bad_request"
    raw_name = body.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None, "사용자 이름(name)이 필요해요.", "bad_request"
    name = raw_name.strip()
    if _is_owner_name(name):
        return None, "'owner'(주인) 계정은 여기서 만들거나 바꿀 수 없어요.", "owner_protected"

    out: dict[str, Any] = {"name": name, "password": None, "perms": None, "active": None, "devices": None}

    if "password" in body and body["password"] not in (None, ""):
        if not isinstance(body["password"], str):
            return None, "password 는 문자열이어야 해요.", "bad_request"
        if len(body["password"]) < 8:
            return None, "비밀번호는 8자 이상이어야 해요.", "bad_request"
        out["password"] = body["password"]

    if "perms" in body and body["perms"] is not None:
        raw = body["perms"]
        if not isinstance(raw, list) or any(not isinstance(p, str) for p in raw):
            return None, "perms 는 권한 이름 목록이어야 해요.", "bad_request"
        unknown = [p for p in raw if p not in users.PERMS]
        if unknown:
            return None, f"모르는 권한: {', '.join(unknown)} (가능: {', '.join(users.PERMS)})", "bad_request"
        out["perms"] = list(dict.fromkeys(raw))

    if "active" in body and body["active"] is not None:
        if not isinstance(body["active"], bool):
            return None, "active 는 true/false 여야 해요.", "bad_request"
        out["active"] = body["active"]

    if "devices" in body and body["devices"] is not None:
        raw = body["devices"]
        if not isinstance(raw, list) or any(not isinstance(d, str) for d in raw):
            return None, "devices 는 기기 이름 목록이어야 해요.", "bad_request"
        out["devices"] = [d.strip() for d in raw if d.strip()]

    return out, None, ""


def _find_record(name: str) -> users.User | None:
    for u in users.all_records():
        if u.name == name:
            return u
    return None


async def users_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    if request.method == "GET":
        return _json(_users_payload(), 200, request)

    # POST: 새 사용자 생성 또는 기존 사용자 수정
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad(request, "JSON 본문이 필요해요.")
    fields, problem, error_code = _parse_user_body(body)
    if fields is None:
        return _bad(request, problem or "입력이 올바르지 않아요.", error=error_code or "bad_request")

    name: str = fields["name"]
    password: str | None = fields["password"]
    perms: list[str] | None = fields["perms"]
    active: bool | None = fields["active"]
    devices: list[str] | None = fields["devices"]

    existing = _find_record(name)
    generated: str | None = None
    action = "updated"
    try:
        if existing is None:
            # 새 사용자: 비밀번호를 안 보내면 users.add 가 만들어 주고, 그때만 한 번 돌려준다.
            u, pw = users.add(name, perms, password=password or "")
            if not password:
                generated = pw
            if perms is not None and perms != u.perms:
                u = users.update(name, perms=perms)
            if devices is not None:
                u = users.update(name, devices=devices)
            action = "created"
            if active is False:
                users.remove(name)
                u = _find_record(name) or u
        elif not existing.active:
            # 삭제됐던 사용자: active=false 로 다시 보내면 그대로 두고, 아니면 다시 켠다 (기존 비밀번호 유지).
            if active is False:
                u = existing
                action = "unchanged"
            else:
                u = users.reactivate(name)
                if perms is not None or devices is not None or password is not None:
                    u = users.update(name, perms=perms, devices=devices, new_password=password)
                if password is not None:
                    _logout_sessions(name)
                action = "reactivated"
        else:
            u = users.update(name, perms=perms, devices=devices, new_password=password)
            if password is not None:
                _logout_sessions(name)
            if active is False:
                users.remove(name)
                _logout_sessions(name)
                u = _find_record(name) or u
                action = "deactivated"
            else:
                action = "updated"
    except ValueError as e:
        return _bad(request, str(e))
    except OSError as e:
        return _bad(request, f"사용자 정보를 저장하지 못했어요: {e}", error="storage_error", status=500)

    resp: dict[str, Any] = {"ok": True, "action": action, "user": _public_user(u)}
    if generated:
        resp["generated_password"] = generated  # 비밀번호를 안 보냈을 때만, 이 응답 한 번만
    return _json(resp, 200, request)


def _delete_user(name: str, request: Request) -> Response:
    name = (name or "").strip()
    if not name:
        return _bad(request, "사용자 이름이 필요해요.")
    if _is_owner_name(name):
        return _bad(request, "'owner'(주인) 계정은 삭제할 수 없어요.", error="owner_protected")
    if not users.remove(name):
        return _bad(request, "그 사용자가 없거나 이미 삭제됐어요.", error="not_found", status=404)
    _logout_sessions(name)
    return _json({"ok": True, "deleted": name, "user": _public_user(_find_record(name) or users.User(name=name, token="", active=False))}, 200, request)


async def user_delete_endpoint(request: Request) -> Response:
    """DELETE /api/admin/users/{name}"""
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    return _delete_user(request.path_params.get("name", ""), request)


async def user_delete_post_endpoint(request: Request) -> Response:
    """POST /api/admin/users/delete {"name": "..."} — DELETE 메서드를 못 쓰는 화면용."""
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad(request, "JSON 본문이 필요해요.")
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str) or not name.strip():
        return _bad(request, "사용자 이름(name)이 필요해요.")
    return _delete_user(name, request)


# ---- /api/admin/chat ----------------------------------------------------------
#
# 웹/미니앱 AI 채팅. app/agent.py 의 에이전트 루프(무료 모델 Gemini 우선 → OpenRouter 폴백,
# MCP 도구 자동 호출)를 그대로 쓰고, 대화 기록은 admin_chat_log 테이블에 세션별로 따로 보관한다.
# (카톡 챗봇의 kakao_chat_log 와는 테이블·키를 분리해서 섞이지 않는다.)
# 기본 권한은 주인(owner). 본문에 "user": "엄마" 를 주면 그 사용자의 권한으로 답한다.

CHAT_DEFAULT_SESSION = "miniapp"
CHAT_HISTORY_TURNS = 12      # AI에게 넘기는 최근 대화 수 (질문+답 = 2)
CHAT_HISTORY_HOURS = 12      # 이보다 오래된 대화는 새 대화로 봄
CHAT_KEEP_DAYS = 30          # 대화 기록 보관 기간
CHAT_MAX_CHARS = 4000        # 한 메시지 최대 글자 수
CHAT_TIMEOUT_SEC = 180.0     # 답을 기다리는 최대 시간
CHAT_RESET_TEXT = "🆕 새 대화를 시작할게요. 무엇을 도와드릴까요?"
_SESSION_RE = re.compile(r"^[0-9A-Za-z가-힣_.:-]{1,64}$")
_chat_busy: set[str] = set()


def _ensure_chat() -> None:
    c = db.conn()
    c.execute(
        "CREATE TABLE IF NOT EXISTS admin_chat_log (id INTEGER PRIMARY KEY, ts REAL NOT NULL,"
        " session TEXT NOT NULL, user TEXT NOT NULL DEFAULT 'owner', role TEXT NOT NULL,"
        " text TEXT NOT NULL, engine TEXT NOT NULL DEFAULT '')"
    )
    c.execute("CREATE INDEX IF NOT EXISTS admin_chat_log_session ON admin_chat_log(session, ts)")


def _session_id(raw: Any) -> str:
    """세션 이름 정리·검증. 비어 있으면 기본값(miniapp)."""
    if raw is None:
        return CHAT_DEFAULT_SESSION
    if not isinstance(raw, str):
        raise ValueError("session_id 는 문자열이어야 해요.")
    s = raw.strip()
    if not s:
        return CHAT_DEFAULT_SESSION
    if not _SESSION_RE.match(s):
        raise ValueError("session_id 는 영문·숫자·한글·_.:- 로 64자 이내여야 해요.")
    return s


def chat_log(session: str, user: str, role: str, text: str, engine: str = "") -> None:
    _ensure_chat()
    c = db.conn()
    c.execute(
        "INSERT INTO admin_chat_log(ts, session, user, role, text, engine) VALUES (?,?,?,?,?,?)",
        (time.time(), session, user, role, text[:8000], engine),
    )
    if (c.execute("SELECT COUNT(*) FROM admin_chat_log").fetchone()[0] % 50) == 0:
        c.execute("DELETE FROM admin_chat_log WHERE ts < ?", (time.time() - CHAT_KEEP_DAYS * 86400,))


def chat_history(session: str, turns: int = CHAT_HISTORY_TURNS, hours: float = CHAT_HISTORY_HOURS) -> list[dict]:
    """최근 대화(HISTORY_HOURS 안)를 AI에게 넘길 {role, content} 목록으로."""
    _ensure_chat()
    rows = db.conn().execute(
        "SELECT role, text FROM admin_chat_log WHERE session=? AND ts > ? ORDER BY id DESC LIMIT ?",
        (session, time.time() - hours * 3600, turns),
    ).fetchall()
    out = [{"role": "assistant" if r["role"] == "bot" else "user", "content": r["text"]} for r in reversed(rows)]
    while out and out[0]["role"] != "user":  # 첫 메시지는 사용자 것이어야 함
        out.pop(0)
    return out


def reset_chat(session: str) -> int:
    """세션 대화 기록을 지운다. 지운 줄 수를 돌려준다."""
    _ensure_chat()
    return db.conn().execute("DELETE FROM admin_chat_log WHERE session=?", (session,)).rowcount


def _chat_reset_payload(session: str, cleared: int) -> dict[str, Any]:
    return {
        "ok": True,
        "reply": CHAT_RESET_TEXT,
        "model": "",
        "engine": "",
        "tools_used": [],
        "elapsed_ms": 0,
        "reset": True,
        "session_id": session,
        "cleared": cleared,
    }


def _chat_error(request: Request, status: int, error: str, message: str, **extra: Any) -> Response:
    return _json({"ok": False, "error": error, "message": message, **extra}, status, request)


async def _read_json_body(request: Request) -> tuple[Any, bool]:
    """(본문, 성공 여부). 빈 본문은 ({}, True)."""
    raw = await request.body()
    if not raw.strip():
        return {}, True
    try:
        return await request.json(), True
    except Exception:  # noqa: BLE001
        return None, False


async def chat_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]

    # DELETE /api/admin/chat?session_id=...  또는 본문 {"session_id": "..."}
    if request.method == "DELETE":
        raw_sid: Any = request.query_params.get("session_id")
        if raw_sid is None:
            body, good = await _read_json_body(request)
            if not good:
                return _chat_error(request, 400, "bad_request", "JSON 본문이 올바르지 않아요.")
            raw_sid = body.get("session_id") if isinstance(body, dict) else None
        try:
            session = _session_id(raw_sid)
        except ValueError as e:
            return _chat_error(request, 400, "bad_request", str(e))
        return _json(_chat_reset_payload(session, reset_chat(session)), 200, request)

    # POST /api/admin/chat {"message": "...", "session_id": "miniapp", "reset": false}
    body, good = await _read_json_body(request)
    if not good:
        return _chat_error(request, 400, "bad_request", "JSON 본문이 올바르지 않아요.")
    if not isinstance(body, dict):
        return _chat_error(request, 400, "bad_request", '{"message": "..."} 같은 JSON 객체가 필요해요.')
    try:
        session = _session_id(body.get("session_id"))
    except ValueError as e:
        return _chat_error(request, 400, "bad_request", str(e))

    reset_flag = body.get("reset")
    if reset_flag is not None and not isinstance(reset_flag, bool):
        return _chat_error(request, 400, "bad_request", "reset 은 true/false 여야 해요.")

    raw_msg = body.get("message")
    if raw_msg is not None and not isinstance(raw_msg, str):
        return _chat_error(request, 400, "bad_request", "message 는 문자열이어야 해요.")
    message = (raw_msg or "").strip()

    # 초기화: reset=true 또는 message == "/초기화"
    if reset_flag is True or message.replace(" ", "") == "/초기화":
        return _json(_chat_reset_payload(session, reset_chat(session)), 200, request)

    if not message:
        return _chat_error(request, 400, "bad_request", 'message 가 필요해요. 예) {"message": "오늘 날씨 어때?"}')
    if len(message) > CHAT_MAX_CHARS:
        return _chat_error(request, 400, "bad_request", f"message 가 너무 길어요 (최대 {CHAT_MAX_CHARS}자).")

    # 권한: 기본은 주인, "user" 로 사람을 지정하면 그 사람의 권한으로
    raw_user = body.get("user")
    if raw_user in (None, ""):
        chat_user = users.owner()
    else:
        if not isinstance(raw_user, str):
            return _chat_error(request, 400, "bad_request", "user 는 사용자 이름 문자열이어야 해요.")
        chat_user = users.get(raw_user.strip())
        if chat_user is None:
            return _chat_error(request, 404, "unknown_user", f"'{raw_user.strip()}' 사용자가 없거나 비활성이에요.")

    if session in _chat_busy:
        return _chat_error(
            request, 409, "busy", "앞 질문에 아직 답하는 중이에요. 답이 오면 다시 보내 주세요.", session_id=session
        )

    history = chat_history(session)
    _chat_busy.add(session)
    t0 = time.monotonic()
    try:
        result = await asyncio.wait_for(agent.chat(chat_user, history, message), timeout=CHAT_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        return _chat_error(
            request, 504, "timeout", "답이 오래 걸려서 멈췄어요. 질문을 조금 좁혀서 다시 보내 주세요.",
            session_id=session, elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    except agent.AgentError as e:
        return _chat_error(
            request, 502, "agent_error", str(e), session_id=session,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    except Exception as e:  # noqa: BLE001
        log.exception("관리 채팅 답 실패")
        return _chat_error(
            request, 500, "server_error", f"답하다가 문제가 생겼어요: {type(e).__name__}",
            session_id=session, elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    finally:
        _chat_busy.discard(session)

    chat_log(session, chat_user.name, "user", message)
    chat_log(session, chat_user.name, "bot", result.reply, result.engine)
    return _json(
        {
            "ok": True,
            "reply": result.reply,
            "model": result.model,
            "engine": result.engine,
            "tools_used": result.tools_used,
            "elapsed_ms": result.elapsed_ms,
            "session_id": session,
        },
        200,
        request,
    )



async def audit_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    q = request.query_params
    def _int(name: str, default: int) -> int:
        try:
            return int(q.get(name, default))
        except (TypeError, ValueError):
            return default
    data = await asyncio.to_thread(
        audit.query, _int("days", 7), q.get("user", ""), q.get("tool", ""), _int("limit", 100))
    return _json({"ok": True, "audit": data}, 200, request)


# ---- /api/admin/a2a-tokens ----------------------------------------------------
#
# A2A 전용 토큰: 에이전트별 발급, DB에는 해시만, 평문은 발급 응답에서 한 번만.
# 관리자 인증(ADMIN_API_TOKEN) 없이는 발급·폐기할 수 없다.


async def a2a_tokens_endpoint(request: Request) -> Response:
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    if request.method == "GET":
        return _json({"ok": True, "tokens": a2a.list_tokens()}, 200, request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad(request, "JSON 본문이 필요해요.")
    if not isinstance(body, dict):
        return _bad(request, '{"name": "muse-1", "agent": "muse"} 같은 JSON 객체가 필요해요.')
    expires = body.get("expires_days")
    if expires is not None and (isinstance(expires, bool)
                                 or not isinstance(expires, (int, float))):
        return _bad(request, "expires_days 는 숫자여야 해요.")
    try:
        record, plain = a2a.issue_token(str(body.get("name") or ""),
                                        str(body.get("agent") or ""), expires)
    except ValueError as e:
        return _bad(request, str(e))
    # 평문 토큰은 이 응답 한 번만 보여준다 (다시 조회 불가)
    return _json({"ok": True, "token": plain, "record": record}, 201, request)


async def a2a_token_revoke_endpoint(request: Request) -> Response:
    """POST /api/admin/a2a-tokens/revoke {"id": ...} 또는 DELETE /api/admin/a2a-tokens/{id}"""
    if request.method == "OPTIONS":
        return _preflight(request)
    ok, err = _check_auth(request)
    if not ok:
        return err  # type: ignore[return-value]
    tid = request.path_params.get("id", "")
    if not tid:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _bad(request, "JSON 본문이 필요해요.")
        tid = str(body.get("id") or "") if isinstance(body, dict) else ""
    if not tid:
        return _bad(request, "토큰 id가 필요해요.")
    record = a2a.revoke_token(tid)
    if record is None:
        return _bad(request, "그 토큰이 없어요.", error="not_found", status=404)
    return _json({"ok": True, "revoked": record}, 200, request)


# ---- 라우트 등록 ---------------------------------------------------------------


def register(mcp) -> None:
    mcp.custom_route("/api/admin/status", methods=["GET", "OPTIONS"])(status_endpoint)
    mcp.custom_route("/api/admin/config", methods=["GET", "POST", "OPTIONS"])(config_endpoint)
    mcp.custom_route("/api/admin/test", methods=["POST", "OPTIONS"])(test_endpoint)
    mcp.custom_route("/api/admin/users", methods=["GET", "POST", "OPTIONS"])(users_endpoint)
    # '/api/admin/users/delete' 는 '/{name}' 보다 먼저 등록해야 POST 가 가려지지 않는다.
    mcp.custom_route("/api/admin/users/delete", methods=["POST", "OPTIONS"])(user_delete_post_endpoint)
    mcp.custom_route("/api/admin/users/{name}", methods=["DELETE", "OPTIONS"])(user_delete_endpoint)
    mcp.custom_route("/api/admin/chat", methods=["POST", "DELETE", "OPTIONS"])(chat_endpoint)
    mcp.custom_route("/api/admin/audit", methods=["GET", "OPTIONS"])(audit_endpoint)
    mcp.custom_route("/api/admin/a2a-tokens", methods=["GET", "POST", "OPTIONS"])(a2a_tokens_endpoint)
    mcp.custom_route("/api/admin/a2a-tokens/revoke", methods=["POST", "OPTIONS"])(a2a_token_revoke_endpoint)
    mcp.custom_route("/api/admin/a2a-tokens/{id}", methods=["DELETE", "OPTIONS"])(a2a_token_revoke_endpoint)
