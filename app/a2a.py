"""A2A(Agent2Agent) 1단계: 에이전트끼리 작업 위임 창구.

- GET  /.well-known/agent-card.json : 이 서버가 할 수 있는 일 소개 (비밀 없음)
- POST /a2a : JSON-RPC SendMessage / GetTask / CancelTask

인증: A2A 전용 토큰(관리자 발급, DB에는 SHA-256 해시만 저장) 또는 OAuth 토큰.
전용 토큰은 user 권한(읽기 전용)으로 매핑되며 주인으로 승격되지 않는다.
토큰이 없거나 틀리면 401 — 무인증으로 열지 않는다.
실행: 기존 agent.chat(free_first=True, surface="a2a") 재사용. 작업은 SQLite a2a_tasks 에 남는다.
규격은 A2A 0.3.0 으로 통일한다 (상태값·kind·parts·오류코드). SendMessage 등 v1 메서드명은
호환용 별칭으로만 받는다. A2A surface 에서는 쓰기 도구를 차단한다 (읽기·검색만 자동 실행).
승인 흐름(input-required)은 2단계에서 다룬다.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import re
import secrets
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
    c = db.conn()
    c.execute(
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
            updated REAL NOT NULL,
            token_id TEXT NOT NULL DEFAULT '',
            token_name TEXT NOT NULL DEFAULT '',
            agent TEXT NOT NULL DEFAULT '',
            status_message TEXT NOT NULL DEFAULT '',
            stage_started_at REAL,
            stage_ai_waiting_at REAL,
            stage_finished_at REAL
        )
        """
    )
    cols = {r[1] for r in c.execute("PRAGMA table_info(a2a_tasks)")}
    for col in ("token_id", "token_name", "agent", "status_message"):
        if col not in cols:
            c.execute(f"ALTER TABLE a2a_tasks ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
    for col in ("stage_started_at", "stage_ai_waiting_at", "stage_finished_at"):
        if col not in cols:
            c.execute(f"ALTER TABLE a2a_tasks ADD COLUMN {col} REAL")
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS a2a_tokens (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            agent TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            created REAL NOT NULL,
            expires_at REAL,
            revoked_at REAL,
            last_used_at REAL
        )
        """
    )
    tcols = {r[1] for r in c.execute("PRAGMA table_info(a2a_tokens)")}
    if "last_used_at" not in tcols:
        c.execute("ALTER TABLE a2a_tokens ADD COLUMN last_used_at REAL")


# ---- A2A 전용 토큰 -------------------------------------------------------------
# 평문은 발급 직후 한 번만 반환하고 DB에는 SHA-256 해시만 남긴다.
# 에이전트별(muse/claude/arari 등)로 따로 발급하고 1클릭 폐기할 수 있다.

_TOKEN_NAME = re.compile(r"^[0-9A-Za-z가-힣_.:-]{1,40}$")


def _token_hash(plain: str) -> str:
    return hashlib.sha256(plain.encode()).hexdigest()


def _public_token(row: dict) -> dict:
    """해시를 뺀 토큰 정보."""
    return {k: row.get(k) for k in
            ("id", "name", "agent", "created", "expires_at", "revoked_at", "last_used_at")}


def issue_token(name: str, agent: str, expires_days: float | None = None) -> tuple[dict, str]:
    """(공개 정보, 평문 토큰). 평문은 이 반환값으로만 한 번 볼 수 있다."""
    name, agent = (name or "").strip(), (agent or "").strip()
    if not _TOKEN_NAME.match(name) or not _TOKEN_NAME.match(agent):
        raise ValueError("토큰 이름과 에이전트는 영문·숫자·한글·_.:- 로 40자 이내여야 해요.")
    if expires_days is not None:
        if isinstance(expires_days, bool) or not isinstance(expires_days, (int, float)):
            raise ValueError("expires_days 는 숫자여야 해요.")
        if not math.isfinite(float(expires_days)) or not (0 < float(expires_days) <= 3650):
            raise ValueError("expires_days 는 0보다 크고 3650 이하여야 해요.")
    _ensure_table()
    now = time.time()
    tid = uuid.uuid4().hex[:16]
    plain = f"a2a_{secrets.token_urlsafe(32)}"
    expires_at = now + float(expires_days) * 86400 if expires_days else None
    with db.write_tx() as c:
        c.execute(
            "INSERT INTO a2a_tokens(id, name, agent, token_hash, created, expires_at)"
            " VALUES (?,?,?,?,?,?)",
            (tid, name, agent, _token_hash(plain), now, expires_at),
        )
    db.audit("admin", "a2a_token_issue", detail=f"{name}/{agent}")
    return _public_token(get_token_record(tid)), plain  # type: ignore[arg-type]


def get_token_record(tid: str) -> dict | None:
    _ensure_table()
    row = db.conn().execute("SELECT * FROM a2a_tokens WHERE id=?", (tid,)).fetchone()
    return dict(row) if row else None


def list_tokens() -> list[dict]:
    _ensure_table()
    rows = db.conn().execute("SELECT * FROM a2a_tokens ORDER BY created").fetchall()
    return [_public_token(dict(r)) for r in rows]


def revoke_token(tid: str) -> dict | None:
    """1클릭 폐기. 이미 폐기됐으면 그대로 돌려주고, 없으면 None."""
    _ensure_table()
    with db.write_tx() as c:
        cur = c.execute(
            "UPDATE a2a_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
            (time.time(), tid),
        )
        changed = cur.rowcount > 0
    row = get_token_record(tid)
    if row and changed:
        db.audit("admin", "a2a_token_revoke", detail=f"{row['name']}/{row['agent']}")
    return _public_token(row) if row else None


def verify_token(plain: str) -> dict | None:
    """전용 토큰 검증. 폐기·만료됐으면 None. 원문·해시는 로그에 남기지 않는다."""
    if not plain or not plain.startswith("a2a_"):
        return None
    _ensure_table()
    digest = _token_hash(plain)
    row = db.conn().execute(
        "SELECT * FROM a2a_tokens WHERE token_hash=?", (digest,)).fetchone()
    if not row:
        return None
    rec = dict(row)
    if not hmac.compare_digest(digest, rec["token_hash"]):
        return None
    now = time.time()
    if rec.get("revoked_at") or (rec.get("expires_at") and rec["expires_at"] <= now):
        return None
    with db.write_tx() as c:
        c.execute("UPDATE a2a_tokens SET last_used_at=? WHERE id=?", (now, rec["id"]))
    return _public_token(rec)


RATE_LIMIT_PER_MINUTE = 10


def rate_limited(agent_key: str, now: float | None = None) -> bool:
    """에이전트별 분당 작업 생성 상한 (무료 AI 한도 보호)."""
    _ensure_table()
    now = time.time() if now is None else now
    row = db.conn().execute(
        "SELECT COUNT(*) AS n FROM a2a_tasks WHERE requester=? AND created>?",
        (agent_key, now - 60),
    ).fetchone()
    return bool(row and row["n"] >= RATE_LIMIT_PER_MINUTE)


def create_task(requester: str, text: str, assignee: str = "nas-ai",
                token: dict | None = None) -> dict:
    _ensure_table()
    now = time.time()
    tid = uuid.uuid4().hex
    with db.write_tx() as c:
        c.execute(
            "INSERT INTO a2a_tasks(id, requester, assignee, state, input, created, updated,"
            " token_id, token_name, agent, status_message)"
            " VALUES (?,?,?,'submitted',?,?,?,?,?,?,'작업 접수됨')",
            (tid, requester, assignee or "nas-ai", text[:_MAX_TEXT], now, now,
             (token or {}).get("id", ""), (token or {}).get("name", ""),
             (token or {}).get("agent", "")),
        )
    return get_task(tid)  # type: ignore[return-value]


def get_task(tid: str) -> dict | None:
    _ensure_table()
    row = db.conn().execute("SELECT * FROM a2a_tasks WHERE id=?", (tid,)).fetchone()
    return dict(row) if row else None


_STAGE_MESSAGES = {
    "submitted": "작업 접수됨",
    "working": "실행 시작",
    "completed": "완료",
    "failed": "실패",
    "canceled": "취소됨",
    "input-required": "입력 대기 중",
}
_STAGE_COLS = {"working": "stage_started_at",
               "completed": "stage_finished_at",
               "failed": "stage_finished_at",
               "canceled": "stage_finished_at"}


def _transition(tid: str, from_states: tuple[str, ...], state: str,
                result: str = "", error: str = "",
                status_message: str = "") -> bool:
    """조건부 상태 전이. 이미 다른 상태면 False (취소/완료 경합 방지).

    단계 메시지(status_message)와 단계 타임스탬프도 함께 기록한다.
    """
    _ensure_table()
    marks = ",".join("?" for _ in from_states)
    now = time.time()
    msg = status_message or _STAGE_MESSAGES.get(state, state)
    col = _STAGE_COLS.get(state)
    extra = f", {col}=?" if col else ""
    params: list = [state, result[:_MAX_TEXT], error[:2000], msg, now]
    if col:
        params.append(now)
    params += [tid, *from_states]
    with db.write_tx() as c:
        cur = c.execute(
            f"UPDATE a2a_tasks SET state=?, result=?, error=?, status_message=?, updated=?"
            f"{extra} WHERE id=? AND state IN ({marks})",
            params,
        )
        return cur.rowcount > 0


def _set_status_message(tid: str, message: str, stage_col: str = "") -> None:
    """실행 중 단계 메시지 갱신 (예: AI 응답 대기). 종료된 작업은 건드리지 않는다."""
    _ensure_table()
    now = time.time()
    extra = f", {stage_col}=?" if stage_col in (
        "stage_started_at", "stage_ai_waiting_at", "stage_finished_at") else ""
    params: list = [message[:500], now]
    if extra:
        params.append(now)
    params.append(tid)
    with db.write_tx() as c:
        c.execute(
            f"UPDATE a2a_tasks SET status_message=?, updated=?{extra}"
            " WHERE id=? AND state='working'",
            params,
        )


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


def _audit_detail(task: dict) -> str:
    """감사 로그용: 작업 id와 토큰 이름·에이전트만 (원문·해시 금지)."""
    if task.get("token_name"):
        return f"{task['id']} token={task['token_name']} agent={task.get('agent', '')}"
    return task["id"]


async def run_task(tid: str) -> None:
    """작업을 실제로 실행한다. 취소됐으면 결과를 덮어쓰지 않는다."""
    async with _sem:
        task = get_task(tid)
        if not task:
            return
        if not _transition(tid, ("submitted",), "working"):
            return  # 취소됐거나 이미 실행/종료됨
        if task.get("token_id"):
            # 전용 토큰 작업: user 권한(읽기 전용)으로만 실행, 주인 승격 금지.
            # 토큰이 그 사이 폐기·만료됐으면 실행하지 않는다.
            rec = get_token_record(task["token_id"])
            now = time.time()
            if (not rec or rec.get("revoked_at")
                    or (rec.get("expires_at") and rec["expires_at"] <= now)):
                _transition(tid, ("working",), "failed", error="token revoked or expired")
                db.audit(task["requester"], "a2a_task", ok=False,
                         detail=f"{tid} token={task.get('token_name','')} agent={task.get('agent','')}")
                return
            user = users.User(name=task["requester"], perms=["research"])
        else:
            user = users.get(task["requester"])
        if user is None:
            # 삭제/비활성/미존재 requester를 주인 권한으로 실행하지 않는다 (fail-closed)
            _transition(tid, ("working",), "failed", error="unknown requester")
            db.audit(task["requester"], "a2a_task", ok=False, detail=_audit_detail(task))
            return
        _set_status_message(tid, "AI 응답 대기 중", "stage_ai_waiting_at")
        try:
            from . import agent

            res = await agent.chat(user, [], task["input"], free_first=True, surface="a2a")
        except asyncio.CancelledError:
            _transition(tid, ("working",), "canceled")
            db.audit(task["requester"], "a2a_task", ok=False, detail=_audit_detail(task))
            raise
        except Exception as e:  # noqa: BLE001 - 실패도 작업 상태로 남긴다
            log.warning("A2A 작업 실패(%s): %s", tid, e)
            _transition(tid, ("working",), "failed", error=f"{type(e).__name__}: {e}")
            db.audit(task["requester"], "a2a_task", ok=False, detail=_audit_detail(task))
            return
        _transition(tid, ("working",), "completed", result=res.reply)
        db.audit(task["requester"], "a2a_task", ok=True, detail=_audit_detail(task))


def _spawn(tid: str) -> None:
    t = asyncio.create_task(run_task(tid))
    _running[tid] = t
    t.add_done_callback(lambda _t, _tid=tid: _running.pop(_tid, None))


def task_view(task: dict) -> dict:
    """A2A Task 모양으로 변환."""
    status_message = task.get("status_message") or _STAGE_MESSAGES.get(task["state"], "")
    view: dict = {
        "id": task["id"],
        "kind": "task",
        "status": {"state": task["state"]},
        "metadata": {"requester": task["requester"], "assignee": task["assignee"],
                     "created": task["created"], "updated": task["updated"],
                     "token_name": task.get("token_name", ""), "agent": task.get("agent", ""),
                     "status_message": status_message,
                     "stage_timestamps": {
                         "started_at": task.get("stage_started_at"),
                         "ai_waiting_at": task.get("stage_ai_waiting_at"),
                         "finished_at": task.get("stage_finished_at"),
                     }},
    }
    if status_message:
        view["status"]["message"] = {"kind": "message", "role": "agent",
                                      "parts": [{"kind": "text", "text": status_message}]}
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
        "name": "family-ai",
        "description": "가족 AI 허브. 웹 리서치, 쇼핑 정보, 문서·사진 검색, 브리핑 작업을 읽기 전용으로 처리합니다.",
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
            {"id": "research", "name": "리서치", "description": "웹 검색과 요약",
             "tags": ["search", "research"]},
            {"id": "shopping", "name": "쇼핑", "description": "상품 가격 검색과 비교",
             "tags": ["shopping", "price"]},
            {"id": "files", "name": "문서·사진", "description": "문서·사진 검색",
             "tags": ["files", "photo"]},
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
    token_rec = verify_token(token) if token else None
    if token_rec:
        # 전용 토큰: 에이전트별 user 권한으로 매핑 (주인 승격 없음)
        requester = f"a2a:{token_rec['agent']}"
    else:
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
        if rate_limited(requester):
            return _rpc_error(rid, -32003, "rate limit exceeded", status=429)
        task = create_task(requester, text, str(params.get("assignee") or "nas-ai"),
                           token=token_rec)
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
