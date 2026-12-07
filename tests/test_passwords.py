import asyncio

from app import server, users


def test_user_add_uses_given_password(setting, data_dir):
    out = asyncio.run(server.user_add("엄마", password="haha1234"))
    assert "haha1234" in out and "주인이 정한" in out
    assert users.login("엄마", "haha1234")
    out = asyncio.run(server.user_add("아빠", password="short"))
    assert out.startswith("❌") and users.get("아빠") is None


def test_update_and_change_own_password(setting, data_dir):
    asyncio.run(server.user_add("지수", password="first1234"))
    out = asyncio.run(server.user_update("지수", new_password="second1234"))
    assert "second1234" in out and users.login("지수", "second1234")
    tok = users.current.set(users.get("지수"))
    try:
        assert asyncio.run(server.change_my_password("wrong", "third1234")).startswith("❌")
        assert asyncio.run(server.change_my_password("second1234", "third1234")).startswith("✅")
    finally:
        users.current.reset(tok)
    assert users.login("지수", "third1234") and not users.login("지수", "second1234")
