"""카카오톡 채널 챗봇 (카카오 i 오픈빌더 '스킬 서버').

가족 각자 채널과 1:1로 대화하고, 서로의 대화는 보이지 않는다. 처음 한 번은 Claude 앱에서
"카톡 챗봇 연결해줘"로 받은 6자리 코드를 채널에 "연결 123456"처럼 보내 계정과 이어 둔다.

오픈빌더는 5초 안에 답을 받아야 하므로, 블록에서 '콜백'을 켜 두면 먼저 "생각 중" 말풍선을 보내고
답이 나오면 callbackUrl(5분 동안 1번 쓸 수 있음)로 보낸다. 콜백이 꺼져 있으면 4초 안에 못 끝낸 답을
카톡 '나와의 채팅'(카톡 알림 연결된 사람) 또는 Claude 알림함으로 보낸다.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import secrets
import time
from urllib.parse import urlparse

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from . import agent, db, users
from .config import settings

log = logging.getLogger(__name__)

CODE_MINUTES = 10
HISTORY_TURNS = 8          # AI에게 넘기는 최근 대화 수 (질문+답 = 2)
HISTORY_HOURS = 12         # 이보다 오래된 대화는 새 대화로 봄
KEEP_DAYS = 60             # 대화 기록 보관 기간
QUICK_SECONDS = 4.0        # 콜백 없을 때 바로 답을 기다리는 시간
BUBBLE = 1000              # 카카오 simpleText 최대 글자 수
WAIT_TEXT = "생각 중이에요… 🤔 잠시만요!"

_codes: dict[str, tuple[str, float]] = {}       # 코드 -> (사용자, 만료)
_fails: dict[str, list[float]] = {}             # 카톡 사용자 키 -> 틀린 시각들
_busy: set[str] = set()
_tasks: set[asyncio.Task] = set()


# ---- 저장소 ---------------------------------------------------------------------

def _ensure() -> None:
    c = db.conn()
    c.execute("CREATE TABLE IF NOT EXISTS kakao_bot_users (bot_key TEXT PRIMARY KEY, user TEXT NOT NULL, linked REAL NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS kakao_chat_log (id INTEGER PRIMARY KEY, ts REAL NOT NULL, user TEXT NOT NULL,"
              " role TEXT NOT NULL, text TEXT NOT NULL, engine TEXT NOT NULL DEFAULT '')")
    c.execute("CREATE INDEX IF NOT EXISTS kakao_chat_log_user ON kakao_chat_log(user, ts)")


def enabled() -> bool:
    return bool(settings.kakao_skill_secret)


def skill_url() -> str:
    base = settings.public_url.rstrip("/") or "https://<NAS 주소>"
    return f"{base}/kakao/skill/{settings.kakao_skill_secret or '<KAKAO_SKILL_SECRET>'}"


def new_code(user: str) -> str:
    now = time.time()
    for k, (_, exp) in list(_codes.items()):
        if exp < now or _codes[k][0] == user:
            _codes.pop(k, None)
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        if code not in _codes:
            break
    _codes[code] = (user, now + CODE_MINUTES * 60)
    return code


def user_for(bot_key: str) -> users.User | None:
    _ensure()
    row = db.conn().execute("SELECT user FROM kakao_bot_users WHERE bot_key=?", (bot_key,)).fetchone()
    return users.get(row["user"]) if row else None


def linked_count(user: str) -> int:
    _ensure()
    return db.conn().execute("SELECT COUNT(*) FROM kakao_bot_users WHERE user=?", (user,)).fetchone()[0]


def unlink_user(user: str) -> int:
    _ensure()
    return db.conn().execute("DELETE FROM kakao_bot_users WHERE user=?", (user,)).rowcount


def _link(bot_key: str, code: str) -> str:
    now = time.time()
    fails = [t for t in _fails.get(bot_key, []) if t > now - 3600]
    if len(fails) >= 5:
        return "코드를 여러 번 틀려서 1시간 동안 막혔어요. 잠시 후 다시 해 주세요."
    item = _codes.get(code)
    if not item or item[1] < now:
        _fails[bot_key] = fails + [now]
        return "코드가 맞지 않거나 시간이 지났어요 (10분). Claude 앱에서 \"카톡 챗봇 연결해줘\"로 새 코드를 받아 주세요."
    _codes.pop(code, None)
    _fails.pop(bot_key, None)
    _ensure()
    db.conn().execute("INSERT OR REPLACE INTO kakao_bot_users(bot_key, user, linked) VALUES (?,?,?)", (bot_key, item[0], now))
    name = settings.owner_id if item[0] == users.OWNER else item[0]
    return (f"✅ {name} 님 계정과 연결됐어요!\n이제 여기서 편하게 물어보세요.\n"
            "예) \"제주 애월 맛집 찾아줘\", \"이거 기억해줘\", \"추적 중인 상품 보여줘\"\n"
            "다른 가족은 이 대화를 볼 수 없어요. (대화 기록은 NAS에 60일 보관돼요)")


def log_msg(user: str, role: str, text: str, engine: str = "") -> None:
    _ensure()
    c = db.conn()
    c.execute("INSERT INTO kakao_chat_log(ts, user, role, text, engine) VALUES (?,?,?,?,?)",
              (time.time(), user, role, text[:6000], engine))
    if secrets.randbelow(50) == 0:
        c.execute("DELETE FROM kakao_chat_log WHERE ts < ?", (time.time() - KEEP_DAYS * 86400,))


def history(user: str) -> list[dict]:
    """최근 대화 (마지막 '새 대화' 이후, HISTORY_HOURS 안). AI에게 넘길 {role, content} 목록."""
    _ensure()
    rows = db.conn().execute(
        "SELECT role, text FROM kakao_chat_log WHERE user=? AND ts > ? ORDER BY id DESC LIMIT ?",
        (user, time.time() - HISTORY_HOURS * 3600, HISTORY_TURNS),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        if r["role"] == "reset":
            break
        out.append({"role": "assistant" if r["role"] == "bot" else "user", "content": r["text"]})
    out.reverse()
    while out and out[0]["role"] != "user":  # 첫 메시지는 사용자 것이어야 함
        out.pop(0)
    return out


def recent_log(user: str, limit: int = 30, days: int = 7) -> list[dict]:
    _ensure()
    rows = db.conn().execute(
        "SELECT ts, role, text, engine FROM kakao_chat_log WHERE user=? AND ts > ? AND role != 'reset' ORDER BY id DESC LIMIT ?",
        (user, time.time() - days * 86400, limit),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def used_today(user: str) -> int:
    _ensure()
    start = agent._now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return db.conn().execute("SELECT COUNT(*) FROM kakao_chat_log WHERE user=? AND role='user' AND ts >= ?",
                             (user, start)).fetchone()[0]


# ---- 카카오 응답 모양 --------------------------------------------------------------

def bubbles(text: str, n: int = 3) -> list[str]:
    """긴 답을 말풍선 최대 n개(각 1000자)로 나눔. 넘치면 끝을 자르고 알려 줌."""
    text = text.strip() or "(빈 답)"
    parts: list[str] = []
    rest = text
    while rest and len(parts) < n:
        if len(rest) <= BUBBLE:
            parts.append(rest)
            rest = ""
            break
        cut = rest.rfind("\n", 0, BUBBLE)
        if cut < BUBBLE // 2:
            cut = BUBBLE
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        tail = "\n…(너무 길어서 잘랐어요. \"이어서\"라고 보내 주세요)"
        parts[-1] = parts[-1][: BUBBLE - len(tail)] + tail
    return parts


def reply(text: str, quick: list[str] | None = None) -> dict:
    tmpl: dict = {"outputs": [{"simpleText": {"text": t}} for t in bubbles(text)]}
    if quick:
        tmpl["quickReplies"] = [{"label": q[:14], "action": "message", "messageText": q} for q in quick]
    return {"version": "2.0", "template": tmpl}


def _callback_ok(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and (host == "kakao.com" or host.endswith(".kakao.com"))


# ---- 대화 처리 --------------------------------------------------------------------

HELP = ("💬 이렇게 써 보세요\n"
        "- 그냥 물어보면 돼요: \"로봇청소기 추천해줘\", \"내일 부산 날씨\"\n"
        "- \"이거 기억해줘: ...\" / \"내가 전에 뭐 찾았지?\"\n"
        "- \"추적 중인 상품 보여줘\", \"새 알림 있어?\"\n"
        "- 새 대화 : 앞 얘기 잊고 새로 시작\n"
        "- 사용량 : 이번 달 사용량\n"
        "- 연결 끊기 : 이 카톡과 계정 연결 해제")
NOT_LINKED = ("안녕하세요! 👋 먼저 계정을 연결해 주세요.\n"
              "1) Claude 앱에서 \"카톡 챗봇 연결해줘\"라고 말하면 6자리 코드가 나와요.\n"
              "2) 여기에 \"연결 123456\"처럼 보내 주세요.\n"
              "(계정이 없으면 주인에게 초대 링크를 부탁하세요)")


async def _answer(user: users.User, text: str) -> str:
    hist = history(user.name)
    log_msg(user.name, "user", text)
    try:
        out, engine = await asyncio.wait_for(agent.answer(user, hist, text), timeout=270)
    except asyncio.TimeoutError:
        out, engine = "시간이 너무 오래 걸려서 멈췄어요. 질문을 조금 좁혀서 다시 보내 주세요.", "error"
    except agent.AgentError as e:
        out, engine = f"⚠️ {e}", "error"
    except Exception as e:  # noqa: BLE001
        log.exception("챗봇 답 실패")
        out, engine = f"⚠️ 답하다가 문제가 생겼어요: {type(e).__name__}", "error"
    if engine != "error":
        log_msg(user.name, "bot", out, engine)
    return out


async def _post_callback(url: str, payload: dict) -> None:
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(url, json=payload)
        if r.status_code >= 400:
            log.warning("카카오 콜백 실패 %s: %s", r.status_code, r.text[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("카카오 콜백 보내기 실패: %s", e)


async def _deliver_late(user: users.User, text: str) -> None:
    """콜백을 못 쓰는 경우: 카톡 '나와의 채팅' → 안 되면 Claude 알림함."""
    from . import kakaotalk, notify

    try:
        if kakaotalk.available() and kakaotalk.linked(user.name):
            await kakaotalk.send(user.name, "💬 챗봇 답변", text)
            return
    except Exception as e:  # noqa: BLE001
        log.warning("늦은 답 카톡 보내기 실패: %s", e)
    await notify.send("💬 카톡 챗봇 답변", text, user=user.name, kakao=False)


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


async def handle(bot_key: str, text: str, callback_url: str = "") -> dict:
    text = (text or "").strip()[:2000]
    if not bot_key:
        return reply("사용자 정보를 받지 못했어요.")
    m = re.fullmatch(r"(?:연결|인증|코드)\s*[:：]?\s*(\d{6})", text)
    if m:
        return reply(_link(bot_key, m.group(1)))
    user = user_for(bot_key)
    if not user:
        return reply(NOT_LINKED)
    plain = text.replace(" ", "")
    if plain in ("연결끊기", "연결해제", "연결끊어줘"):
        _ensure()
        db.conn().execute("DELETE FROM kakao_bot_users WHERE bot_key=?", (bot_key,))
        return reply("연결을 끊었어요. 다시 쓰려면 새 코드로 연결해 주세요.")
    if plain in ("도움말", "사용법", "help", "뭘할수있어?", "뭘할수있어"):
        return reply(HELP, ["새 대화", "사용량"])
    if plain in ("새대화", "처음부터", "리셋"):
        log_msg(user.name, "reset", "")
        return reply("🆕 새 대화를 시작할게요. 무엇을 도와드릴까요?")
    if plain in ("사용량", "얼마썼어?", "얼마썼어"):
        lines = agent.usage_lines(None if user.name == users.OWNER else user.name) or ["아직 없어요."]
        cap = f"\nClaude 이번 달 한도: ${settings.claude_monthly_usd:g} 중 약 ${agent.claude_spent():.2f}" \
            if user.name == users.OWNER and settings.anthropic_api_key else ""
        return reply("📊 이번 달 사용량\n" + "\n".join(lines) + cap)
    if not text:
        return reply("글자로 보내 주세요. (사진·이모티콘은 아직 못 읽어요)")
    if settings.kakao_daily_limit and used_today(user.name) >= settings.kakao_daily_limit:
        return reply(f"오늘은 {settings.kakao_daily_limit}번을 다 썼어요. 내일 다시 이용해 주세요. 🙏")
    if user.name in _busy:
        return reply("앞 질문에 아직 답하는 중이에요. 답이 오면 다시 보내 주세요. ⏳")

    async def work() -> str:
        _busy.add(user.name)
        try:
            return await _answer(user, text)
        finally:
            _busy.discard(user.name)

    if callback_url and _callback_ok(callback_url):
        async def run_cb():
            out = await work()
            await _post_callback(callback_url, reply(out))

        _spawn(run_cb())
        return {"version": "2.0", "useCallback": True, "data": {"text": WAIT_TEXT}}

    task = _spawn(work())
    done, _ = await asyncio.wait({task}, timeout=QUICK_SECONDS)
    if done:
        return reply(task.result())

    async def late():
        try:
            await _deliver_late(user, await task)
        except Exception as e:  # noqa: BLE001
            log.warning("늦은 답 전달 실패: %s", e)

    _spawn(late())
    return reply("답이 조금 오래 걸려요. ⏳ 다 되면 카톡 '나와의 채팅'(카톡 알림 연결 시)이나 Claude 알림함으로 보내 드릴게요.")


async def skill(request: Request) -> Response:
    secret = request.path_params.get("secret", "")
    if not settings.kakao_skill_secret or not hmac.compare_digest(secret.encode(), settings.kakao_skill_secret.encode()):
        return PlainTextResponse("Not Found", status_code=404)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(reply("요청을 읽지 못했어요."), status_code=200)
    ur = body.get("userRequest") or {}
    u = ur.get("user") or {}
    bot_key = str(u.get("id") or (u.get("properties") or {}).get("botUserKey") or "").strip()
    out = await handle(bot_key, str(ur.get("utterance") or ""), str(ur.get("callbackUrl") or ""))
    return JSONResponse(out)
