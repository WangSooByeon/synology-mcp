import time

import pytest

from app import helptext, invites, users


def test_invite_create_redeem_once(data_dir):
    inv = invites.create(perms=["research", "admin"], days=1, note="동생")
    assert "admin" not in inv["perms"]  # 초대로는 관리자 권한을 줄 수 없음
    assert invites.valid(inv["code"]) is not None
    u = invites.redeem(inv["code"], "동생", "password123")
    assert u.name == "동생"
    assert invites.valid(inv["code"]) is None  # 한 번만
    with pytest.raises(ValueError):
        invites.redeem(inv["code"], "다른사람", "password123")


def test_invite_expired_and_revoke(data_dir):
    inv = invites.create(days=1, note="삼촌")
    assert invites.revoke("삼촌") == 1
    assert invites.valid(inv["code"]) is None
    inv2 = invites.create(days=1)
    all_ = invites._load()
    all_[inv2["code"]]["expires"] = time.time() - 1
    invites._save(all_)
    assert invites.status(invites._load()[inv2["code"]]) == "기한 지남"
    assert invites.valid(inv2["code"]) is None


def test_helptext_by_perm(data_dir):
    u, _ = users.add("엄마", perms=["research"], password="password123")
    text = helptext.build(u)
    assert "검색" in text
    assert "## 📁 NAS 파일" not in text
    owner_text = helptext.build(users.owner())
    assert "가족 관리" in owner_text
    topic = helptext.build(users.owner(), topic="가격")
    assert "최저가" in topic
