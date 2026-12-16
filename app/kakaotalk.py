"""카카오톡 '나에게 보내기'로 알림: 사람마다 카카오 로그인으로 한 번 연결해 두면 각자 카톡으로 알림이 간다."""

from __future__ import annotations

import html
import json
import logging
import secrets
import time

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import db
from .config import settings

log = logging.getLogger(__name__)
AUTH = "https://kauth.kakao.com"
API = "https://kapi.kakao.com"
_states: dict[str, tuple[str, float]] = {}  # state -> (user, 만료)



def _ensure_table() -> None:
    db.conn().execute(
        "CREATE TABLE IF NOT EXISTS kakao_tokens (user TEXT PRIMARY KEY, access TEXT NOT NULL, access_exp REAL NOT NULL,"
        " refresh TEXT NOT NULL, refresh_exp REAL NOT NULL, linked REAL NOT NULL)"
    )


class KakaoError(RuntimeError):
    pass


def available() -> bool:
    return bool(settings.kakao_rest_key and settings.public_url)


def redirect_uri() -> str:
    return f"{settings.public_url.rstrip('/')}/kakao/callback"


def start_url(user: str) -> str:
    now = time.time()
    for k, (_, exp) in list(_states.items()):
        if exp < now:
            _states.pop(k, None)
    state = secrets.token_urlsafe(16)
    _states[state] = (user, now + 15 * 60)
    return f"{settings.public_url.rstrip('/')}/kakao/start?state={state}"


def linked(user: str) -> bool:
    _ensure_table()
    return db.conn().execute("SELECT 1 FROM kakao_tokens WHERE user=?", (user,)).fetchone() is not None


def unlink(user: str) -> bool:
    _ensure_table()
    return db.conn().execute("DELETE FROM kakao_tokens WHERE user=?", (user,)).rowcount > 0


def _save(user: str, tok: dict, old: dict | None = None) -> None:
    now = time.time()
    refresh = tok.get("refresh_token") or (old or {}).get("refresh", "")
    refresh_exp = now + tok["refresh_token_expires_in"] if tok.get("refresh_token_expires_in") else (old or {}).get("refresh_exp", now + 50 * 86400)
    _ensure_table()
    db.conn().execute(
        "INSERT OR REPLACE INTO kakao_tokens(user, access, access_exp, refresh, refresh_exp, linked) VALUES (?,?,?,?,?,?)",
        (user, tok["access_token"], now + int(tok.get("expires_in", 3600)) - 120, refresh, refresh_exp,
         (old or {}).get("linked", now)),
    )


def _token_form(extra: dict) -> dict:
    form = {"client_id": settings.kakao_rest_key, **extra}
    if settings.kakao_client_secret:
        form["client_secret"] = settings.kakao_client_secret
    return form


async def _access(user: str, client: httpx.AsyncClient) -> str:
    _ensure_table()
    row = db.conn().execute("SELECT * FROM kakao_tokens WHERE user=?", (user,)).fetchone()
    if not row:
        raise KakaoError("카톡 알림이 연결돼 있지 않아요.")
    row = dict(row)
    if row["access_exp"] > time.time():
        return row["access"]
    if row["refresh_exp"] < time.time():
        unlink(user)
        raise KakaoError("카톡 연결이 만료됐어요. \"카톡 알림 연결해줘\"로 다시 연결해 주세요.")
    r = await client.post(f"{AUTH}/oauth/token", data=_token_form({"grant_type": "refresh_token", "refresh_token": row["refresh"]}))
    if r.status_code != 200:
        if r.status_code in (400, 401):
            unlink(user)
        raise KakaoError(f"카톡 연결을 새로 고치지 못했어요: {r.text[:150]}")
    _save(user, r.json(), row)
    return r.json()["access_token"]


MAX_PARTS = 8  # 긴 글은 카톡 글자 수 제한(200자) 때문에 나눠 보냄


def _split(text: str, size: int = 190, parts: int = MAX_PARTS) -> list[str]:
    """줄 단위로 size 글자 이하 조각으로 나눈다. 너무 길면 parts 개에서 자르고 '…(이하 생략)'."""
    chunks: list[str] = []
    cur = ""
    for line in text.splitlines() or [""]:
        while len(line) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:size])
            line = line[size:]
        if cur and len(cur) + 1 + len(line) > size:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur.strip():
        chunks.append(cur)
    chunks = [c for c in chunks if c.strip()] or [text[:size]]
    if len(chunks) > parts:
        chunks = chunks[:parts]
        chunks[-1] = chunks[-1][: size - 10] + "\n…(이하 생략)"
    if len(chunks) > 1:
        n = len(chunks)
        chunks = [f"({i}/{n}) {c}"[:200] for i, c in enumerate(chunks, 1)]
    return chunks


async def send(user: str, title: str, body: str, url: str = "") -> None:
    text = f"{title}\n{body}" + (f"\n{url}" if url else "")
    link = settings.public_url.rstrip("/") or "https://www.kakao.com"
    async with httpx.AsyncClient(timeout=15) as c:
        token = await _access(user, c)
        for part in _split(text):
            tmpl = {"object_type": "text", "text": part, "link": {"web_url": url or link, "mobile_web_url": url or link},
                    "button_title": "자세히 보기"}
            r = await c.post(f"{API}/v2/api/talk/memo/default/send", headers={"Authorization": f"Bearer {token}"},
                             data={"template_object": json.dumps(tmpl, ensure_ascii=False)})
            if r.status_code == 401:
                unlink(user)
                raise KakaoError("카톡 연결이 풀렸어요. \"카톡 알림 연결해줘\"로 다시 연결해 주세요.")
            if r.status_code == 403:
                raise KakaoError("카카오 앱 설정에서 '카카오톡 메시지 전송(talk_message)' 동의항목을 켜 주세요.")
            if r.status_code >= 400:
                raise KakaoError(f"카톡 보내기 실패 {r.status_code}: {r.text[:150]}")


# ---- 연결 페이지 -----------------------------------------------------------------

_PAGE = ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
         'initial-scale=1"><title>카톡 알림 연결</title></head><body style="font-family:-apple-system,\'Apple SD Gothic Neo\','
         'sans-serif;padding:40px 24px;text-align:center"><h2>{title}</h2><p>{msg}</p></body></html>')


def _page(title: str, msg: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), msg=html.escape(msg)), status_code=status,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def start(request: Request) -> Response:
    state = request.query_params.get("state", "")
    if state not in _states or _states[state][1] < time.time():
        return _page("링크가 만료됐어요", "Claude에게 \"카톡 알림 연결해줘\"라고 다시 말해 주세요.", 400)
    from urllib.parse import urlencode

    q = urlencode({"client_id": settings.kakao_rest_key, "redirect_uri": redirect_uri(), "response_type": "code",
                   "scope": "talk_message", "state": state})
    return RedirectResponse(f"{AUTH}/oauth/authorize?{q}", status_code=302)


async def callback(request: Request) -> Response:
    state = request.query_params.get("state", "")
    item = _states.pop(state, None)
    if not item or item[1] < time.time():
        return _page("링크가 만료됐어요", "Claude에게 \"카톡 알림 연결해줘\"라고 다시 말해 주세요.", 400)
    user = item[0]
    if request.query_params.get("error"):
        return _page("연결을 취소했어요", "카톡 알림을 받으려면 '카카오톡 메시지 전송'에 동의해 주세요.", 400)
    code = request.query_params.get("code", "")
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{AUTH}/oauth/token", data=_token_form({"grant_type": "authorization_code", "code": code,
                                                                   "redirect_uri": redirect_uri()}))
    if r.status_code != 200:
        log.warning("카카오 토큰 실패: %s", r.text[:300])
        hint = "카카오 앱의 Client Secret 설정(KAKAO_CLIENT_SECRET)과 Redirect URI를 확인해 주세요."
        return _page("연결 실패", f"{hint} ({r.status_code})", 400)
    _save(user, r.json())
    try:
        await send(user, "✅ 카톡 알림 연결 완료", "이제 가격 알림 등이 여기로 와요.")
    except KakaoError as e:
        return _page("연결은 됐는데 메시지를 못 보냈어요", str(e), 200)
    return _page("✅ 카톡 알림 연결 완료!", "카카오톡 '나와의 채팅'에 시험 메시지를 보냈어요. 이 창은 닫아도 돼요.")
