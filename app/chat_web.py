"""/chat: 가족용 PWA 웹 채팅 앱 (폰 '홈 화면에 추가'로 앱처럼 설치).

- GET  /chat                : 모바일 채팅 페이지 (로그인 안 됐으면 로그인 화면)
- GET  /chat/manifest.json  : PWA 매니페스트 (name/short_name: NAS AI)
- GET  /chat/icon.svg       : AI 로봇 아이콘 (매니페스트·apple-touch-icon)
- GET  /chat/style.css · /chat/app.js · /chat/sw.js : 페이지 자산·서비스워커
- POST /api/chat/login      : {"username","password"} 또는 {"token"} → HttpOnly 세션 쿠키
- GET  /api/chat/me         : 지금 로그인한 사람 (이름·역할·권한)
- POST /api/chat/logout     : 로그아웃 (세션·쿠키 삭제)
- GET  /api/chat/history    : 내 최근 대화
- POST /api/chat/message    : {"message": "..."} (또는 {"reset": true}) → agent.chat(내 권한으로)
- DELETE /api/chat/message  : 내 대화 기록 초기화
- GET  /api/chat/alerts-count : 내 안 읽은 알림 개수 (벨 배지용)
- GET  /api/chat/alerts     : 내 알림 목록 (제목·시간·본문 요약)
- POST /api/chat/alerts/read : 내 알림 모두 읽음 처리

인증은 /notes 와 같은 계정 체계(app/users.py)를 쓴다: 주인(OWNER_ID/OWNER_PASSWORD) 또는
가족 계정(아이디/비밀번호), 접속 토큰, ADMIN_API_TOKEN(주인으로 로그인).
채팅 권한은 항상 로그인한 사람 자신의 권한이며, 일반 가족에게 주인 권한이나
ADMIN_API_TOKEN 은 어떤 응답에도 내보내지 않는다.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import base64
import functools
import hashlib
import secrets
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from . import admin, agent, db, notify, users
from .config import settings
from .ratelimit import LoginLimiter, client_ip

log = logging.getLogger(__name__)

COOKIE = "chat_session"
SESSION_DAYS = 90  # 한 번 로그인하면 90일 유지 (서버 재시작에도 DB 세션으로 유지). 비밀번호가 바뀌면 바로 끝남
MAX_MESSAGES_KEEP = 60          # 화면에 다시 불러올 최근 메시지 수
LOGIN_FAIL_LIMIT = 10           # 10분 안에 이만큼 실패하면 잠시 막는다
LOGIN_FAIL_WINDOW = 600.0

# 세션 토큰 해시 → (사용자 이름, 만료 시각, 비밀번호 표식), DB에도 저장
_sessions: dict[str, tuple[str, float, str]] = {}


def _hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


@functools.lru_cache(maxsize=8)
def _owner_stamp(pw: str, token: str) -> str:
    # 주인 비밀번호는 .env 에 평문이라, 표식으로 남길 때도 느린 scrypt 를 거쳐 되돌려 풀기 어렵게 한다
    d = hashlib.scrypt((pw + "\0" + token).encode(), salt=b"chat-session-stamp", n=2**14, r=8, p=1, dklen=16)
    return d.hex()


def _pw_stamp(u: users.User) -> str:
    """비밀번호(또는 접속 토큰)가 바뀌면 달라지는 표식. 세션에 함께 저장해 두고, 다르면 로그인을 끝낸다."""
    if u.name == users.OWNER:
        return _owner_stamp(settings.owner_password or "",
                            (settings.auth_token or "") + "\0" + (settings.admin_api_token or ""))
    src = f"{u.password_hash or ''}|{u.token_hash or ''}"
    return hashlib.sha256(src.encode()).hexdigest()[:32]


def _db_sessions() -> None:
    c = db.conn()
    c.execute("CREATE TABLE IF NOT EXISTS chat_sessions (token_hash TEXT PRIMARY KEY, user_name TEXT, expires REAL)")
    cols = {r[1] for r in c.execute("PRAGMA table_info(chat_sessions)")}
    if "pw_stamp" not in cols:  # 예전 세션(표식 없음)은 한 번 다시 로그인하게 된다
        c.execute("ALTER TABLE chat_sessions ADD COLUMN pw_stamp TEXT")


def _drop(h: str) -> None:
    _sessions.pop(h, None)
    try:
        _db_sessions()
        db.conn().execute("DELETE FROM chat_sessions WHERE token_hash=?", (h,))
    except Exception:  # noqa: BLE001
        pass


def _load_sessions() -> None:
    try:
        _db_sessions()
        rows = db.conn().execute("SELECT token_hash, user_name, expires, pw_stamp FROM chat_sessions")
        for h, name, exp, stamp in rows:
            if exp > time.time():
                _sessions[h] = (name, exp, stamp or "")
    except Exception as e:  # noqa: BLE001
        log.warning("채팅 세션 불러오기 실패: %s", e)


_load_sessions()
_limiter = LoginLimiter(limit=LOGIN_FAIL_LIMIT, window=LOGIN_FAIL_WINDOW)
_fails = _limiter  # 하위 호환 별칭 (clear() 로 초기화 가능)
_busy: set[str] = set()                         # 지금 답을 만드는 중인 세션(web:<이름>)

PUBLIC_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
PAGE_HEADERS = {
    **PUBLIC_HEADERS,
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
}
STATIC_HEADERS = {**PUBLIC_HEADERS, "Cache-Control": "no-cache"}


# ---- 세션 -----------------------------------------------------------------------


def _ip(request: Request) -> str:
    return client_ip(request)


def _purge() -> None:
    now = time.time()
    for tok, (_, exp, _stamp) in list(_sessions.items()):
        if exp < now:
            _sessions.pop(tok, None)
    try:
        _db_sessions()
        db.conn().execute("DELETE FROM chat_sessions WHERE expires < ?", (now,))
    except Exception:  # noqa: BLE001
        pass


def _session_user(request: Request) -> users.User | None:
    tok = request.cookies.get(COOKIE, "")
    if not tok:
        return None
    h = _hash(tok)
    s = _sessions.get(h)  # 쿠키는 원래 토큰만 받는다 (저장된 해시 값을 쿠키로 내밀어도 안 됨)
    if not s or s[1] < time.time():
        _drop(h)
        return None
    u = users.owner() if s[0] == users.OWNER else users.get(s[0])
    if u is None or u.active is False or not hmac.compare_digest(s[2] or "", _pw_stamp(u)):
        _drop(h)  # 계정이 꺼졌거나 비밀번호가 바뀌었으면 로그인 끝
        return None
    return u


def _new_session(request: Request, u: users.User, response: Response) -> None:
    _purge()
    tok = secrets.token_urlsafe(32)
    exp = time.time() + SESSION_DAYS * 86400
    stamp = _pw_stamp(u)
    _sessions[_hash(tok)] = (u.name, exp, stamp)
    try:
        _db_sessions()
        db.conn().execute(
            "INSERT OR REPLACE INTO chat_sessions (token_hash, user_name, expires, pw_stamp) VALUES (?,?,?,?)",
            (_hash(tok), u.name, exp, stamp))
    except Exception as e:  # noqa: BLE001
        log.warning("채팅 세션 저장 실패: %s", e)
    response.set_cookie(
        COOKIE, tok, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
        secure=settings.public_url.startswith("https"), path="/",
    )


def _chat_session(u: users.User) -> str:
    """사람마다 따로인 웹 채팅 세션 이름. 클라이언트가 정할 수 없다."""
    return f"web:{u.name}"


def _role(u: users.User) -> str:
    return "owner" if u.name == users.OWNER else "user"


def _public_user(u: users.User) -> dict[str, Any]:
    """화면에 보여 줄 공개 정보만. token·password_hash·ADMIN_API_TOKEN 은 절대 넣지 않는다."""
    return {
        "name": u.name,
        "role": _role(u),
        "perms": list(u.perms) if u.name != users.OWNER else list(users.PERMS),
        "is_owner": u.name == users.OWNER,
    }


# ---- 응답 도우미 -----------------------------------------------------------------


def _json(payload: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers=PUBLIC_HEADERS)


def _error(status: int, error: str, message: str, **extra: Any) -> JSONResponse:
    return _json({"ok": False, "error": error, "message": message, **extra}, status)


async def _read_json(request: Request) -> tuple[Any, bool]:
    raw = await request.body()
    if not raw.strip():
        return {}, True
    try:
        return json.loads(raw), True
    except (ValueError, TypeError):
        return None, False


def _wants_json(request: Request) -> bool:
    return "application/json" in (request.headers.get("content-type") or "").lower()


# ---- 페이지·정적 자산 ------------------------------------------------------------


ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" role="img" aria-label="NAS AI">
<defs>
<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#7c5cff"/><stop offset="1" stop-color="#4b3bd6"/></linearGradient>
<linearGradient id="face" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffffff"/><stop offset="1" stop-color="#e9e4ff"/></linearGradient>
</defs>
<rect width="512" height="512" rx="116" fill="url(#bg)"/>
<circle cx="256" cy="256" r="188" fill="#ffffff" opacity=".10"/>
<rect x="136" y="176" width="240" height="196" rx="52" fill="url(#face)"/>
<rect x="176" y="126" width="160" height="76" rx="38" fill="#ffffff"/>
<rect x="252" y="88" width="12" height="46" rx="6" fill="#ffffff"/>
<circle cx="258" cy="80" r="20" fill="#ffd166"/>
<circle cx="204" cy="256" r="26" fill="#3a2bb3"/><circle cx="308" cy="256" r="26" fill="#3a2bb3"/>
<circle cx="213" cy="246" r="9" fill="#ffffff"/><circle cx="317" cy="246" r="9" fill="#ffffff"/>
<path d="M204 318c28 24 76 24 104 0" stroke="#3a2bb3" stroke-width="16" stroke-linecap="round" fill="none"/>
<circle cx="152" cy="300" r="14" fill="#ffd166"/><circle cx="360" cy="300" r="14" fill="#ffd166"/>
<rect x="222" y="372" width="68" height="34" rx="12" fill="#ffffff" opacity=".9"/>
</svg>"""

CSS = """
:root{--bg:#111114;--card:#1b1b1f;--panel:#232329;--ink:#f2f2f5;--muted:#a1a1aa;--line:#33333b;--brand:#8b7bff;--brand-d:#6d5df0;--user:#1d1dc9;--bot:#1c1c20;--ok:#4ade80;--err:#fca5a5;--radius:18px}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif;background:var(--bg);color:var(--ink);font-size:15px;line-height:1.5;-webkit-text-size-adjust:100%}
button{font:inherit;cursor:pointer;color:inherit}
input,textarea{font:inherit;color:inherit}
.muted{color:var(--muted)}
.logo{width:96px;height:96px;border-radius:24px;box-shadow:0 8px 24px rgba(0,0,0,.5)}
/* ---- 로그인 ---- */
.login-wrap{min-height:100%;display:flex;align-items:center;justify-content:center;padding:24px 18px calc(24px + env(safe-area-inset-bottom))}
.login-card{width:100%;max-width:420px;background:var(--card);border:1px solid var(--line);border-radius:24px;padding:28px 24px 22px;box-shadow:0 10px 34px rgba(0,0,0,.5);text-align:center}
.login-card h1{margin:12px 0 2px;font-size:32px;letter-spacing:-.5px;color:var(--brand)}
.login-card .sub{margin:0 0 20px}
.login-card form{text-align:left;margin-top:14px}
.login-card label{display:block;font-weight:700;font-size:16px;margin:0 0 4px}
.login-card input{width:100%;padding:14px;border:2px solid var(--line);border-radius:14px;font-size:18px;margin-bottom:14px;background:#141417;color:var(--ink)}
.login-card input:focus{outline:none;border-color:var(--brand)}
button.primary{width:100%;padding:15px;border:0;border-radius:14px;background:#1d4ed8;color:#fff;font-size:19px;font-weight:800}
button.primary:active{background:#1e40af}
.error{background:#3b1616;color:var(--err);border:1px solid #7f1d1d;padding:10px 12px;border-radius:12px;margin-bottom:12px;font-size:16px}
.hint{margin:18px 0 0;font-size:15px;color:var(--muted);background:var(--panel);padding:12px;border-radius:14px;text-align:left}
details.token-login{margin-top:16px;font-size:16px;text-align:left}
details.token-login summary{cursor:pointer;color:var(--muted);font-weight:700;padding:6px 0}
details.token-login input{margin-bottom:10px}
details.token-login button{padding:12px;border:0;border-radius:12px;background:var(--panel);color:var(--ink);font-weight:700;width:100%}
/* ---- 채팅 ---- */
.app{display:flex;flex-direction:column;height:100%;height:100dvh}
.top{display:flex;align-items:flex-start;gap:8px;padding:8px 12px;padding-top:calc(8px + env(safe-area-inset-top));background:var(--bg);position:sticky;top:0;z-index:5}
.brand{min-width:0;flex:1;padding-top:2px}
.brand strong{display:block;font-size:21px;line-height:1.15;color:var(--brand)}
.who{display:flex;align-items:center;gap:5px;font-size:12.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.who .dot-on{width:8px;height:8px;border-radius:50%;background:var(--ok);flex:0 0 auto}
.top-actions{display:flex;gap:7px;align-items:center}
.ghost{border:0;background:#3a3a41;border-radius:13px;padding:9px 13px;font-size:14px;font-weight:700;color:#fff}
.ghost:active{background:#4a4a52}
.ghost.icon{padding:9px 11px;display:inline-flex;align-items:center}
.ghost svg{width:19px;height:19px}
.ghost.today{background:#2a2118;color:#f5d9a8}
#alerts-btn{position:relative}
.alerts-badge{position:absolute;top:-6px;right:-6px;min-width:20px;height:20px;padding:0 5px;border-radius:999px;background:#dc2626;color:#fff;font-size:12px;font-weight:800;line-height:20px;text-align:center}
.alerts-badge[hidden]{display:none!important}
.alerts-panel[hidden]{display:none!important}
.alerts-panel{max-width:760px;margin:0 auto;width:calc(100% - 20px);max-height:55dvh;overflow-y:auto;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:6px 14px}
.alert-item{padding:10px 0;border-bottom:1px solid var(--line)}
.alert-item:last-child{border-bottom:0}
.alert-item.unread .alert-title{font-weight:800}
.alert-head{display:flex;justify-content:space-between;gap:10px;align-items:baseline}
.alert-title{font-size:15px;word-break:break-word}
.alert-time{font-size:12px;color:var(--muted);white-space:nowrap}
.alert-body{font-size:13.5px;color:var(--muted);margin-top:2px;word-break:break-word;white-space:pre-wrap}
.alerts-empty{padding:16px 0;text-align:center;color:var(--muted);font-size:14px}
.banner[hidden]{display:none!important}
.banner{background:var(--panel);border-bottom:1px solid var(--line);padding:6px 10px;font-size:13px;display:flex;gap:10px;align-items:center;justify-content:space-between}
.banner button{border:0;background:#1d4ed8;color:#fff;border-radius:11px;padding:9px 12px;font-weight:800;font-size:15px;white-space:nowrap}
.banner .close{border:0;background:transparent;color:var(--muted);font-size:20px;padding:0 4px}
.chat{flex:1;overflow-y:auto;padding:10px 10px 6px;-webkit-overflow-scrolling:touch}
.messages{max-width:760px;margin:0 auto;display:flex;flex-direction:column;gap:10px}
.msg{display:flex;flex-direction:column;max-width:92%}
.msg.user{align-self:flex-end;align-items:flex-end}
.msg.bot{align-self:flex-start;align-items:flex-start;width:100%}
.bubble{padding:12px 14px;border-radius:16px;font-size:15.5px;word-break:break-word;white-space:normal}
.msg.user .bubble{background:var(--user);color:#fff;border-radius:22px}
.msg.bot .bubble{background:var(--bot);border:1px solid var(--line);border-radius:16px;width:100%}
.bubble a{color:#93c5fd;word-break:break-all}
.msg.user .bubble a{color:#fff;text-decoration:underline}
.bubble code{background:#2c2c33;padding:1px 5px;border-radius:5px;font-size:13px}
.bubble pre{background:#0a0a0c;color:#e2e8f0;padding:10px 12px;border-radius:12px;overflow-x:auto;font-size:13px}
.bubble p{margin:0 0 8px}.bubble p:last-child{margin-bottom:0}
.tools{display:flex;flex-wrap:wrap;gap:5px;margin-top:6px}
.tool{font-size:12.5px;background:#2c2c33;color:#c4b5fd;border-radius:999px;padding:3px 9px;font-weight:700}
.meta{font-size:12px;color:var(--muted);margin-top:4px}
.empty{max-width:560px;margin:8vh auto 0;text-align:center}
.empty .hello{font-size:20px;font-weight:800;margin:0 0 4px}
.empty p{margin:4px 0}
.typing .bubble{display:inline-flex;gap:5px;align-items:center;width:auto}
.dot{width:8px;height:8px;border-radius:50%;background:var(--brand);display:inline-block;animation:blink 1.2s infinite}
.dot:nth-child(2){animation-delay:.2s}.dot:nth-child(3){animation-delay:.4s}
@keyframes blink{0%,80%,100%{opacity:.25}40%{opacity:1}}
.composer{background:var(--bg);padding:5px 8px 6px}
.quick{display:flex;gap:7px;overflow-x:auto;padding:1px 1px 7px;max-width:760px;margin:0 auto;-webkit-overflow-scrolling:touch;scrollbar-width:none}
.quick::-webkit-scrollbar{display:none}
.quick button{flex:0 0 auto;border:0;background:#3a3a41;color:#fff;border-radius:999px;padding:9px 14px;font-size:14px;font-weight:700;white-space:nowrap}
.quick button:active{background:#4a4a52}
.input-row{display:flex;gap:8px;align-items:flex-end;max-width:760px;margin:0 auto}
#input{flex:1;min-height:48px;max-height:110px;resize:none;padding:13px 15px;border:1.5px solid var(--line);border-radius:15px;font-size:16px;line-height:1.4;background:#1c1c20;color:var(--ink)}
#input::placeholder{color:#8b8b94}
#input:focus{outline:none;border-color:#55555f}
.send{border:0;border-radius:15px;background:#1d4ed8;color:#fff;font-weight:800;font-size:16px;padding:0 18px;height:48px;min-width:76px}
.send:active{background:#1e40af}
.send:disabled{opacity:.5}
.err-bubble{background:#3b1616;border:1px solid #7f1d1d;color:var(--err);border-radius:16px;padding:10px 14px;font-size:16px;width:100%}
.settings-panel[hidden]{display:none!important}
.settings-panel{display:flex;gap:7px;max-width:760px;margin:0 auto;padding:0 1px 7px}
.settings-panel .ghost{flex:1}
.tabbar{display:flex;background:#17171a;border-top:1px solid var(--line);padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
.tab{flex:1;border:0;background:transparent;color:#d4d4d8;display:flex;flex-direction:column;align-items:center;gap:2px;padding:5px 0 3px;font-size:12px;font-weight:600;border-radius:12px}
.tab svg{width:22px;height:22px}
.tab.active{color:var(--brand)}
.tab:active{background:#232329}
@media (max-width:420px){.top-actions .label-long{display:none}}
"""

APP_JS = r"""(function () {
  'use strict';
  var loggedIn = document.body.getAttribute('data-logged-in') === '1';

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function renderBot(text) {
    var safe = esc(text);
    safe = safe.replace(/```([\s\S]*?)```/g, function (_, code) { return '<pre>' + code.replace(/^\n+|\n+$/g, '') + '</pre>'; });
    safe = safe.replace(/`([^`\n]+)`/g, '<code>$1</code>');
    safe = safe.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    safe = safe.replace(/(https?:\/\/[^\s<>"')]+)/g, function (url) {
      return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + url + '</a>';
    });
    var parts = safe.split(/\n{2,}/).map(function (p) {
      return '<p>' + p.replace(/\n/g, '<br>') + '</p>';
    });
    return parts.join('');
  }

  /* ---------------- 로그인 화면 ---------------- */
  if (!loggedIn) {
    var lf = $('login-form');
    if (lf) {
      lf.addEventListener('submit', function (e) {
        e.preventDefault();
        var err = $('login-error');
        err.hidden = true;
        var btn = lf.querySelector('button[type=submit]');
        btn.disabled = true; btn.textContent = '로그인 중…';
        fetch('/api/chat/login', {
          method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username: lf.username.value, password: lf.password.value })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (res.ok && res.j.ok) { location.reload(); return; }
            err.textContent = (res.j && res.j.message) || '아이디 또는 비밀번호가 맞지 않아요.';
            err.hidden = false;
            btn.disabled = false; btn.textContent = '로그인';
          })
          .catch(function () { err.textContent = '연결에 문제가 있어요. 잠시 후 다시 해 주세요.'; err.hidden = false; btn.disabled = false; btn.textContent = '로그인'; });
      });
    }
    var tf = $('token-form');
    if (tf) {
      tf.addEventListener('submit', function (e) {
        e.preventDefault();
        var err = $('login-error');
        err.hidden = true;
        fetch('/api/chat/login', {
          method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ token: tf.token.value.trim() })
        }).then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (res.ok && res.j.ok) { location.reload(); return; }
            err.textContent = (res.j && res.j.message) || '토큰이 맞지 않아요.';
            err.hidden = false;
          })
          .catch(function () { err.textContent = '연결에 문제가 있어요.'; err.hidden = false; });
      });
    }
    return;
  }

  /* ---------------- 채팅 화면 ---------------- */
  var messagesEl = $('messages');
  var chatEl = $('chat');
  var emptyEl = $('empty');
  var form = $('chat-form');
  var input = $('input');
  var sendBtn = $('send-btn');
  sendBtn.addEventListener('mousedown', function (e) { e.preventDefault(); });
  var busy = false;
  var QUICK = ['도움말', '오늘 날씨 어때?', '최신 뉴스 찾아줘', '내가 저장한 기억 찾아줘', '오늘 할 일 도와줘'];

  function scrollBottom() { chatEl.scrollTop = chatEl.scrollHeight; }

  function addMessage(role, text, tools, meta) {
    if (emptyEl) emptyEl.hidden = true;
    var wrap = document.createElement('div');
    wrap.className = 'msg ' + (role === 'user' ? 'user' : 'bot');
    var b = document.createElement('div');
    b.className = 'bubble';
    if (role === 'user') { b.textContent = text; } else { b.innerHTML = renderBot(text); }
    wrap.appendChild(b);
    if (tools && tools.length) {
      var t = document.createElement('div');
      t.className = 'tools';
      tools.forEach(function (name) {
        var s = document.createElement('span');
        s.className = 'tool';
        s.textContent = '🛠 ' + name;
        t.appendChild(s);
      });
      wrap.appendChild(t);
    }
    if (meta) {
      var m = document.createElement('div');
      m.className = 'meta';
      m.textContent = meta;
      wrap.appendChild(m);
    }
    messagesEl.appendChild(wrap);
    scrollBottom();
    return wrap;
  }

  function addError(msg) {
    var d = document.createElement('div');
    d.className = 'msg bot';
    var b = document.createElement('div');
    b.className = 'err-bubble';
    b.textContent = msg;
    d.appendChild(b);
    messagesEl.appendChild(d);
    scrollBottom();
  }

  function addTyping() {
    var wrap = document.createElement('div');
    wrap.className = 'msg bot typing';
    wrap.innerHTML = '<div class="bubble"><span class="dot"></span><span class="dot"></span><span class="dot"></span>&nbsp;생각하는 중…</div>';
    messagesEl.appendChild(wrap);
    scrollBottom();
    return wrap;
  }

  function setBusy(v) {
    busy = v;
    sendBtn.disabled = v;
    // 입력창을 비활성화하면 폰 자판이 사라지므로 그대로 둔다 (다음 질문 미리 입력 가능)
  }

  function loadHistory() {
    return fetch('/api/chat/history', { credentials: 'same-origin' })
      .then(function (r) { if (r.status === 401) { location.reload(); return null; } return r.json(); })
      .then(function (j) {
        if (!j || !j.messages) return;
        j.messages.forEach(function (m) {
          if (m.role === 'user') addMessage('user', m.text, null, null);
          else addMessage('bot', m.text, m.tools || [], m.time ? m.time : null);
        });
        scrollBottom();
      })
      .catch(function () {});
  }

  function send(text) {
    text = (text || '').trim();
    if (!text || busy) return;
    addMessage('user', text, null, null);
    input.value = '';
    input.style.height = 'auto';
    setBusy(true);
    input.focus();
    var typing = addTyping();
    fetch('/api/chat/message', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: text })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { return { status: r.status, j: j }; });
    }).then(function (res) {
      typing.remove();
      if (res.status === 401) { location.reload(); return; }
      if (!res.j || !res.j.ok) {
        addError((res.j && res.j.message) || '답을 받지 못했어요. 잠시 후 다시 해 주세요.');
        return;
      }
      var meta = '';
      if (res.j.engine) meta += (res.j.model || res.j.engine) + ' · ' + (res.j.elapsed_ms ? (res.j.elapsed_ms / 1000).toFixed(1) + '초' : '');
      addMessage('bot', res.j.reply || '', res.j.tools_used || [], meta);
    }).catch(function () {
      typing.remove();
      addError('인터넷 연결이 끊긴 것 같아요. 다시 보내 주세요.');
    }).then(function () { setBusy(false); refreshAlertsCount(); });
  }

  form.addEventListener('submit', function (e) { e.preventDefault(); send(input.value); });
  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(input.value); }
  });
  input.addEventListener('input', function () {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 110) + 'px';
  });

  var quickEl = $('quick');
  if (quickEl) {
    QUICK.forEach(function (q) {
      var b = document.createElement('button');
      b.type = 'button'; b.textContent = q;
      b.addEventListener('click', function () { send(q); });
      quickEl.appendChild(b);
    });
  }

  var helpBtn = $('help-btn');
  if (helpBtn) helpBtn.addEventListener('click', function () { send('도움말'); });
  /* ---- 알림: 접힌 상태에선 숫자 배지만, 벨을 누르면 목록 패널 토글 ---- */
  var alertsBtn = $('alerts-btn');
  var alertsBadge = $('alerts-badge');
  var alertsPanel = $('alerts-panel');
  function setAlertsBadge(n) {
    if (!alertsBadge) return;
    n = Number(n) || 0;
    alertsBadge.hidden = n <= 0;
    alertsBadge.textContent = n > 99 ? '99+' : String(n);
  }
  function refreshAlertsCount() {
    return fetch('/api/chat/alerts-count', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { if (j && j.ok) setAlertsBadge(j.unread); })
      .catch(function () {});
  }
  function renderAlerts(alerts) {
    if (!alertsPanel) return;
    if (!alerts || !alerts.length) {
      alertsPanel.innerHTML = '<div class="alerts-empty">알림이 없어요.</div>';
      return;
    }
    alertsPanel.innerHTML = alerts.map(function (a) {
      return '<div class="alert-item' + (a.read ? '' : ' unread') + '">'
        + '<div class="alert-head"><span class="alert-title">' + esc(a.title) + '</span>'
        + '<span class="alert-time">' + esc(a.time) + '</span></div>'
        + (a.body ? '<div class="alert-body">' + esc(a.body) + '</div>' : '')
        + '</div>';
    }).join('');
  }
  if (alertsBtn && alertsPanel) alertsBtn.addEventListener('click', function () {
    if (!alertsPanel.hidden) { alertsPanel.hidden = true; return; }
    alertsPanel.hidden = false;
    alertsPanel.innerHTML = '<div class="alerts-empty">알림을 불러오는 중…</div>';
    fetch('/api/chat/alerts', { credentials: 'same-origin' })
      .then(function (r) { if (r.status === 401) { location.reload(); return null; } return r.json(); })
      .then(function (j) {
        if (!j || !j.ok) { alertsPanel.innerHTML = '<div class="alerts-empty">알림을 불러오지 못했어요.</div>'; return; }
        renderAlerts(j.alerts);
        // 펼쳤으니 읽음 처리하고 배지는 0으로
        fetch('/api/chat/alerts/read', { method: 'POST', credentials: 'same-origin' })
          .then(function () { setAlertsBadge(0); })
          .catch(function () {});
      })
      .catch(function () { alertsPanel.innerHTML = '<div class="alerts-empty">알림을 불러오지 못했어요.</div>'; });
  });
  var todayBtn = $('today-btn');
  if (todayBtn) todayBtn.addEventListener('click', function () { send('오늘 날씨랑 일정 알려줘'); });
  var tabChat = $('tab-chat');
  if (tabChat) tabChat.addEventListener('click', function () { scrollBottom(); input.focus(); });
  var tabMemo = $('tab-memo');
  if (tabMemo) tabMemo.addEventListener('click', function () { send('내 메모 보여줘'); });
  var tabCalendar = $('tab-calendar');
  if (tabCalendar) tabCalendar.addEventListener('click', function () { send('오늘 일정 알려줘'); });
  var tabSettings = $('tab-settings');
  var settingsPanel = $('settings-panel');
  if (tabSettings && settingsPanel) tabSettings.addEventListener('click', function () {
    settingsPanel.hidden = !settingsPanel.hidden;
  });
  var resetBtn = $('reset-btn');
  if (resetBtn) resetBtn.addEventListener('click', function () {
    if (busy) return;
    if (!confirm('이 기기에서의 대화 내용을 모두 지울까요?')) return;
    fetch('/api/chat/message', { method: 'DELETE', credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        messagesEl.innerHTML = '';
        if (emptyEl) emptyEl.hidden = false;
        if (!j.ok) addError(j.message || '초기화하지 못했어요.');
      })
      .catch(function () { addError('초기화하지 못했어요.'); });
  });

  var logoutBtn = $('logout-btn');
  if (logoutBtn) logoutBtn.addEventListener('click', function () {
    fetch('/api/chat/logout', { method: 'POST', credentials: 'same-origin' })
      .then(function () { location.reload(); })
      .catch(function () { location.reload(); });
  });

  /* ---- 홈 화면에 추가 (PWA 설치) ---- */
  var deferredPrompt = null;
  var installBtn = $('install-btn');
  var banner = $('install-banner');
  var standalone0 = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  window.addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault();
    deferredPrompt = e;
    if (standalone0) return;
    if (installBtn) installBtn.hidden = false;
    if (banner) banner.hidden = true;
  });
  function promptInstall() {
    if (!deferredPrompt) return;
    deferredPrompt.prompt();
    deferredPrompt.userChoice.finally(function () { deferredPrompt = null; if (banner) banner.hidden = true; if (installBtn) installBtn.hidden = true; });
  }
  if (installBtn) installBtn.addEventListener('click', promptInstall);
  var bannerBtn = $('banner-install');
  if (bannerBtn) bannerBtn.addEventListener('click', promptInstall);
  var bannerClose = $('banner-close');
  if (bannerClose) bannerClose.addEventListener('click', function () { if (banner) banner.hidden = true; });
  window.addEventListener('appinstalled', function () { if (banner) banner.hidden = true; if (installBtn) installBtn.hidden = true; });
  var standalone = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  if (standalone && banner) banner.hidden = true;
  // iOS Safari 는 beforeinstallprompt 가 없으니 안내 배너만 띄운다
  var isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);
  

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/chat/sw.js', { scope: '/chat' })
        .then(function (reg) { return reg.update(); })
        .catch(function () {});
    });
  }

  loadHistory();
  refreshAlertsCount();
})();
"""

SW_JS = r"""const CACHE = 'nas-ai-chat-v4';
const SHELL = ['/chat/style.css', '/chat/app.js', '/chat/icon.svg', '/chat/manifest.json'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.startsWith('/api/')) return;   // API 응답은 절대 캐시하지 않는다
  if (req.mode === 'navigate' || url.pathname === '/chat' || url.pathname === '/chat/') return; // 개인 HTML 도 캐시하지 않는다
  // 화면 코드(CSS/JS)는 네트워크 우선: 배포하면 캐시 버전을 안 올려도 바로 반영되고,
  // 오프라인일 때만 캐시로 떨어진다. 아이콘 등은 캐시 우선.
  const networkFirst = url.pathname === '/chat/style.css' || url.pathname === '/chat/app.js';
  if (networkFirst) {
    e.respondWith(
      fetch(req).then((res) => {
        if (res && res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(req, copy)); }
        return res;
      }).catch(() => caches.match(req))
    );
    return;
  }
  e.respondWith(
    caches.match(req).then((hit) => hit || fetch(req).then((res) => {
      if (res && res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(req, copy)); }
      return res;
    }))
  );
});
"""

MANIFEST = {
    "name": "NAS AI",
    "short_name": "NAS AI",
    "description": "우리 집 NAS AI 비서 — 가족이 각자 계정으로 대화해요",
    "lang": "ko",
    "dir": "ltr",
    "start_url": "/chat",
    "scope": "/chat",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#111114",
    "theme_color": "#111114",
    "icons": [
        {"src": "/chat/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/chat/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        {"src": "/chat/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
    ],
}

PAGE_HEAD = """<!doctype html><html lang="ko"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>NAS AI</title>
<meta name="description" content="우리 집 NAS AI 비서">
<meta name="theme-color" content="#111114">
<link rel="manifest" href="/chat/manifest.json">
<link rel="icon" type="image/svg+xml" href="/chat/icon.svg">
<link rel="apple-touch-icon" href="/chat/icon.svg">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="NAS AI">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="stylesheet" href="/chat/style.css">
</head>"""

PAGE_FOOT = '<script src="/chat/app.js" defer></script></body></html>'


def _login_html() -> str:
    return (
        PAGE_HEAD + '<body data-logged-in="0">'
        '<main class="login-wrap"><div class="login-card">'
        '<img src="/chat/icon.svg" class="logo" alt="NAS AI">'
        '<h1>NAS AI</h1><p class="sub muted">가족 AI 비서 · 아이디와 비밀번호로 로그인하세요</p>'
        '<div id="login-error" class="error" hidden></div>'
        '<form id="login-form" autocomplete="on">'
        '<label for="u">아이디</label>'
        '<input id="u" name="username" autocomplete="username" autocapitalize="none" autocorrect="off" required>'
        '<label for="p">비밀번호</label>'
        '<input id="p" name="password" type="password" autocomplete="current-password" required>'
        '<button type="submit" class="primary">로그인</button></form>'
        '<details class="token-login"><summary>토큰으로 로그인</summary>'
        '<form id="token-form"><label for="t">내 접속 토큰</label>'
        '<input id="t" name="token" type="password" autocomplete="off" autocapitalize="none" required>'
        '<button type="submit">토큰으로 로그인</button></form></details>'
        '<p class="hint">📲 폰 브라우저 메뉴에서 <b>‘홈 화면에 추가’</b>를 누르면 앱처럼 열려요. '
        '계정은 Claude 초대나 주인에게 받은 가족 아이디를 쓰세요.</p>'
        '</div></main>' + PAGE_FOOT
    )


def _svg(path: str) -> str:
    return ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + path + '</svg>')


_ICON_BELL = _svg('<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>')
_ICON_CHAT = _svg('<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>')
_ICON_MEMO = _svg('<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M16 13H8M16 17H8"/>')
_ICON_CAL = _svg('<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>')
_ICON_HELP = _svg('<circle cx="12" cy="12" r="10"/><path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>')
_ICON_GEAR = _svg('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h0a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h0a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v0a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>')


def _app_html(u: users.User) -> str:
    who = html.escape(u.name) + (" (주인)" if u.name == users.OWNER else " 님") + " · 로그인됨"
    name = html.escape(u.name)
    return (
        PAGE_HEAD + '<body data-logged-in="1">'
        '<div class="app">'
        '<header class="top">'
        '<div class="brand"><strong>NAS AI</strong>'
        '<span class="who"><span class="dot-on"></span>' + who + '</span></div>'
        '<div class="top-actions">'
        '<button id="reset-btn" class="ghost" type="button">새 대화</button>'
        '<button id="alerts-btn" class="ghost icon" type="button" aria-label="알림 목록">' + _ICON_BELL
        + '<span id="alerts-badge" class="alerts-badge" hidden></span></button>'
        '<button id="today-btn" class="ghost today" type="button">오늘</button>'
        '</div></header>'
        '<div id="install-banner" class="banner" hidden>'
        '<span>📲 홈 화면에 추가하면 앱처럼 바로 열려요.</span>'
        '<span><button id="banner-install" type="button">추가</button> '
        '<button id="banner-close" class="close" type="button" aria-label="닫기">×</button></span></div>'
        '<div id="alerts-panel" class="alerts-panel" hidden aria-label="알림 목록"></div>'
        '<main id="chat" class="chat">'
        '<div id="messages" class="messages" aria-live="polite"></div>'
        '<div id="empty" class="empty"><p class="hello">안녕하세요, ' + name + ' 님!</p>'
        '<p class="muted">무엇을 도와드릴까요? 아래 버튼을 누르거나 직접 물어보세요.</p></div>'
        '</main>'
        '<footer class="composer">'
        '<div id="quick" class="quick" aria-label="빠른 질문"></div>'
        '<div id="settings-panel" class="settings-panel" hidden>'
        '<button id="install-btn" class="ghost" type="button" hidden>📲 홈 화면에 추가</button>'
        '<button id="logout-btn" class="ghost" type="button">로그아웃</button>'
        '</div>'
        '<form id="chat-form" class="input-row">'
        '<textarea id="input" rows="1" placeholder="말씀하세요..." autocomplete="off" enterkeyhint="send"></textarea>'
        '<button id="send-btn" type="submit" class="send">보내기</button>'
        '</form></footer>'
        '<nav class="tabbar" aria-label="주 메뉴">'
        '<button id="tab-chat" class="tab active" type="button">' + _ICON_CHAT + '대화</button>'
        '<button id="tab-memo" class="tab" type="button">' + _ICON_MEMO + '메모</button>'
        '<button id="tab-calendar" class="tab" type="button">' + _ICON_CAL + '일정</button>'
        '<button id="help-btn" class="tab" type="button">' + _ICON_HELP + '도움말</button>'
        '<button id="tab-settings" class="tab" type="button">' + _ICON_GEAR + '설정</button>'
        '</nav></div>' + PAGE_FOOT
    )


async def chat_page(request: Request) -> Response:
    u = _session_user(request)
    body = _app_html(u) if u else _login_html()
    return HTMLResponse(body, headers=PAGE_HEADERS)


async def chat_manifest(request: Request) -> Response:
    return Response(
        json.dumps(MANIFEST, ensure_ascii=False),
        media_type="application/manifest+json",
        headers=STATIC_HEADERS,
    )


ASSETLINKS = '[{\n      "relation": ["delegate_permission/common.handle_all_urls"],\n      "target": {\n        "namespace": "android_app",\n        "package_name": "me.synology.guilpal.mcp.twa",\n        "sha256_cert_fingerprints": ["CE:C6:97:80:9D:64:F1:FE:83:3C:7D:E0:A1:57:8B:EE:40:4F:C3:BF:4B:CF:28:6C:7D:F2:92:23:41:22:08:A2"]\n      }\n    }]'


async def assetlinks(request: Request) -> Response:
    return Response(ASSETLINKS, media_type="application/json", headers=STATIC_HEADERS)


async def chat_icon(request: Request) -> Response:
    return Response(ICON_SVG, media_type="image/svg+xml", headers=STATIC_HEADERS)


def _icon_png(size: int):
    async def handler(request: Request) -> Response:
        return Response(base64.b64decode(ICON_PNG[size]), media_type="image/png", headers=STATIC_HEADERS)
    return handler
ICON_PNG = {
    192: "iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAIAAADdvvtQAAAEXUlEQVR4nO3dwXUbNxSGUSgnfbgkp4B0YDWQCtyASnABLsnpJAv60AxJySR/DvAwuHephYQDfPNIcUjp5cvnHw0e9cfoBTA3AREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERCRP0cvoKi3f/4++8rr129DVlKcCXTFZT3vfZEXn40/dUslRtEpE4iIgH658UHKY9kpAf10VxYaOhIQEQERERARAREREBEB/XTXy4NeSzwS0C83ZqGeUwIi4l7YFe+9Tmj2XDKBrrgainqu8n6g616/fnv7/un/X/t3zFJqM4GICIiIgIgIiIiAiAiIiICICIiIgIgIiIiAiAiIiICIzPd+oIub5Lvy+tdk9/ynCWjf3VyapaQJAlotnVP1Myod0MrpnKqcUd0n0eo5qrwVFSdQ5f0aq+AoKjeB1POBgptTK6CCG1RNtS0qFFC1rSmr1EYVCogZVQmo1FVVX53tKhFQne2YSJFNKxEQ8xofUJEraUYVtm58QExtcEAVrqGpDd9AE4iIgIiMDGj4+N2HsdtoAhEREBEBEREQEQERERARARHZ4d+Jvnzn+ahXSuqsZDu7Cui9Dy0cvt7z8OqsZGv7eQj77Udeun0mps5KOthJQDceSYeTq7OSPvYQ0F2HsenJ1VlJN9MH9MAxbHRydVbS0/QBMdbcAT18BT/90q+zks7mDojhBEREQEQERERAROYO6OGbSk+/G1VnJZ3NHRDDTR/QA1fwRhd9nZX0NH1A7c5j2PTM6qykmz0E1G4+jA5nVmclfewkoHbDkXQ7szor6WBX70g8HEyFN5LWWcnWdhXQQZ1DqrOS7eznIYwhBEREQEQERERARAREREBEBEREQEQERERARHZ4L+zM2R3NDven+v/EgUwgIgIiIiAi+w/o7CnI1n/MYKknQG2FgNjUigFtN4Rm/1stD1gioMvHkS1OeoV3QF9aIqCrntvQgrPnYJWArg6DZ5361e+zwvhp6wTUNmto5Xpaay9fPv8Y+OP7b/QHxdy1mGd9n9zYR8/93ws78/b908f/h6B9WMBvT2ud2XOwXEDtw4YOHr6mV6unDX8Ia0M3/YnDv84/BOpsxQl09N4n2B/4JssaP4FajTN4IKPhyx4+ftriE+jUsQZPk+9SYgI1p3K/CuOn1Xkhsch2zKLOdlUJiEkVCqjOVVVcqY0qFFArtjU1VduiWgG1ehtUSsHNqfJb2CW/l50qmM5BuQl0VHbL+qu8FXUn0NHKo6hyOgcTBHSwWkb10zmYJqCjfZc0SzdH8wVEKXWfRDMFAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQERERARAREREBEBEREQEQER+Q/HxirCH5/scwAAAABJRU5ErkJggg==",
    512: "iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAIAAAB7GkOtAAAMp0lEQVR4nO3d0XXWRhqAYdhDH5SxV1sDFJAOoIFUkAYoIQXQw15tF9DJXjiHOICN/VuaGc37PFc5BzAjofleST/Erz+8+/IKgJ5/zV4AAHMIAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABECQBAlAAARAkAQJQAAEQJAECUAABEvZm9ABjt0++/PfRDH//4c+RKYK7XH959mb0GGOGRuf8jJaBAANjfs0b/fTLA3gSAnd08+u+TAXblQ2C2dcj0P/DrwGoEgD0dO7U1gC0JABs6Y15rAPsRAHZz3qTWADYjAGzl7BmtAexEANjHmOmsAWxDAACiBIBNjLwx9xDAHgQAIEoA2MH4W3IPAWxAAACiBAAgSgC4vFlvY7wF4uoEACBKAACiBAAgSgAAogQAIEoAAKIEACBKAACiBIDL+/jHn6nfF44iAABRAgAQJQDsYPzbGO9/2IAAAEQJAJsYeUvu9p89CABAlACwjzE35m7/2YYAsJWzp7Ppz04EgN2cN6NNfzYjAGzojElt+rMfAWBPx85r058tCQDbOmpqm/7s6vWHd19mrwHO9en33277hUY/exMAKp6VAaOfgjezFwCj/Pu/f/3H//7z+M/5+P7rkAXBZAJAz7cSQJsPgQGiBAAgSgAAogQAIEoAAKIEACBKAACiBAAgSgAAogQAIEoAAKIEACBKAACiBAAgSgAAogQAIEoAAKIEACBKAACiBAAgSgAAogQAIEoAAKIEACBKAACiBAAgSgAAogQAIEoAAKIEACBKAACiBAAgSgAAogQAIEoAAKIEACBKAACiBAAg6vWHd19mr4ERPn1+O3sJXMnH919nL4HTCcCejHsOJwn7EYB9GPoMIwZ7EIDLM/eZSAkuTQAuzOhnETJwUQJwPeY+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",
}



async def chat_css(request: Request) -> Response:
    return Response(CSS, media_type="text/css; charset=utf-8", headers=STATIC_HEADERS)


async def chat_js(request: Request) -> Response:
    return Response(APP_JS, media_type="text/javascript; charset=utf-8", headers=STATIC_HEADERS)


async def chat_sw(request: Request) -> Response:
    # 서비스워커는 scope /chat 에서 동작하도록 Service-Worker-Allowed 도 함께 보낸다.
    return Response(SW_JS, media_type="text/javascript; charset=utf-8",
                    headers={**STATIC_HEADERS, "Service-Worker-Allowed": "/chat"})


# ---- API -------------------------------------------------------------------------


async def api_login(request: Request) -> Response:
    if not _wants_json(request):
        return _error(415, "unsupported_media_type", "Content-Type: application/json 으로 보내 주세요.")
    ip = _ip(request)
    wait = _limiter.retry_after(ip)
    if wait > 0:
        return _error(429, "too_many_attempts", "로그인 실패가 너무 많아요. 잠시 뒤에 다시 해 주세요.",
                      retry_after=int(wait) + 1)

    body, good = await _read_json(request)
    if not good or not isinstance(body, dict):
        return _error(400, "bad_request", "JSON 본문이 올바르지 않아요.")

    u: users.User | None = None
    account = ""
    token = body.get("token")
    if isinstance(token, str) and token.strip():
        given = token.strip()
        adm = admin.admin_token()
        if adm and hmac.compare_digest(given.encode(), adm.encode()):
            u = users.owner()
        else:
            u = users.by_token(given)
        err_msg = "토큰이 맞지 않아요."
    else:
        username = body.get("username", body.get("id", ""))
        password = body.get("password", "")
        account = username.strip() if isinstance(username, str) else ""
        if account and _limiter.is_blocked(ip, account):
            return _error(429, "too_many_attempts", "로그인 실패가 너무 많아요. 잠시 뒤에 다시 해 주세요.")
        if not isinstance(username, str) or not isinstance(password, str) or not username.strip() or not password:
            _limiter.record_failure(ip, account)
            return _error(400, "bad_request", "아이디와 비밀번호를 모두 입력해 주세요.")
        u = users.login(username, password)
        err_msg = "아이디 또는 비밀번호가 맞지 않아요."

    if u is None or u.active is False:
        _limiter.record_failure(ip, account)
        return _error(401, "invalid_credentials", err_msg)
    _limiter.record_success(ip, account)

    resp = _json({"ok": True, "user": _public_user(u)})
    _new_session(request, u, resp)
    return resp


async def api_me(request: Request) -> Response:
    u = _session_user(request)
    if u is None:
        return _error(401, "unauthorized", "로그인이 필요해요.")
    return _json({"ok": True, "user": _public_user(u)})


async def api_logout(request: Request) -> Response:
    tok = request.cookies.get(COOKIE, "")
    if tok:
        _drop(_hash(tok))
    resp = _json({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


def _recent_messages(session: str, limit: int = MAX_MESSAGES_KEEP) -> list[dict[str, Any]]:
    admin._ensure_chat()
    rows = db.conn().execute(
        "SELECT ts, role, text, engine FROM admin_chat_log WHERE session=? ORDER BY id DESC LIMIT ?",
        (session, limit),
    ).fetchall()
    out = []
    for r in reversed(rows):
        out.append({
            "role": "user" if r["role"] == "user" else "assistant",
            "text": r["text"],
            "engine": r["engine"] or "",
            "time": time.strftime("%H:%M", time.localtime(r["ts"])),
        })
    return out


async def api_history(request: Request) -> Response:
    u = _session_user(request)
    if u is None:
        return _error(401, "unauthorized", "로그인이 필요해요.")
    msgs = _recent_messages(_chat_session(u))
    return _json({"ok": True, "user": _public_user(u), "messages": msgs, "count": len(msgs)})


async def api_alerts_count(request: Request) -> Response:
    u = _session_user(request)
    if u is None:
        return _error(401, "unauthorized", "로그인이 필요해요.")
    return _json({"ok": True, "unread": notify.inbox_unread(u.name)})


async def api_alerts(request: Request) -> Response:
    u = _session_user(request)
    if u is None:
        return _error(401, "unauthorized", "로그인이 필요해요.")
    alerts = []
    for a in notify.inbox_list(u.name, include_read=True, limit=30):
        body = (a.get("body") or "").strip()
        alerts.append({
            "title": a.get("title") or "",
            "body": body[:200] + ("…" if len(body) > 200 else ""),
            "url": a.get("url") or "",
            "time": time.strftime("%m-%d %H:%M", time.localtime(a["ts"])),
            "read": bool(a.get("read")),
        })
    return _json({"ok": True, "unread": notify.inbox_unread(u.name), "alerts": alerts})


async def api_alerts_read(request: Request) -> Response:
    u = _session_user(request)
    if u is None:
        return _error(401, "unauthorized", "로그인이 필요해요.")
    notify.inbox_mark_read(u.name)
    return _json({"ok": True, "unread": 0})


async def api_message(request: Request) -> Response:
    u = _session_user(request)
    if u is None:
        return _error(401, "unauthorized", "로그인이 필요해요. 다시 로그인해 주세요.")

    session = _chat_session(u)

    if request.method == "DELETE":
        cleared = admin.reset_chat(session)
        return _json(admin._chat_reset_payload(session, cleared))

    if not _wants_json(request):
        return _error(415, "unsupported_media_type", "Content-Type: application/json 으로 보내 주세요.")
    body, good = await _read_json(request)
    if not good:
        return _error(400, "bad_request", "JSON 본문이 올바르지 않아요.")
    if not isinstance(body, dict):
        return _error(400, "bad_request", '{"message": "..."} 같은 JSON 객체가 필요해요.')

    reset_flag = body.get("reset")
    if reset_flag is not None and not isinstance(reset_flag, bool):
        return _error(400, "bad_request", "reset 은 true/false 여야 해요.")
    raw_msg = body.get("message")
    if raw_msg is not None and not isinstance(raw_msg, str):
        return _error(400, "bad_request", "message 는 문자열이어야 해요.")
    message = (raw_msg or "").strip()

    if reset_flag is True or message.replace(" ", "") == "/초기화":
        return _json(admin._chat_reset_payload(session, admin.reset_chat(session)))

    if not message:
        return _error(400, "bad_request", 'message 가 필요해요. 예) {"message": "오늘 날씨 어때?"}')
    if len(message) > admin.CHAT_MAX_CHARS:
        return _error(400, "bad_request", f"message 가 너무 길어요 (최대 {admin.CHAT_MAX_CHARS}자).")

    if session in _busy:
        return _error(409, "busy", "앞 질문에 아직 답하는 중이에요. 답이 오면 다시 보내 주세요.", session_id=session)

    history = admin.chat_history(session)
    _busy.add(session)
    t0 = time.monotonic()
    try:
        # 항상 로그인한 사람 자신의 권한(u)으로만 답한다 — 요청 본문의 user/session_id 는 무시.
        result = await asyncio.wait_for(
            agent.chat(u, history, message, free_first=True, surface="web"),
            timeout=admin.CHAT_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        return _error(504, "timeout", "답이 오래 걸려서 멈췄어요. 질문을 조금 좁혀서 다시 보내 주세요.",
                      session_id=session, elapsed_ms=int((time.monotonic() - t0) * 1000))
    except agent.AgentError as e:
        return _error(502, "agent_error", str(e), session_id=session,
                      elapsed_ms=int((time.monotonic() - t0) * 1000))
    except Exception as e:  # noqa: BLE001
        log.exception("웹 채팅 답 실패")
        return _error(500, "server_error", f"답하다가 문제가 생겼어요: {type(e).__name__}",
                      session_id=session, elapsed_ms=int((time.monotonic() - t0) * 1000))
    finally:
        _busy.discard(session)

    admin.chat_log(session, u.name, "user", message)
    admin.chat_log(session, u.name, "bot", result.reply, result.engine)
    return _json({
        "ok": True,
        "reply": result.reply,
        "model": result.model,
        "engine": result.engine,
        "tools_used": result.tools_used,
        "elapsed_ms": result.elapsed_ms,
        "session_id": session,
        "user": _public_user(u),
    })


# ---- 라우트 등록 -----------------------------------------------------------------


def register(mcp) -> None:
    mcp.custom_route("/chat", methods=["GET"])(chat_page)
    mcp.custom_route("/chat/manifest.json", methods=["GET"])(chat_manifest)
    mcp.custom_route("/chat/icon.svg", methods=["GET"])(chat_icon)
    mcp.custom_route("/.well-known/assetlinks.json", methods=["GET"])(assetlinks)
    mcp.custom_route("/chat/icon-192.png", methods=["GET"])(_icon_png(192))
    mcp.custom_route("/chat/icon-512.png", methods=["GET"])(_icon_png(512))
    mcp.custom_route("/chat/style.css", methods=["GET"])(chat_css)
    mcp.custom_route("/chat/app.js", methods=["GET"])(chat_js)
    mcp.custom_route("/chat/sw.js", methods=["GET"])(chat_sw)
    mcp.custom_route("/api/chat/login", methods=["POST"])(api_login)
    mcp.custom_route("/api/chat/me", methods=["GET"])(api_me)
    mcp.custom_route("/api/chat/logout", methods=["POST"])(api_logout)
    mcp.custom_route("/api/chat/history", methods=["GET"])(api_history)
    mcp.custom_route("/api/chat/alerts-count", methods=["GET"])(api_alerts_count)
    mcp.custom_route("/api/chat/alerts", methods=["GET"])(api_alerts)
    mcp.custom_route("/api/chat/alerts/read", methods=["POST"])(api_alerts_read)
    mcp.custom_route("/api/chat/message", methods=["POST", "DELETE"])(api_message)
