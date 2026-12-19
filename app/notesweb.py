"""/notes: 옵시디언 보관함 노트를 브라우저로 보고, 덧붙이고, 고치는 페이지.

옵시디언 앱 없이 폰·노트북 브라우저(피클 같은 AI 비서의 브라우저 포함)에서 쓴다.
MCP 계정으로 로그인하고, 'notes' 권한(또는 nas_files)이 있는 사람만. 지우기는 없고,
통째로 고치면 이전 내용은 보관함 .trash 에 남는다.
"""

from __future__ import annotations

import html
import re
import secrets
import time
from urllib.parse import quote

from markdown_it import MarkdownIt
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import obsidian, users
from .config import settings
from .nasfiles import NasError
from .ratelimit import LoginLimiter, client_ip

COOKIE = "notes_session"
SESSION_DAYS = 30
_sessions: dict[str, tuple[str, float, str]] = {}  # 토큰 → (사용자, 만료, csrf)
_limiter = LoginLimiter(limit=10, window=600.0)
_fails = _limiter  # 하위 호환 별칭 (clear() 로 초기화 가능)
_md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table").enable("strikethrough")
_WIKI = re.compile(r"\[\[([^\[\]|#]+)(?:#[^\[\]|]*)?(?:\|([^\[\]]+))?\]\]")
_TASK = re.compile(r"<li>\[( |x|X)\] ")

HEAD = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · 내 노트</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;background:#f6f7f9;
margin:0;color:#1f2328;line-height:1.6}}
main{{max-width:760px;margin:0 auto;padding:16px 18px 60px}}
header{{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}}
header a.home{{font-weight:700;color:#1f2328;text-decoration:none;font-size:18px}}
form.s{{flex:1;display:flex;gap:6px;min-width:200px}}
textarea{{width:100%;box-sizing:border-box;padding:10px;border:1px solid #d0d7de;border-radius:10px;font-size:15px;font-family:inherit}}
summary{{cursor:pointer;font-weight:600}}
input{{flex:1;padding:10px;border:1px solid #d0d7de;border-radius:10px;font-size:16px;box-sizing:border-box;width:100%}}
button{{padding:10px 14px;border:0;border-radius:10px;background:#7c5cff;color:#fff;font-size:15px;font-weight:600}}
.card{{background:#fff;border-radius:14px;padding:18px;box-shadow:0 2px 12px rgba(0,0,0,.06)}}
.list a{{display:block;padding:10px 4px;border-bottom:1px solid #eef0f2;color:#1f2328;text-decoration:none}}
.list small,.muted{{color:#6e7781;font-size:13px}}
table{{border-collapse:collapse;display:block;overflow-x:auto;font-size:14px}}
td,th{{border:1px solid #d0d7de;padding:6px 8px}} th{{background:#f6f8fa}}
a{{color:#6b4fe0}} code{{background:#f0f1f3;padding:1px 4px;border-radius:4px}}
pre{{background:#f0f1f3;padding:10px;border-radius:8px;overflow-x:auto}}
li.task{{list-style:none;margin-left:-20px}} .err{{background:#ffebe9;color:#cf222e;padding:10px;border-radius:8px}}
.hit{{color:#59636e;font-size:13px;margin:2px 0 0 4px}}
</style></head><body><main>"""
FOOT = "</main></body></html>"
HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'",
    "Referrer-Policy": "no-referrer",
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(HEAD.format(title=html.escape(title)) + body + FOOT, status_code=status, headers=HEADERS)


def _nav(q: str = "") -> str:
    return (f'<header><a class="home" href="/notes">📒 내 노트</a>'
            f'<form class="s" action="/notes" method="get"><input name="q" placeholder="노트 검색" value="{html.escape(q)}">'
            f'<button>찾기</button></form><a class="muted" href="/notes/logout">로그아웃</a></header>')


def _link(note: str) -> str:
    return "/notes/view?n=" + quote(note)


def render(text: str) -> str:
    def wiki(m: re.Match) -> str:
        target = m.group(1).strip()
        label = (m.group(2) or target).strip()
        return f"[{label}](<{_link(target)}>)"

    out = _md.render(_WIKI.sub(wiki, text))
    out = _TASK.sub(lambda m: '<li class="task">' + ("☑ " if m.group(1).lower() == "x" else "☐ "), out)
    return out


def _ip(request: Request) -> str:
    return client_ip(request)


def _user(request: Request):
    tok = request.cookies.get(COOKIE, "")
    s = _sessions.get(tok)
    if not s or s[1] < time.time():
        _sessions.pop(tok, None)
        return None
    u = users.owner() if s[0] == users.OWNER else users.get(s[0])
    return u if u and u.active is not False and u.can("notes") else None


def _csrf(request: Request) -> str:
    s = _sessions.get(request.cookies.get(COOKIE, ""))
    return s[2] if s else ""


def _csrf_ok(request: Request, form) -> bool:
    want = _csrf(request)
    return bool(want) and secrets.compare_digest(want, str(form.get("csrf", "")))


def _login_page(error: str = "", status: int = 200) -> HTMLResponse:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    body = ('<div class="card" style="max-width:360px;margin:40px auto"><h2 style="margin-top:0">📒 내 노트</h2>'
            '<p class="muted">MCP 아이디와 비밀번호로 로그인하세요.</p>' + err +
            '<form method="post" action="/notes/login">'
            '<p><input name="username" placeholder="아이디" autocomplete="username" autocapitalize="none" required></p>'
            '<p><input name="password" type="password" placeholder="비밀번호" autocomplete="current-password" required></p>'
            '<button style="width:100%">로그인</button></form></div>')
    return _page("로그인", body, status)


async def notes_login(request: Request) -> Response:
    ip = _ip(request)
    now = time.time()
    if _limiter.is_blocked(ip):
        return _login_page("로그인 실패가 너무 많아요. 잠시 뒤에 다시 해 주세요.", 429)
    form = await request.form()
    username = str(form.get("username", ""))
    if _limiter.is_blocked(ip, username):
        return _login_page("로그인 실패가 너무 많아요. 잠시 뒤에 다시 해 주세요.", 429)
    u = users.login(username, str(form.get("password", "")))
    if not u:
        _limiter.record_failure(ip, username)
        return _login_page("아이디 또는 비밀번호가 맞지 않아요.", 401)
    _limiter.record_success(ip, username)
    if not u.can("notes"):
        return _login_page("이 계정은 노트 권한이 없어요. 주인에게 노트 권한을 부탁하세요.", 403)
    for _tok, _s in list(_sessions.items()):  # 만료 세션 주기 정리
        if _s[1] < now:
            _sessions.pop(_tok, None)
    tok = secrets.token_urlsafe(32)
    _sessions[tok] = (u.name, now + SESSION_DAYS * 86400, secrets.token_urlsafe(16))
    r = RedirectResponse("/notes", status_code=303)
    r.set_cookie(COOKIE, tok, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                 secure=settings.public_url.startswith("https"), path="/notes")
    return r


async def notes_logout(request: Request) -> Response:
    _sessions.pop(request.cookies.get(COOKIE, ""), None)
    r = RedirectResponse("/notes", status_code=303)
    r.delete_cookie(COOKIE, path="/notes")
    return r


async def notes_home(request: Request) -> Response:
    if not _user(request):
        return _login_page()
    q = request.query_params.get("q", "").strip()
    try:
        if q:
            hits = obsidian.search(q, 50)
            rows = "".join(
                f'<a href="{html.escape(_link(h["note"]))}">📝 {html.escape(h["note"])}'
                + "".join(f'<div class="hit">· {html.escape(ln[:160])}</div>' for ln in h["lines"]) + "</a>"
                for h in hits) or '<p class="muted">찾는 내용이 든 노트가 없어요.</p>'
            title = f"'{html.escape(q)}' 검색 결과 {len(hits)}개"
        else:
            items = obsidian.list_notes("", 300)
            rows = "".join(
                f'<a href="{html.escape(_link(i["note"]))}">📝 {html.escape(i["note"])} '
                f'<small>{time.strftime("%m-%d %H:%M", time.localtime(i["mtime"]))}</small></a>'
                for i in items) or '<p class="muted">아직 노트가 없어요. Claude에게 "옵시디언에 정리해줘"라고 해 보세요.</p>'
            title = "최근 바뀐 노트"
    except NasError as e:
        return _page("오류", _nav(q) + f'<div class="err">{html.escape(str(e))}</div>', 500)
    new = ("" if q else
           f'<details class="card" style="margin-top:14px"><summary>➕ 새 노트</summary>'
           f'<form method="post" action="/notes/new"><input type="hidden" name="csrf" value="{_csrf(request)}">'
           '<p><input name="n" placeholder="노트 이름 (예: 쇼핑/로봇청소기 비교)" required></p>'
           '<p><textarea name="content" rows="8" placeholder="내용 (마크다운)"></textarea></p>'
           '<button>만들기</button></form></details>')
    return _page("내 노트", _nav(q) + f'<div class="card"><h3 style="margin-top:0">{title}</h3><div class="list">{rows}</div></div>' + new)


async def notes_view(request: Request) -> Response:
    if not _user(request):
        return _login_page()
    n = request.query_params.get("n", "")
    try:
        text = obsidian.read(n, 200_000)
    except NasError as e:
        return _page("없음", _nav() + f'<div class="err">{html.escape(str(e))}</div>', 404)
    c = _csrf(request)
    hn = html.escape(n)
    tools = (f'<details class="card" style="margin-top:14px" open><summary>✍️ 끝에 덧붙이기</summary>'
             f'<form method="post" action="/notes/append"><input type="hidden" name="csrf" value="{c}">'
             f'<input type="hidden" name="n" value="{hn}">'
             '<p><textarea name="content" rows="5" placeholder="덧붙일 내용"></textarea></p><button>덧붙이기</button></form></details>'
             f'<p><a href="/notes/edit?n={quote(n)}">✏️ 전체 고치기</a></p>')
    return _page(n, _nav() + f'<div class="card"><p class="muted">📝 {hn}</p>{render(text)}</div>' + tools)


async def notes_edit(request: Request) -> Response:
    if not _user(request):
        return _login_page()
    n = request.query_params.get("n", "")
    try:
        text = obsidian.read(n, 200_000)
    except NasError as e:
        return _page("없음", _nav() + f'<div class="err">{html.escape(str(e))}</div>', 404)
    body = (f'<div class="card"><p class="muted">✏️ {html.escape(n)} 고치기 (이전 내용은 휴지통 .trash 에 남아요)</p>'
            f'<form method="post" action="/notes/save"><input type="hidden" name="csrf" value="{_csrf(request)}">'
            f'<input type="hidden" name="n" value="{html.escape(n)}">'
            f'<p><textarea name="content" rows="24">{html.escape(text)}</textarea></p>'
            f'<button>저장</button> <a class="muted" href="{html.escape(_link(n))}">취소</a></form></div>')
    return _page(n, _nav() + body)


async def _post(request: Request, mode: str) -> Response:
    if not _user(request):
        return _login_page(status=401)
    form = await request.form()
    if not _csrf_ok(request, form):
        return _page("오류", _nav() + '<div class="err">페이지가 오래됐어요. 새로 고침 후 다시 해 주세요.</div>', 403)
    n = str(form.get("n", "")).strip()
    content = str(form.get("content", "")).replace("\r\n", "\n")
    if mode == "append" and not content.strip():
        return RedirectResponse(_link(n), status_code=303)
    try:
        obsidian.write(n, content, mode)
        p = obsidian.find(n)
        name = str(p.relative_to(obsidian.vault()))[:-3] if p else n
    except NasError as e:
        return _page("오류", _nav() + f'<div class="err">{html.escape(str(e))}</div>', 400)
    return RedirectResponse(_link(name), status_code=303)


async def notes_append(request: Request) -> Response:
    return await _post(request, "append")


async def notes_save(request: Request) -> Response:
    return await _post(request, "replace")


async def notes_new(request: Request) -> Response:
    return await _post(request, "new")
