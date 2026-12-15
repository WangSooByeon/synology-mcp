import asyncio

from app import notify, server, users


def test_inbox_and_badge(setting, data_dir):
    setting(telegram_bot_token="", telegram_chat_id="", ntfy_url="")
    asyncio.run(server.user_add("엄마", password="pass12345"))
    assert asyncio.run(notify.send("💸 가격 알림", "39,000원 (목표가 이하)", "https://x", user="엄마"))
    tok = users.current.set(users.get("엄마"))
    try:
        out = asyncio.run(server.memory_search(""))
        assert out.startswith("🔔 새 알림 1개")
        box = asyncio.run(server.my_alerts())
        assert "39,000원" in box
        assert not asyncio.run(server.memory_search("")).startswith("🔔")
        assert "39,000원" in asyncio.run(server.my_alerts(show_read=True))
    finally:
        users.current.reset(tok)
    # 주인에게는 엄마 알림이 안 보임
    assert "새 알림이 없어요" in asyncio.run(server.my_alerts())
