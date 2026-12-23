"""A2A(Agent2Agent) 1단계: 에이전트끼리 작업 위임 창구.

- GET  /.well-known/agent-card.json : 이 서버가 할 수 있는 일 소개 (비밀 없음)
- POST /a2a : JSON-RPC SendMessage / GetTask / CancelTask

인증: Bearer 토큰을 oauth.provider.load_access_token 으로 검증한다
(정적 비밀키와 OAuth 토큰 모두 처리). 토큰이 없거나 틀리면 401 — 무인증으로 열지 않는다.
실행: 기존 agent.chat(free_first=True, surface="a2a") 재사용. 작업은 SQLite a2a_tasks 에 남는다.
규격은 A2A 0.3.0 으로 통일한다 (상태값·kind·parts·오류코드). SendMessage 등 v1 메서드명은
호환용 별칭으로만 받는다. A2A surface 에서는 쓰기 도구를 차단한다 (읽기·검색만 자동 실행).
승인 흐름(input-required)은 2단계에서 다룬다.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

from starlette.requests import Request
from starlette.responses import JSONResponse

from . import db, users
from .config import settings

log = logging.getLogger(__name__)

STATES = ("submitted", "working", "input-required", "completed", "failed", "canceled")
_TERMINAL = ("completed", "failed", "canceled")
_MAX_TEXT = 20000
_sem = asyncio.Semaphore(2)  # 무료 AI 한도 보호: 동시 실행 제한
_running: dict[str, asyncio.Task] = {}


def _ensure_table() -> None:
    db.conn().execute(
        """
        CREATE TABLE IF NOT EXISTS a2a_tasks (
            id TEXT PRIMARY KEY,
            requester TEXT NOT NULL,
            assignee TEXT NOT NULL DEFAULT 'nas-ai',
            state TEXT NOT NULL DEFAULT 'submitted',
            input TEXT NOT NULL DEFAULT '',
            result TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL,
            updated REAL NOT NULL
        )
        """
    )


def create_task(requester: str, text: str, assignee: str = "nas-ai") -> dict:
    _ensure_table()
    now = time.time()
    tid = uuid.uuid4().hex
    with db.write_tx() as c:
        c.execute(
            "INSERT INTO a2a_tasks(id, requester, assignee, state, input, created, updated)"
            " VALUES (?,?,?,'submitted',?,?,?)",
            (tid, requester, assignee or "nas-ai", text[:_MAX_TEXT], now, now),
        )
    return get_task(tid)  # type: ignore[return-value]


def get_task(tid: str) -> dict | None:
    _ensure_table()
    row = db.conn().execute("SELECT * FROM a2a_tasks WHERE id=?", (tid,)).fetchone()
    return dict(row) if row else None


def _transition(tid: str, from_states: tuple[str, ...], state: str,
                result: str = "", error: str = "") -> bool:
    """조건부 상태 전이. 이미 다른 상태면 False (취소/완료 경합 방지)."""
    marks = ",".join("?" for _ in from_states)
    with db.write_tx() as c:
        cur = c.execute(
            f"UPDATE a2a_tasks SET state=?, result=?, error=?, updated=?"
            f" WHERE id=? AND state IN ({marks})",
            (state, result[:_MAX_TEXT], error[:2000], time.time(), tid, *from_states),
        )
        return cur.rowcount > 0


def cancel_task(tid: str) -> tuple[dict | None, bool]:
    """(작업, 취소 가능 여부). 종료된 작업은 취소 불가. 실행 중이면 실제 Task도 멈춘다."""
    task = get_task(tid)
    if not task:
        return None, False
    if task["state"] in _TERMINAL:
        return task, False
    if not _transition(tid, ("submitted", "working", "input-required"), "canceled"):
        return get_task(tid), False  # 그 사이 종료됨
    running = _running.get(tid)
    if running is not None and not running.done():
        running.cancel()
    return get_task(tid), True


async def run_task(tid: str) -> None:
    """작업을 실제로 실행한다. 취소됐으면 결과를 덮어쓰지 않는다."""
    async with _sem:
        task = get_task(tid)
        if not task:
            return
        if not _transition(tid, ("submitted",), "working"):
            return  # 취소됐거나 이미 실행/종료됨
        user = users.get(task["requester"])
        if user is None:
            # 삭제/비활성/미존재 requester를 주인 권한으로 실행하지 않는다 (fail-closed)
            _transition(tid, ("working",), "failed", error="unknown requester")
            db.audit(task["requester"], "a2a_task", ok=False, detail=tid)
            return
        try:
            from . import agent

            res = await agent.chat(user, [], task["input"], free_first=True, surface="a2a")
        except asyncio.CancelledError:
            _transition(tid, ("working",), "canceled")
            db.audit(task["requester"], "a2a_task", ok=False, detail=tid)
            raise
        except Exception as e:  # noqa: BLE001 - 실패도 작업 상태로 남긴다
            log.warning("A2A 작업 실패(%s): %s", tid, e)
            _transition(tid, ("working",), "failed", error=f"{type(e).__name__}: {e}")
            db.audit(task["requester"], "a2a_task", ok=False, detail=tid)
            return
        _transition(tid, ("working",), "completed", result=res.reply)
        db.audit(task["requester"], "a2a_task", ok=True, detail=tid)


def _spawn(tid: str) -> None:
    t = asyncio.create_task(run_task(tid))
    _running[tid] = t
    t.add_done_callback(lambda _t, _tid=tid: _running.pop(_tid, None))


def task_view(task: dict) -> dict:
    """A2A Task 모양으로 변환."""
    view: dict = {
        "id": task["id"],
        "kind": "task",
        "status": {"state": task["state"]},
        "metadata": {"requester": task["requester"], "assignee": task["assignee"],
                     "created": task["created"], "updated": task["updated"]},
    }
    if task.get("result"):
        view["artifacts"] = [{"artifactId": f"{task['id']}-result", "name": "result",
                              "parts": [{"kind": "text", "text": task["result"]}]}]
    if task.get("error"):
        view["status"]["message"] = {"kind": "message", "role": "agent",
                                     "parts": [{"kind": "text", "text": task["error"]}]}
    return view


def agent_card() -> dict:
    base = settings.public_url
    return {
        "name": "family-ai (synology-mcp)",
        "description": "왕수님 NAS의 가족 AI 허브. 네이버·웹 리서치, 쇼핑 가격 추적, NAS 파일·사진, 브리핑을 무료 AI로 처리합니다.",
        "url": f"{base}/a2a" if base else "/a2a",
        "version": "1.0.0",
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
        "security": [{"bearer": []}],
        "skills": [
            {"id": "research", "name": "리서치", "description": "네이버·웹 검색과 요약",
             "tags": ["search", "research"]},
            {"id": "shopping", "name": "쇼핑", "description": "최저가 검색과 가격 추적",
             "tags": ["shopping", "price"]},
            {"id": "nas-files", "name": "NAS 파일·사진", "description": "NAS 문서·사진 검색과 정리",
             "tags": ["nas", "files", "photo"]},
            {"id": "briefing", "name": "브리핑", "description": "뉴스·날씨·일정 브리핑",
             "tags": ["briefing"]},
        ],
    }


async def agent_card_route(_: Request) -> JSONResponse:
    return JSONResponse(agent_card())


def _extract_text(params: dict) -> str:
    msg = params.get("message") or {}
    if isinstance(msg, str):
        return msg
    if not isinstance(msg, dict):
        return str(params.get("text") or "")
    if msg.get("text"):
        return str(msg["text"])
    parts = msg.get("parts") or params.get("parts") or []
    texts = [str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text")]
    if texts:
        return "\n".join(texts)
    return str(params.get("text") or "")


def _rpc_error(rid, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid,
                         "error": {"code": code, "message": message}}, status_code=status)


async def a2a_route(request: Request) -> JSONResponse:
    # 인증 먼저: 토큰 없거나 틀리면 무조건 401 (fail-open 금지)
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    access = None
    if token:
        from .oauth import provider

        access = await provider.load_access_token(token)
    if not access or not access.subject:
        return _rpc_error(None, -32000, "unauthorized", status=401)
    requester = access.subject
    if users.get(requester) is None:
        return _rpc_error(None, -32000, "unauthorized", status=401)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _rpc_error(None, -32700, "parse error", status=400)
    if not isinstance(body, dict):
        return _rpc_error(None, -32600, "invalid request", status=400)
    rid = body.get("id")
    if not isinstance(body.get("method"), str) or not body.get("method"):
        return _rpc_error(rid, -32600, "invalid request", status=400)
    method = body["method"]
    params = body.get("params") or {}
    if not isinstance(params, dict):
        return _rpc_error(rid, -32602, "invalid params")

    if method in ("SendMessage", "message/send", "tasks/send"):
        text = _extract_text(params).strip()
        if not text:
            return _rpc_error(rid, -32602, "message text is required")
        task = create_task(requester, text, str(params.get("assignee") or "nas-ai"))
        _spawn(task["id"])
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": task_view(task)})

    if method in ("GetTask", "tasks/get", "CancelTask", "tasks/cancel"):
        tid = str(params.get("id") or params.get("taskId") or "")
        task = get_task(tid) if tid else None
        # 남의 작업은 없는 것으로 취급 (주인은 전체 조회 가능)
        if not task or (task["requester"] != requester and requester != users.OWNER):
            return _rpc_error(rid, -32001, "task not found")
        if method in ("CancelTask", "tasks/cancel"):
            task, cancelable = cancel_task(tid)
            if not cancelable:
                return _rpc_error(rid, -32002, "task not cancelable")
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": task_view(task)})  # type: ignore[arg-type]

    return _rpc_error(rid, -32601, f"method not found: {method}")


def register(mcp) -> None:
    mcp.custom_route("/.well-known/agent-card.json", methods=["GET"])(agent_card_route)
    mcp.custom_route("/a2a", methods=["POST"])(a2a_route)
