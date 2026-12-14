import asyncio

from app import notify


def test_swapped_telegram_values(setting):
    setting(telegram_bot_token="mybot_alerts", telegram_chat_id="1234567890:AAEabcdefghijklmnopqrstuvwxyz0123456")
    assert "바꿔" in notify._telegram_problem()
    setting(telegram_bot_token="@mybot", telegram_chat_id="123")
    assert "모양" in notify._telegram_problem()
    setting(telegram_bot_token="1234567890:AAEabcdefghijklmnopqrstuvwxyz0123456", telegram_chat_id="987654")
    assert notify._telegram_problem() == ""


def test_notify_test_reports_problem(setting, data_dir):
    setting(telegram_bot_token="mybot", telegram_chat_id="1234567890:AAEabcdefghijklmnopqrstuvwxyz0123456", ntfy_url="")
    out = asyncio.run(notify.test("owner"))
    assert out[0].startswith("❌ 텔레그램") and "바꿔" in out[0]


def test_notify_test_timeout_message(setting, data_dir, monkeypatch):
    import httpx

    setting(telegram_bot_token="1234567890:AAEabcdefghijklmnopqrstuvwxyz0123456", telegram_chat_id="9000", ntfy_url="")
    real = httpx.AsyncClient

    def handler(req):
        raise httpx.ReadTimeout("", request=req)

    monkeypatch.setattr(notify.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler), **k))
    out = asyncio.run(notify.test("owner"))
    assert "시간 초과" in out[0]
