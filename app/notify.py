"""알림 보내기: 텔레그램 봇 또는 ntfy (둘 다 선택)."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

import httpx

from .config import settings

log = logging.getLogger(__name__)


def configured() -> bool:
    return bool((settings.telegram_bot_token and settings.telegram_chat_id) or settings.ntfy_url)


async def send(title: str, body: str, url: str = "") -> bool:
    ok = False
    async with httpx.AsyncClient(timeout=10) as c:
        if settings.telegram_bot_token and settings.telegram_chat_id:
            try:
                r = await c.post(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                    json={
                        "chat_id": settings.telegram_chat_id,
                        "text": f"{title}\n{body}\n{url}".strip(),
                        "disable_web_page_preview": False,
                    },
                )
                ok = ok or r.is_success
            except Exception as e:  # noqa: BLE001
                log.warning("텔레그램 알림 실패: %s", e)
        if settings.ntfy_url:
            try:
                # JSON 방식으로 보내야 한글 제목이 깨지지 않음
                u = urlparse(settings.ntfy_url)
                payload = {"topic": u.path.strip("/"), "title": title, "message": body}
                if url:
                    payload["click"] = url
                r = await c.post(f"{u.scheme}://{u.netloc}/", json=payload)
                ok = ok or r.is_success
            except Exception as e:  # noqa: BLE001
                log.warning("ntfy 알림 실패: %s", e)
    return ok
