"""알림 보내기: 텔레그램 봇 또는 ntfy (둘 다 선택)."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

import httpx

from .config import settings

log = logging.getLogger(__name__)


def _targets(user: str) -> tuple[str, str]:
    """(텔레그램 chat id, ntfy 주소). 주인은 .env 값, 다른 사람은 각자 등록한 값."""
    if user == "owner":
        return settings.telegram_chat_id, settings.ntfy_url
    from . import users

    u = users.get(user)
    return (u.telegram_chat_id, u.ntfy_url) if u else ("", "")


def configured(user: str | None = None) -> bool:
    from .users import me

    chat, ntfy = _targets(user or me().name)
    return bool((settings.telegram_bot_token and chat) or ntfy)


# ---- Claude 안 알림함 (텔레그램·ntfy가 없어도 Claude에서 확인) ----


def inbox_add(user: str, title: str, body: str, url: str = "") -> None:
    import time as _t

    from . import db

    c = db.conn()
    c.execute("INSERT INTO alerts(user, ts, title, body, url) VALUES (?,?,?,?,?)", (user, _t.time(), title, body, url))
    c.execute("DELETE FROM alerts WHERE user=? AND ts < ?", (user, _t.time() - 90 * 86400))


def inbox_unread(user: str) -> int:
    from . import db

    return db.conn().execute("SELECT COUNT(*) FROM alerts WHERE user=? AND read=0", (user,)).fetchone()[0]


def inbox_list(user: str, include_read: bool = False, limit: int = 20) -> list[dict]:
    from . import db

    q = "SELECT * FROM alerts WHERE user=?" + ("" if include_read else " AND read=0") + " ORDER BY ts DESC LIMIT ?"
    return [dict(r) for r in db.conn().execute(q, (user, limit)).fetchall()]


def inbox_mark_read(user: str) -> None:
    from . import db

    db.conn().execute("UPDATE alerts SET read=1 WHERE user=? AND read=0", (user,))


async def send(title: str, body: str, url: str = "", user: str = "owner", kakao: bool = True) -> bool:
    ok = False
    try:
        inbox_add(user, title, body, url)
        ok = True
    except Exception as e:  # noqa: BLE001
        log.warning("알림함 저장 실패: %s", e)
    try:
        from . import kakaotalk

        if kakao and kakaotalk.available() and kakaotalk.linked(user):
            await kakaotalk.send(user, title, body, url)
    except Exception as e:  # noqa: BLE001
        log.warning("카톡 알림 실패: %s", e)
    chat_id, ntfy_url = _targets(user)
    async with httpx.AsyncClient(timeout=10) as c:
        if settings.telegram_bot_token and chat_id:
            try:
                r = await c.post(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": f"{title}\n{body}\n{url}".strip(),
                        "disable_web_page_preview": False,
                    },
                )
                ok = ok or r.is_success
            except Exception as e:  # noqa: BLE001
                log.warning("텔레그램 알림 실패: %s: %s", type(e).__name__, e)
        if ntfy_url:
            try:
                # JSON 방식으로 보내야 한글 제목이 깨지지 않음
                u = urlparse(ntfy_url)
                payload = {"topic": u.path.strip("/"), "title": title, "message": body}
                if url:
                    payload["click"] = url
                r = await c.post(f"{u.scheme}://{u.netloc}/", json=payload)
                ok = ok or r.is_success
            except Exception as e:  # noqa: BLE001
                log.warning("ntfy 알림 실패: %s", e)
    return ok


_TOKEN_RE = __import__("re").compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")


def _telegram_problem() -> str:
    """설정 값 자체가 이상한지 (토큰과 chat id를 바꿔 넣은 경우 등)."""
    tok, cid = settings.telegram_bot_token, settings.telegram_chat_id
    if not tok:
        return "TELEGRAM_BOT_TOKEN이 비어 있어요."
    if _TOKEN_RE.match(cid or ""):
        return "TELEGRAM_CHAT_ID 자리에 봇 토큰이 들어가 있어요. 두 값을 서로 바꿔 넣은 것 같아요."
    if not _TOKEN_RE.match(tok):
        return ("TELEGRAM_BOT_TOKEN 모양이 이상해요. BotFather가 준 '숫자:영문긴글자' 전체를 넣어야 해요 "
                "(봇 이름이나 @아이디가 아니에요).")
    return ""


async def telegram_updates() -> list[dict]:
    """봇에게 최근 메시지를 보낸 사람들의 chat id (가족 등록용)."""
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"https://api.telegram.org/bot{settings.telegram_bot_token}/getUpdates")
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or f"HTTP {r.status_code}")
    seen: dict[str, dict] = {}
    for up in data.get("result", []):
        msg = up.get("message") or up.get("edited_message") or {}
        ch = msg.get("chat") or {}
        if ch.get("id") is not None:
            name = " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x) or ch.get("title") or ""
            seen[str(ch["id"])] = {"chat_id": str(ch["id"]), "name": name, "username": ch.get("username") or "",
                                   "text": (msg.get("text") or "")[:30]}
    return list(seen.values())


async def test(user: str = "owner") -> list[str]:
    """텔레그램·ntfy에 시험 알림을 보내고 채널별 결과를 쉬운 말로."""
    out = []
    chat_id, ntfy_url = _targets(user)
    async with httpx.AsyncClient(timeout=20) as c:
        if not settings.telegram_bot_token and not chat_id:
            out.append("ℹ️ 텔레그램: 설정 없음")
        else:
            prob = _telegram_problem() if user == "owner" else ("" if settings.telegram_bot_token else "봇 토큰이 없어요 (주인 설정)")
            if prob:
                out.append(f"❌ 텔레그램: {prob}")
            elif not chat_id:
                out.append("❌ 텔레그램: chat id가 없어요.")
            else:
                try:
                    r = await c.post(f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                                     json={"chat_id": chat_id, "text": "✅ 알림 시험: 텔레그램 연결 성공!"})
                    try:
                        d = r.json()
                    except ValueError:
                        d = {"description": r.text[:150]}
                    if d.get("ok"):
                        out.append("✅ 텔레그램: 보냄 (폰에서 확인하세요)")
                    elif r.status_code in (401, 404):
                        out.append("❌ 텔레그램: 봇 토큰이 틀렸어요. BotFather에서 받은 토큰 전체를 다시 넣어 주세요.")
                    elif "chat not found" in (d.get("description") or ""):
                        out.append("❌ 텔레그램: chat id가 틀렸거나, 아직 봇에게 먼저 말을 걸지 않았어요. "
                                   "텔레그램에서 봇을 찾아 '시작(/start)'을 누른 뒤 다시 해 보세요.")
                    else:
                        out.append(f"❌ 텔레그램: HTTP {r.status_code} {d.get('description') or ''}".rstrip())
                except httpx.TimeoutException:
                    out.append("❌ 텔레그램: NAS에서 텔레그램 서버(api.telegram.org)에 연결이 안 돼요 (시간 초과). "
                               "AdGuard·방화벽·공유기에서 api.telegram.org가 막혔는지 확인하세요.")
                except httpx.ConnectError as e:
                    out.append(f"❌ 텔레그램: 텔레그램 서버에 연결 실패 ({type(e).__name__}: {e or '이름 찾기/연결 거부'}). "
                               "AdGuard·방화벽에서 api.telegram.org가 막혔는지 확인하세요.")
                except Exception as e:  # noqa: BLE001
                    out.append(f"❌ 텔레그램: {type(e).__name__}: {e or '(자세한 내용 없음)'}")
        if ntfy_url:
            try:
                u = urlparse(ntfy_url)
                r = await c.post(f"{u.scheme}://{u.netloc}/", json={"topic": u.path.strip("/"), "title": "알림 시험",
                                                                     "message": "✅ ntfy 연결 성공!"})
                out.append("✅ ntfy: 보냄" if r.is_success else f"❌ ntfy: HTTP {r.status_code}")
            except Exception as e:  # noqa: BLE001
                out.append(f"❌ ntfy: {type(e).__name__}: {e or '(자세한 내용 없음)'}")
        else:
            out.append("ℹ️ ntfy: 설정 없음")
    from . import kakaotalk

    if kakaotalk.available() and kakaotalk.linked(user):
        try:
            await kakaotalk.send(user, "✅ 알림 시험", "카톡 연결 성공!")
            out.append("✅ 카톡: 보냄 (나와의 채팅 확인)")
        except Exception as e:  # noqa: BLE001
            out.append(f"❌ 카톡: {e}")
    else:
        out.append("ℹ️ 카톡: 연결 안 됨 (\"카톡 알림 연결해줘\")")
    out.append("✅ Claude 알림함: 항상 저장돼요 (\"새 알림 있어?\")")
    return out
