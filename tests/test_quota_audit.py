import pytest

from app import db, quota, users


def test_quota_family_limit_and_owner_exempt(data_dir, monkeypatch):
    monkeypatch.setenv("QUOTA_GEMINI_DAILY", "2")
    quota.check_and_count("gemini", user="엄마")
    quota.check_and_count("gemini", user="엄마")
    with pytest.raises(quota.QuotaError):
        quota.check_and_count("gemini", user="엄마")
    # 주인은 무제한, 다른 종류는 따로 셈
    for _ in range(5):
        quota.check_and_count("gemini", user=users.OWNER)
    quota.check_and_count("research", user="엄마")
    assert quota.usage_today("엄마") == {"gemini": 2, "research": 1}


def test_quota_zero_means_unlimited(data_dir, monkeypatch):
    monkeypatch.setenv("QUOTA_RESEARCH_DAILY", "0")
    for _ in range(10):
        quota.check_and_count("research", user="엄마")


def test_audit_log(data_dir):
    db.audit("엄마", "research", ok=True)
    db.audit("엄마", "memory_save", ok=False, detail="실패")
    rows = db.audit_recent(user="엄마")
    assert [r["tool"] for r in rows] == ["memory_save", "research"]
    assert rows[0]["ok"] == 0


def test_write_tx_rollback(data_dir):
    db.conn().execute("CREATE TABLE IF NOT EXISTS t_probe (x INTEGER)")
    with pytest.raises(RuntimeError):
        with db.write_tx() as c:
            c.execute("INSERT INTO t_probe VALUES (1)")
            raise RuntimeError("boom")
    assert db.conn().execute("SELECT COUNT(*) FROM t_probe").fetchone()[0] == 0
    with db.write_tx() as c:
        c.execute("INSERT INTO t_probe VALUES (2)")
    assert db.conn().execute("SELECT COUNT(*) FROM t_probe").fetchone()[0] == 1
