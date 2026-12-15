import asyncio

from app import server, users


def test_help_by_perms(setting, data_dir):
    out = asyncio.run(server.help())
    assert "가족 관리" in out and "사진 정리" in out  # 주인은 전부
    tok = users.current.set(users.User(name="엄마", token="t", perms=list(users.DEFAULT_PERMS)))
    try:
        out = asyncio.run(server.help())
        assert "엄마 님" in out and "최저가" in out and "가족 관리" not in out
        assert "주인에게 부탁하면" in out and "사진 정리" in out.split("주인에게 부탁하면")[1]
        assert "비밀번호 바꿔줘" in out
        assert "최저가" in asyncio.run(server.help("가격"))
    finally:
        users.current.reset(tok)


def test_set_my_alerts(setting, data_dir):
    asyncio.run(server.user_add("지수", password="pass12345"))
    tok = users.current.set(users.get("지수"))
    try:
        assert asyncio.run(server.set_my_alerts(ntfy_url="ftp://x")).startswith("❌")
        assert "켬" in asyncio.run(server.set_my_alerts(ntfy_url="https://ntfy.sh/jisu", telegram_chat_id="123"))
    finally:
        users.current.reset(tok)
    u = users.get("지수")
    assert u.ntfy_url == "https://ntfy.sh/jisu" and u.telegram_chat_id == "123"


def test_help_topic_keywords(setting, data_dir):
    out = asyncio.run(server.help("가격"))
    assert "최저가" in out and "사진 정리" not in out
    assert "카톡 알림 연결" in out
