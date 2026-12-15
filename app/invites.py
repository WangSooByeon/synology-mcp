"""초대 링크로 가입: 주인이 링크를 만들어 보내면, 받은 사람이 직접 아이디·비밀번호를 정해 가입한다 (한 번만, 기한 있음)."""

from __future__ import annotations

import html
import json
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from . import users
from .config import settings

_lock = threading.Lock()
_fails: dict[str, deque] = defaultdict(deque)


def _file() -> Path:
    return users._file().with_name("invites.json")


def _load() -> dict[str, dict]:
    f = _file()
    if not f.exists():
        return {}
    try:
        return {i["code"]: i for i in json.loads(f.read_text(encoding="utf-8"))}
    except (ValueError, KeyError):
        return {}


def _save(inv: dict[str, dict]) -> None:
    f = _file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(list(inv.values()), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(f)


def link(code: str) -> str:
    return f"{settings.public_url.rstrip('/')}/join/{code}"


def create(perms: list[str] | None = None, days: int = 3, note: str = "", devices: list[str] | None = None) -> dict:
    days = max(1, min(days, 30))
    perms = [p for p in (perms or users.DEFAULT_PERMS) if p in users.PERMS and p != "admin"]
    inv = {"code": secrets.token_urlsafe(16), "created": time.time(), "expires": time.time() + days * 86400,
           "perms": perms, "note": note.strip()[:40], "devices": devices or [], "used_by": "", "used_at": 0,
           "revoked": False}
    with _lock:
        all_ = _load()
        all_[inv["code"]] = inv
        _save(all_)
    return inv


def status(inv: dict) -> str:
    if inv["revoked"]:
        return "취소됨"
    if inv["used_by"]:
        return f"가입 완료 ({inv['used_by']})"
    if inv["expires"] < time.time():
        return "기한 지남"
    return "대기 중"


def all_invites() -> list[dict]:
    return sorted(_load().values(), key=lambda i: -i["created"])


def revoke(code_or_note: str) -> int:
    """코드(앞부분도 됨)나 메모로 대기 중인 초대를 취소. 취소한 개수."""
    n = 0
    key = code_or_note.strip()
    with _lock:
        all_ = _load()
        for inv in all_.values():
            if status(inv) == "대기 중" and key and (inv["code"].startswith(key) or inv["note"] == key):
                inv["revoked"] = True
                n += 1
        _save(all_)
    return n


def valid(code: str) -> dict | None:
    inv = _load().get(code)
    return inv if inv and status(inv) == "대기 중" else None


def redeem(code: str, login_id: str, password: str) -> users.User:
    with _lock:
        all_ = _load()
        inv = all_.get(code)
        if not inv or status(inv) != "대기 중":
            raise ValueError("이 초대 링크는 이미 쓰였거나 기한이 지났어요. 초대한 사람에게 새 링크를 받아 주세요.")
        u, _ = users.add(login_id, list(inv["perms"]), password=password)
        if inv.get("devices") and "location" in inv["perms"]:
            u = users.update(u.name, devices=inv["devices"])
        inv["used_by"], inv["used_at"] = u.name, time.time()
        _save(all_)
    return u


# ---- 가입 페이지 ----------------------------------------------------------------

_STYLE = """body{font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:#f4f5f7;
margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center;color:#1f2328}
.card{background:#fff;padding:28px 24px;border-radius:16px;box-shadow:0 4px 24px rgba(0,0,0,.08);width:min(380px,90vw)}
h1{font-size:20px;margin:0 0 6px} p,li{color:#59636e;font-size:14px} p{margin:0 0 16px}
label{display:block;font-size:13px;margin:12px 0 6px;color:#59636e}
input{width:100%;box-sizing:border-box;padding:12px;border:1px solid #d0d7de;border-radius:10px;font-size:16px}
button{width:100%;margin-top:20px;padding:13px;border:0;border-radius:10px;background:#03c75a;color:#fff;font-size:16px;font-weight:600}
.err{background:#ffebe9;color:#cf222e;padding:10px;border-radius:8px;font-size:14px;margin-bottom:8px}
code{background:#f1f3f5;padding:2px 6px;border-radius:6px;word-break:break-all}"""

_HEAD = ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" '
         'content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
         '<title>가입 · 네이버 리서치 MCP</title><style>' + _STYLE + '</style></head><body>')
_HDR = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}


def _form(code: str, error: str = "", login_id: str = "") -> HTMLResponse:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    body = (f'<form class="card" method="post" action="/join/{html.escape(code)}">'
            '<h1>🔎 네이버 리서치 MCP 가입</h1><p>초대를 받으셨어요. 쓸 아이디와 비밀번호를 정해 주세요.</p>'
            f'{err}<label for="u">아이디 (한글·영문·숫자 20자 이내)</label>'
            f'<input id="u" name="username" autocomplete="username" autocapitalize="none" required value="{html.escape(login_id)}">'
            '<label for="p">비밀번호 (8자 이상)</label><input id="p" name="password" type="password" autocomplete="new-password" required minlength="8">'
            '<label for="p2">비밀번호 다시</label><input id="p2" name="password2" type="password" autocomplete="new-password" required minlength="8">'
            '<button type="submit">가입하기</button></form></body></html>')
    return HTMLResponse(_HEAD + body, headers=_HDR)


def _gone() -> HTMLResponse:
    return HTMLResponse(_HEAD + '<div class="card"><h1>초대 링크를 쓸 수 없어요</h1><p>이미 가입에 쓰였거나 기한이 지났어요. '
                        '초대한 사람에게 새 링크를 받아 주세요.</p></div></body></html>', status_code=410, headers=_HDR)


def _done(name: str) -> HTMLResponse:
    url = html.escape(f"{settings.public_url.rstrip('/')}/mcp")
    return HTMLResponse(_HEAD + f'<div class="card"><h1>✅ 가입 완료!</h1><p>아이디 <b>{html.escape(name)}</b> 로 가입됐어요.</p>'
                        '<p><b>Claude에 연결하기</b></p><ol>'
                        '<li>Claude 앱 → 설정 → 커넥터 → <b>커스텀 커넥터 추가</b></li>'
                        f'<li>주소에 <code>{url}</code> 입력</li>'
                        '<li>연결 → 로그인 화면에서 방금 만든 아이디·비밀번호 입력</li></ol>'
                        '<p>연결한 뒤 Claude에게 <b>"도움말 보여줘"</b>라고 하면 쓸 수 있는 기능과 말하는 법이 나와요. 비밀번호는 "내 비밀번호 바꿔줘"로 바꿀 수 있어요.</p></div></body></html>',
                        headers=_HDR)


async def join_get(request: Request) -> Response:
    code = request.path_params.get("code", "")
    return _form(code) if valid(code) else _gone()


async def join_post(request: Request) -> Response:
    code = request.path_params.get("code", "")
    if not valid(code):
        return _gone()
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    q = _fails[ip]
    while q and time.time() - q[0] > 600:
        q.popleft()
    form = await request.form()
    login_id = str(form.get("username", "")).strip()
    pw, pw2 = str(form.get("password", "")), str(form.get("password2", ""))
    if len(q) >= 10:
        return _form(code, "시도가 너무 많아요. 10분 뒤에 다시 해 주세요.", login_id)
    if pw != pw2:
        q.append(time.time())
        return _form(code, "비밀번호 두 개가 서로 달라요.", login_id)
    try:
        u = redeem(code, login_id, pw)
    except ValueError as e:
        q.append(time.time())
        return _form(code, str(e), login_id)
    try:
        from . import notify

        await notify.send("👋 새 가족 가입", f"{u.name} 님이 초대 링크로 가입했어요.", user="owner")
    except Exception:  # noqa: BLE001
        pass
    return _done(u.name)
