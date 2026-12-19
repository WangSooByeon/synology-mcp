import io
import json
import time
import zipfile
from pathlib import Path

import pytest

from app import audit, backup, db, quota

PW = "correct-horse-battery"


# ---- 감사 로그 -------------------------------------------------------------------


def test_audit_query_empty(data_dir):
    data = audit.query()
    assert data["total"] == 0
    assert data["entries"] == []
    assert data["by_user"] == []
    assert data["by_tool"] == []
    assert data["usage"]["by_user"] == []
    text = audit.fmt(data)
    assert "감사 로그" in text
    assert "기록이 없어요" in text


def test_audit_query_aggregates_and_filters(data_dir):
    db.audit("엄마", "research", ok=True)
    db.audit("엄마", "research", ok=False, detail="실패 | 파이프")
    db.audit("아빠", "memory_save", ok=True)
    # 기간 밖(30일 전) 기록은 빠져야 한다
    db.conn().execute(
        "INSERT INTO audit_log(ts, user, tool, ok, detail) VALUES (?,?,?,?,?)",
        (time.time() - 30 * 86400, "엄마", "research", 1, "오래된 기록"),
    )

    data = audit.query(days=7)
    assert data["total"] == 3
    assert data["failures"] == 1
    assert data["successes"] == 2
    # 최신순
    assert [e["tool"] for e in data["entries"]] == ["memory_save", "research", "research"]
    assert data["entries"][1]["ok"] is False

    by_user = {r["user"]: r for r in data["by_user"]}
    assert by_user["엄마"] == {"user": "엄마", "calls": 2, "failures": 1, "successes": 1}
    assert by_user["아빠"]["calls"] == 1
    by_tool = {r["tool"]: r for r in data["by_tool"]}
    assert by_tool["research"]["calls"] == 2
    assert by_tool["memory_save"]["failures"] == 0

    only_mom = audit.query(days=7, user="엄마")
    assert only_mom["total"] == 2
    assert {e["user"] for e in only_mom["entries"]} == {"엄마"}

    only_tool = audit.query(days=7, tool="memory_save", limit=1)
    assert only_tool["total"] == 1
    assert len(only_tool["entries"]) == 1

    text = audit.fmt(data)
    assert "사용자별" in text and "도구별" in text
    assert "엄마" in text and "research" in text
    assert "실패 \\| 파이프" in text  # 표가 깨지지 않게 이스케이프


def test_audit_query_usage(data_dir):
    today = quota._today()
    month = today[:7]
    c = db.conn()
    c.execute(
        "INSERT INTO daily_usage(day, user, kind, calls) VALUES (?,?,?,?)",
        (today, "엄마", "gemini", 3),
    )
    c.execute(
        "INSERT INTO daily_usage(day, user, kind, calls) VALUES (?,?,?,?)",
        (today, "엄마", "research", 5),
    )
    c.execute(
        "CREATE TABLE ai_usage (month TEXT NOT NULL, user TEXT NOT NULL, engine TEXT NOT NULL,"
        " calls INTEGER NOT NULL DEFAULT 0, in_tok INTEGER NOT NULL DEFAULT 0,"
        " out_tok INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0,"
        " PRIMARY KEY (month, user, engine))"
    )
    c.execute(
        "INSERT INTO ai_usage(month, user, engine, calls, in_tok, out_tok, usd) VALUES (?,?,?,?,?,?,?)",
        (month, "엄마", "claude", 2, 1000, 500, 0.25),
    )

    data = audit.query(days=7)
    usage = {r["user"]: r for r in data["usage"]["by_user"]}
    mom = usage["엄마"]
    assert mom["daily"] == {"gemini": 3, "research": 5}
    assert mom["daily_total"] == 8
    assert mom["today"] == {"gemini": 3, "research": 5}
    assert mom["ai_calls"] == 2
    assert mom["in_tok"] == 1000 and mom["out_tok"] == 500
    assert mom["usd"] == 0.25
    assert mom["engines"]["claude"]["calls"] == 2

    text = audit.fmt(data)
    assert "사용자별 사용량" in text
    assert "$0.25" in text


# ---- 백업/복원 -------------------------------------------------------------------


def _seed(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "users.json").write_text(json.dumps([{"name": "엄마"}]), encoding="utf-8")
    (data_dir / "runtime_config.json").write_text('{"gemini_model": "auto"}', encoding="utf-8")
    db.audit("엄마", "research", ok=True)  # mcp.db 생성


def test_backup_roundtrip_preview_and_restore(data_dir):
    _seed(data_dir)
    out = backup.export_backup(PW, "가족백업")
    assert out["ok"] and out["name"] == "가족백업.zip.enc"
    assert Path(out["path"]).parent == data_dir / "backups"
    names = {f["name"] for f in out["files"]}
    assert {"users.json", "runtime_config.json", "mcp.db"} <= names
    # 암호화됐으니 평문이 보이면 안 된다
    assert b"gemini_model" not in Path(out["path"]).read_bytes()

    listed = backup.list_backups()
    assert [b["name"] for b in listed] == ["가족백업.zip.enc"]

    # 백업 뒤 데이터 변경
    (data_dir / "users.json").write_text("[]", encoding="utf-8")
    (data_dir / "runtime_config.json").unlink()
    db.audit("아빠", "memory_save", ok=True)

    preview = backup.import_backup("가족백업.zip.enc", PW)
    assert preview["preview"] is True and preview["restored"] is False
    assert {"users.json", "runtime_config.json", "mcp.db"} <= {f["name"] for f in preview["files"]}
    # 미리보기는 아무것도 바꾸지 않는다
    assert (data_dir / "users.json").read_text(encoding="utf-8") == "[]"
    assert not (data_dir / "runtime_config.json").exists()

    done = backup.import_backup(out["path"], PW, confirmed=True)
    assert done["restored"] is True
    assert json.loads((data_dir / "users.json").read_text(encoding="utf-8")) == [{"name": "엄마"}]
    assert (data_dir / "runtime_config.json").exists()
    # DB 도 백업 시점으로 돌아간다 (복원 뒤 추가했던 아빠 기록 없음)
    rows = db.audit_recent()
    assert [r["user"] for r in rows] == ["엄마"]
    # 복원 전 상태가 pre-restore 폴더에 남아 있다
    pre = Path(done["pre_restore_dir"])
    assert pre.parent == data_dir / "backups"
    assert pre.name.startswith("pre-restore-")
    assert (pre / "users.json").read_text(encoding="utf-8") == "[]"


def test_backup_wrong_password_and_empty(data_dir):
    _seed(data_dir)
    backup.export_backup(PW, "b1")
    with pytest.raises(backup.BackupError, match="비밀번호가 틀렸거나"):
        backup.import_backup("b1.zip.enc", "wrong-password")
    with pytest.raises(backup.BackupError):
        backup.export_backup("", "b2")
    with pytest.raises(backup.BackupError):
        backup.import_backup("없는백업.zip.enc", PW)


def test_backup_empty_data_dir(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(backup.BackupError, match="백업할 파일이 없어요"):
        backup.export_backup(PW)
    assert backup.list_backups() == []


def test_backup_name_traversal_blocked(data_dir):
    _seed(data_dir)
    for bad in ("../evil", "..\\evil", "a/b", "/tmp/evil", "..", ".hidden"):
        with pytest.raises(backup.BackupError):
            backup.export_backup(PW, bad)
    assert not (data_dir.parent / "evil.zip.enc").exists()

    backup.export_backup(PW, "good")
    for bad in ("../good.zip.enc", "../../etc/passwd", "/etc/passwd", "sub/good.zip.enc"):
        with pytest.raises(backup.BackupError):
            backup.import_backup(bad, PW)


def test_backup_duplicate_name_gets_suffix(data_dir):
    _seed(data_dir)
    first = backup.export_backup(PW, "dup")
    second = backup.export_backup(PW, "dup")
    assert first["name"] == "dup.zip.enc"
    assert second["name"] == "dup-2.zip.enc"
    assert len(backup.list_backups()) == 2


def _evil_backup(data_dir: Path, entries: dict[str, bytes]) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    blob = backup._encrypt(buf.getvalue(), PW.encode())
    d = data_dir / "backups"
    d.mkdir(parents=True, exist_ok=True)
    (d / "evil.zip.enc").write_bytes(blob)
    return "evil.zip.enc"


def test_import_zip_traversal_blocked(data_dir):
    _seed(data_dir)
    for entries in (
        {"../evil.json": b"{}"},
        {"/tmp/evil.json": b"{}"},
        {"photo_plans/../../evil.json": b"{}"},
        {"evil.py": b"print(1)"},          # 허용 목록 밖
        {"backups/x.json": b"{}"},          # 허용 목록 밖 폴더
    ):
        name = _evil_backup(data_dir, entries)
        with pytest.raises(backup.BackupError):
            backup.import_backup(name, PW, confirmed=True)
    assert not (data_dir.parent / "evil.json").exists()
    assert not (data_dir / "evil.py").exists()


def test_import_not_a_backup_file(data_dir):
    _seed(data_dir)
    d = data_dir / "backups"
    d.mkdir(parents=True, exist_ok=True)
    (d / "junk.zip.enc").write_bytes(b"not a backup at all")
    with pytest.raises(backup.BackupError, match="형식이 아니에요"):
        backup.import_backup("junk.zip.enc", PW)
