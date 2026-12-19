"""토큰 해시 저장·마이그레이션, OAuth refresh 재사용 탐지, 사진 계획 소유권 회귀 테스트."""

import asyncio
import hashlib
import json
import os
import re
import stat
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from app import oauth, photos, users


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


# ---- users.json 접속 토큰 ------------------------------------------------------

def test_user_token_stored_as_hash_only(data_dir):
    u, _pw = users.add("엄마", password="haha1234")
    plain = u.token
    assert plain  # 발급 시점에만 평문 반환
    disk = (data_dir / "users.json").read_text(encoding="utf-8")
    assert plain not in disk and '"token":' not in disk
    row = json.loads(disk)[0]
    assert row["token_hash"] == _sha(plain)
    assert _mode(data_dir / "users.json") == 0o600
    # 파일에서 다시 읽으면 평문은 없고, 그래도 by_token 은 동작
    assert users.get("엄마").token == ""
    assert users.get("엄마").token_hash == _sha(plain)
    assert users.by_token(plain).name == "엄마"
    assert users.by_token(plain + "x") is None


def test_plaintext_token_migrated_on_load(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy = [{
        "name": "엄마", "token": "legacy-plain-token", "perms": ["research"],
        "password_hash": users.hash_password("haha1234"), "ntfy_url": "", "telegram_chat_id": "",
        "devices": [], "created": 1.0, "active": True, "unknown_field": 1,
    }]
    f = data_dir / "users.json"
    f.write_text(json.dumps(legacy), encoding="utf-8")
    os.chmod(f, 0o644)
    # 옛 평문 토큰이 그대로 동작하고, 로드하면서 해시로 마이그레이션됨
    assert users.by_token("legacy-plain-token").name == "엄마"
    disk = f.read_text(encoding="utf-8")
    assert "legacy-plain-token" not in disk and "unknown_field" not in disk
    assert json.loads(disk)[0]["token_hash"] == _sha("legacy-plain-token")
    assert _mode(f) == 0o600
    # .bak 에도 평문이 남지 않음
    bak = data_dir / "users.json.bak"
    assert not bak.exists() or "legacy-plain-token" not in bak.read_text(encoding="utf-8")
    assert users.login("엄마", "haha1234")


def test_new_token_and_reactivate_return_plaintext_once(data_dir):
    u, _ = users.add("엄마", password="haha1234")
    old = u.token
    u2 = users.update("엄마", new_token=True)
    assert u2.token and u2.token != old
    assert users.by_token(old) is None and users.by_token(u2.token).name == "엄마"
    assert u2.token not in (data_dir / "users.json").read_text(encoding="utf-8")
    # 토큰을 바꾸지 않는 수정에서는 평문이 돌아오지 않음
    assert users.update("엄마", perms=["research"]).token == ""
    # 삭제하면 해시까지 지워지고, 재활성화하면 새 토큰 발급
    assert users.remove("엄마")
    assert users.by_token(u2.token) is None
    assert json.loads((data_dir / "users.json").read_text())[0]["token_hash"] == ""
    u3 = users.reactivate("엄마")
    assert u3.token and users.by_token(u3.token).name == "엄마"


# ---- OAuth 토큰 ----------------------------------------------------------------

@pytest.fixture
def provider(data_dir):
    return oauth.Provider()


def _client(cid="client-1"):
    return SimpleNamespace(client_id=cid)


def test_oauth_tokens_stored_as_hash(provider):
    tok = provider._issue("client-1", "owner", [], None)
    rows = oauth._c().execute("SELECT token, kind, pair FROM oauth_tokens").fetchall()
    assert len(rows) == 2
    stored = {r["token"] for r in rows} | {r["pair"] for r in rows}
    assert tok.access_token not in stored and tok.refresh_token not in stored
    assert stored == {_sha(tok.access_token), _sha(tok.refresh_token)}
    at = asyncio.run(provider.load_access_token(tok.access_token))
    assert at and at.subject == "owner" and at.token == tok.access_token
    rt = asyncio.run(provider.load_refresh_token(_client(), tok.refresh_token))
    assert rt and rt.token == tok.refresh_token  # 교환에 쓸 평문을 돌려줌


def test_oauth_plaintext_rows_migrated(provider):
    now = int(time.time())
    c = oauth._c()
    c.execute("INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?,?)",
              ("legacy-access", "access", "client-1", "owner", "", None, now + 3600, "legacy-refresh"))
    c.execute("INSERT INTO oauth_tokens VALUES (?,?,?,?,?,?,?,?)",
              ("legacy-refresh", "refresh", "client-1", "owner", "", None, now + 86400, "legacy-access"))
    at = asyncio.run(provider.load_access_token("legacy-access"))  # 읽으면서 마이그레이션
    assert at and at.subject == "owner"
    stored = {r[0] for r in c.execute("SELECT token FROM oauth_tokens")}
    pairs = {r[0] for r in c.execute("SELECT pair FROM oauth_tokens")}
    assert stored == {_sha("legacy-access"), _sha("legacy-refresh")}
    assert pairs == stored
    rt = asyncio.run(provider.load_refresh_token(_client(), "legacy-refresh"))
    assert rt and rt.token == "legacy-refresh"


def test_refresh_reuse_revokes_all_user_tokens(provider):
    tok = provider._issue("client-1", "owner", [], None)
    other = provider._issue("client-1", "owner", [], None)  # 같은 사용자의 다른 세션
    rt = asyncio.run(provider.load_refresh_token(_client(), tok.refresh_token))
    new = asyncio.run(provider.exchange_refresh_token(_client(), rt, []))
    assert asyncio.run(provider.load_access_token(new.access_token))
    # 이미 교환한 refresh 를 다시 쓰면 재사용 탐지 → 사용자 토큰 전부 폐기
    assert asyncio.run(provider.load_refresh_token(_client(), tok.refresh_token)) is None
    assert asyncio.run(provider.load_access_token(new.access_token)) is None
    assert asyncio.run(provider.load_access_token(other.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(_client(), new.refresh_token)) is None
    assert oauth._c().execute("SELECT COUNT(*) FROM oauth_tokens WHERE subject='owner'").fetchone()[0] == 0


def test_refresh_reuse_via_exchange_raises_and_revokes(provider):
    tok = provider._issue("client-1", "owner", [], None)
    rt = asyncio.run(provider.load_refresh_token(_client(), tok.refresh_token))
    new = asyncio.run(provider.exchange_refresh_token(_client(), rt, []))
    with pytest.raises(oauth.TokenError):
        asyncio.run(provider.exchange_refresh_token(_client(), rt, []))  # 같은 rt 재교환
    assert asyncio.run(provider.load_access_token(new.access_token)) is None


def test_oauth_cleanup_expires_sessions(provider):
    now = time.time()
    provider.pending["old"] = {"ts": now - oauth.PENDING_TTL - 1, "client_id": "c", "client_name": "", "params": None}
    provider.pending["new"] = {"ts": now, "client_id": "c", "client_name": "", "params": None}
    from mcp.server.auth.provider import AuthorizationCode

    provider.codes["old"] = AuthorizationCode(
        code="old", scopes=[], expires_at=now - 1, client_id="c", code_challenge="x",
        redirect_uri="http://localhost/cb", redirect_uri_provided_explicitly=True, subject="owner")
    provider.cimd_cache["https://example.com/meta"] = (now - oauth.CIMD_TTL - 1, None)
    provider.cimd_cache["https://example.com/fresh"] = (now, None)
    provider._last_cleanup = now  # _issue 의 주기 정리가 먼저 지우지 않게
    tok = provider._issue("client-1", "owner", [], None)
    oauth._c().execute("UPDATE oauth_tokens SET expires_at=? WHERE kind='access'", (int(now) - 1,))
    counts = provider.cleanup(now=now)
    assert counts["pending"] == 1 and "new" in provider.pending
    assert counts["codes"] == 1 and counts["cimd_cache"] == 1
    assert "https://example.com/fresh" in provider.cimd_cache
    assert counts["tokens"] == 1
    assert asyncio.run(provider.load_access_token(tok.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(_client(), tok.refresh_token))


def test_oauth_revoke_token(provider):
    tok = provider._issue("client-1", "owner", [], None)
    asyncio.run(provider.revoke_token(SimpleNamespace(token=tok.access_token)))
    assert asyncio.run(provider.load_access_token(tok.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(_client(), tok.refresh_token)) is None


# ---- 사진 계획 소유권 ------------------------------------------------------------

@pytest.fixture
def lib(tmp_path, setting, data_dir):
    root = tmp_path / "photos"
    (root / "inbox").mkdir(parents=True)
    Image.new("RGB", (8, 8)).save(root / "inbox" / "IMG_20231225_101112.jpg")
    setting(photo_root=str(root))
    return root


def _as(name):
    return users.current.set(users.User(name=name, perms=["photos"]))


def test_photo_plan_id_and_creator(lib):
    tok = _as("엄마")
    try:
        plan = photos.plan_organize("/inbox", "/정리")
    finally:
        users.current.reset(tok)
    assert re.fullmatch(r"[0-9]{4}-[0-9a-f]{16}", plan["id"])  # token_hex(8)
    assert plan["creator"] == "엄마"
    assert photos.load_plan(plan["id"])["creator"] == "엄마"


def test_photo_apply_undo_only_creator_or_owner(lib):
    tok = _as("엄마")
    try:
        plan = photos.plan_organize("/inbox", "/정리")
    finally:
        users.current.reset(tok)
    # 다른 사람은 실행 거부 (파일도 그대로)
    tok = _as("아빠")
    try:
        with pytest.raises(photos.PhotoError, match="만든 사람이나 주인만"):
            photos.apply(plan["id"])
    finally:
        users.current.reset(tok)
    assert (lib / "inbox" / "IMG_20231225_101112.jpg").exists()
    # 본인은 실행 가능, 되돌리기는 다른 사람 거부·본인 가능
    tok = _as("엄마")
    try:
        assert photos.apply(plan["id"])["moved"] == 1
    finally:
        users.current.reset(tok)
    tok = _as("아빠")
    try:
        with pytest.raises(photos.PhotoError, match="만든 사람이나 주인만"):
            photos.undo(plan["id"])
    finally:
        users.current.reset(tok)
    tok = _as("엄마")
    try:
        assert photos.undo(plan["id"])["restored"] == 1
    finally:
        users.current.reset(tok)


def test_photo_legacy_plan_without_creator_owner_only(lib, data_dir):
    plan = photos.plan_organize("/inbox", "/정리", creator="엄마")
    # 옛 계획 파일처럼 creator 제거
    f = data_dir / "photo_plans" / f"{plan['id']}.json"
    saved = json.loads(f.read_text(encoding="utf-8"))
    del saved["creator"]
    f.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
    tok = _as("엄마")
    try:
        with pytest.raises(photos.PhotoError, match="만든 사람이나 주인만"):
            photos.apply(plan["id"])
    finally:
        users.current.reset(tok)
    # 주인은 실행 가능 (인증 컨텍스트 없음 = 주인)
    assert photos.apply(plan["id"])["moved"] == 1
