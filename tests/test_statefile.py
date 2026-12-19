"""statefile 공용 저장/로드 + JSON 상태 파일 손상 시 덮어쓰기 방지 회귀 테스트."""

import json
import os
import stat

import pytest

from app import comments, invites, runtime_config, statefile, users


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_save_load_roundtrip_and_permissions(tmp_path):
    f = tmp_path / "sub" / "state.json"
    statefile.save_json(f, {"a": 1}, secret=True)
    assert statefile.load_json(f, dict, expect=dict) == {"a": 1}
    assert _mode(f) == 0o600
    # 두 번째 저장: .bak 에 이전 내용이 남고 권한도 0o600
    statefile.save_json(f, {"a": 2}, secret=True)
    assert json.loads((tmp_path / "sub" / "state.json.bak").read_text()) == {"a": 1}
    assert _mode(tmp_path / "sub" / "state.json.bak") == 0o600
    assert statefile.load_json(f, dict) == {"a": 2}
    # 임시 파일이 남지 않음
    assert [p.name for p in f.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_load_missing_returns_default(tmp_path):
    assert statefile.load_json(tmp_path / "없음.json", list, expect=list) == []
    assert statefile.load_json(tmp_path / "없음.json", {"x": 1}) == {"x": 1}


def test_corrupt_load_preserves_and_raises(tmp_path):
    f = tmp_path / "state.json"
    f.write_text("{깨진 json", encoding="utf-8")
    with pytest.raises(statefile.StateCorruptError):
        statefile.load_json(f, dict, expect=dict, secret=True)
    # 원본은 그대로, 보존본이 생김
    assert f.read_text(encoding="utf-8") == "{깨진 json"
    kept = list(tmp_path.glob("state.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{깨진 json"
    assert _mode(kept[0]) == 0o600


def test_corrupt_shape_mismatch_raises(tmp_path):
    f = tmp_path / "state.json"
    f.write_text('["목록인데 dict 기대"]', encoding="utf-8")
    with pytest.raises(statefile.StateCorruptError):
        statefile.load_json(f, dict, expect=dict)
    assert f.read_text(encoding="utf-8") == '["목록인데 dict 기대"]'


def test_save_refuses_to_overwrite_corrupt(tmp_path):
    f = tmp_path / "state.json"
    f.write_text("not json!!", encoding="utf-8")
    with pytest.raises(statefile.StateCorruptError):
        statefile.save_json(f, {"a": 1}, secret=True)
    assert f.read_text(encoding="utf-8") == "not json!!"  # 덮어쓰지 않음
    assert list(tmp_path.glob("state.json.corrupt-*"))


def test_token_hash_helper():
    assert statefile.token_hash("") == ""
    h = statefile.token_hash("abc")
    assert statefile.is_token_hash(h) and len(h) == 64
    assert not statefile.is_token_hash("abc")


# ---- 각 상태 파일이 손상 시 덮어쓰지 않는지 -------------------------------------

def test_users_corrupt_not_overwritten(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    f = data_dir / "users.json"
    f.write_text("{손상", encoding="utf-8")
    with pytest.raises(statefile.StateCorruptError):
        users.add("엄마", password="haha1234")
    with pytest.raises(statefile.StateCorruptError):
        users.all_users()
    assert f.read_text(encoding="utf-8") == "{손상"


def test_users_unknown_fields_ignored(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "users.json").write_text(json.dumps([{
        "name": "엄마", "token_hash": statefile.token_hash("tok-123"), "perms": ["research"],
        "password_hash": "", "active": True, "created": 1.0, "모르는필드": {"x": 1},
        "perms_타입이상": 3,
    }]), encoding="utf-8")
    u = users.get("엄마")  # User(**u) 예외 없이 로드
    assert u and u.perms == ["research"]
    assert users.by_token("tok-123").name == "엄마"


def test_invites_corrupt_not_overwritten(data_dir):
    inv = invites.create(note="동생")
    assert invites.valid(inv["code"])
    f = data_dir / "invites.json"
    assert _mode(f) == 0o600
    f.write_text("[깨짐", encoding="utf-8")
    with pytest.raises(statefile.StateCorruptError):
        invites.create(note="삼촌")
    assert f.read_text(encoding="utf-8") == "[깨짐"


def test_invites_unknown_fields_ignored(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "invites.json").write_text(json.dumps([{
        "code": "abc", "created": 1, "expires": 9999999999, "perms": ["research"],
        "note": "메모", "devices": [], "used_by": "", "used_at": 0, "revoked": False, "extra": 1,
    }, {"code": 123}, "이상한행"]), encoding="utf-8")
    assert invites.valid("abc")["note"] == "메모"
    assert len(invites.all_invites()) == 1


def test_comments_corrupt_not_overwritten(data_dir):
    comments._save([{"ts": 9999999999, "blog_id": "b", "log_no": "1", "text": "안녕"}])
    f = data_dir / "comments.json"
    assert _mode(f) == 0o600
    assert comments.history(days=36500)[0]["text"] == "안녕"
    f.write_text("###", encoding="utf-8")
    with pytest.raises(statefile.StateCorruptError):
        comments._save([])
    assert f.read_text(encoding="utf-8") == "###"


def test_runtime_config_corrupt_not_overwritten(data_dir):
    runtime_config.reset_for_tests()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        f = data_dir / "runtime_config.json"
        f.write_text('{"gemini_api_key": "secret-key",}', encoding="utf-8")  # 손상
        with pytest.raises(statefile.StateCorruptError):
            runtime_config.load()
        with pytest.raises(statefile.StateCorruptError):
            runtime_config.apply({"gemini_model": "pro"})
        assert "secret-key" in f.read_text(encoding="utf-8")  # 저장된 키를 지우지 않음
    finally:
        runtime_config.reset_for_tests()


def test_runtime_config_save_permissions_and_bak(data_dir):
    runtime_config.reset_for_tests()
    try:
        runtime_config.apply({"gemini_api_key": "key-1234"})
        f = data_dir / "runtime_config.json"
        assert _mode(f) == 0o600
        runtime_config.apply({"gemini_api_key": "key-5678"})
        bak = data_dir / "runtime_config.json.bak"
        assert "key-1234" in bak.read_text(encoding="utf-8") and _mode(bak) == 0o600
    finally:
        runtime_config.reset_for_tests()
