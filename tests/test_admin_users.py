from urllib.parse import quote

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import admin, server, users

AUTH = {"Authorization": "Bearer adm-token-1234"}


@pytest.fixture
def client(data_dir, setting):
    setting(admin_api_token="adm-token-1234", admin_cors_origins="*", owner_id="admin", owner_password="")
    app = Starlette(routes=[
        Route("/api/admin/users", admin.users_endpoint, methods=["GET", "POST", "OPTIONS"]),
        Route("/api/admin/users/delete", admin.user_delete_post_endpoint, methods=["POST", "OPTIONS"]),
        Route("/api/admin/users/{name}", admin.user_delete_endpoint, methods=["DELETE", "OPTIONS"]),
    ])
    return TestClient(app, base_url="http://localhost")


def _by_name(payload):
    return {u["name"]: u for u in payload["users"]}


# ---- 인증·CORS -----------------------------------------------------------------

def test_admin_users_requires_bearer(client, setting):
    r = client.get("/api/admin/users")
    assert r.status_code == 401 and r.headers.get("www-authenticate") == "Bearer"
    r = client.post("/api/admin/users", json={"name": "엄마", "password": "haha1234"})
    assert r.status_code == 401
    r = client.delete("/api/admin/users/" + quote("엄마"))
    assert r.status_code == 401
    r = client.post("/api/admin/users/delete", json={"name": "엄마"})
    assert r.status_code == 401
    r = client.get("/api/admin/users", headers={"Authorization": "Bearer wrong-token-9999"})
    assert r.status_code == 401
    r = client.get("/api/admin/users", headers=AUTH)
    assert r.status_code == 200 and r.json()["ok"] is True
    # ADMIN_API_TOKEN 이 비어 있으면 다른 관리 API 처럼 503
    setting(admin_api_token="")
    r = client.get("/api/admin/users", headers=AUTH)
    assert r.status_code == 503 and r.json()["error"] == "disabled"


def test_admin_users_cors_allows_delete():
    r = client_preflight()
    assert r.status_code == 204
    assert "DELETE" in r.headers["access-control-allow-methods"]
    assert "Authorization" in r.headers["access-control-allow-headers"]


def client_preflight():
    from app.config import settings
    saved_token, saved_origins = settings.admin_api_token, settings.admin_cors_origins
    object.__setattr__(settings, "admin_api_token", "adm-token-1234")
    object.__setattr__(settings, "admin_cors_origins", "*")
    try:
        app = Starlette(routes=[
            Route("/api/admin/users", admin.users_endpoint, methods=["GET", "POST", "OPTIONS"]),
            Route("/api/admin/users/{name}", admin.user_delete_endpoint, methods=["DELETE", "OPTIONS"]),
        ])
        c = TestClient(app, base_url="http://localhost")
        r = c.options("/api/admin/users/" + quote("엄마"), headers={
            "Origin": "https://miniapp.example", "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "authorization",
        })
        return r
    finally:
        object.__setattr__(settings, "admin_api_token", saved_token)
        object.__setattr__(settings, "admin_cors_origins", saved_origins)


def test_admin_users_routes_registered_on_server():
    paths = {getattr(r, "path", "") for r in server.mcp._custom_starlette_routes}
    assert {"/api/admin/users", "/api/admin/users/{name}", "/api/admin/users/delete"} <= paths


# ---- GET /api/admin/users ------------------------------------------------------

def test_admin_users_list_metadata_and_no_secret_exposure(client, data_dir):
    r = client.post("/api/admin/users", headers=AUTH, json={
        "name": "엄마", "password": "haha1234", "perms": ["research", "memory", "nas_files"],
        "devices": ["엄마 폰"],
    })
    assert r.status_code == 200
    created = r.json()
    assert created["ok"] is True and created["action"] == "created"
    assert created["user"]["name"] == "엄마" and created["user"]["active"] is True
    assert created["user"]["has_password"] is True
    assert created["user"]["perms"] == ["research", "memory", "nas_files"]
    assert created["user"]["devices"] == ["엄마 폰"]
    # 비밀번호를 직접 보냈으면 평문을 돌려주지 않는다
    assert "generated_password" not in created and "haha1234" not in r.text

    r = client.get("/api/admin/users", headers=AUTH)
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True
    assert j["perms"] == users.PERMS and j["perms"]["research"] == users.PERMS["research"]
    assert j["default_perms"] == users.DEFAULT_PERMS
    assert "admin" not in [u["name"] for u in j["users"]]  # 주인은 저장된 사용자가 아님

    item = _by_name(j)["엄마"]
    assert set(item) == {"name", "perms", "active", "created", "devices", "has_password"}
    assert isinstance(item["created"], (int, float)) and item["created"] > 0

    # 원문 비밀 값(token·password_hash)은 응답 어디에도 나오면 안 된다
    stored = users._load()["엄마"]
    # 접속 토큰은 해시로만 저장되고, 평문·해시 모두 응답에 나오지 않는다
    assert stored.token_hash and stored.password_hash.startswith("scrypt$")
    assert stored.token_hash not in r.text and stored.password_hash not in r.text
    assert "scrypt$" not in r.text and "password_hash" not in r.text and '"token"' not in r.text
    assert "haha1234" not in r.text
    # 파일에는 해시로만 저장돼 있어야 한다
    disk = (data_dir / "users.json").read_text(encoding="utf-8")
    assert "haha1234" not in disk and stored.password_hash in disk


def test_admin_users_filters_bad_list_never_reveals_ntfy_or_telegram(client):
    # ntfy·텔레그램 값은 저장되지만 목록 응답에 들어가지 않는다
    users.add("아빠", password="papa12345")
    users.update("아빠", ntfy_url="https://ntfy.sh/secret-topic", telegram_chat_id="123456")
    r = client.get("/api/admin/users", headers=AUTH)
    assert "secret-topic" not in r.text and "123456" not in r.text
    item = _by_name(r.json())["아빠"]
    assert "ntfy_url" not in item and "telegram_chat_id" not in item


# ---- POST /api/admin/users -----------------------------------------------------

def test_admin_users_create_generates_password_and_uses_default_perms(client):
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "아들"})
    assert r.status_code == 200
    j = r.json()
    assert j["action"] == "created" and j["user"]["perms"] == users.DEFAULT_PERMS
    pw = j["generated_password"]
    assert len(pw) >= 8 and j["user"]["has_password"] is True
    assert users.login("아들", pw) is not None
    assert users.check_password(pw, users.get("아들").password_hash)
    # 자동 생성 비밀번호는 응답 한 번에만 — 이어지는 목록에는 나오지 않는다
    g = client.get("/api/admin/users", headers=AUTH)
    assert pw not in g.text


def test_admin_users_create_rejects_bad_input(client):
    r = client.post("/api/admin/users", headers={**AUTH, "Content-Type": "application/json"}, content=b"not json")
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={})
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "   "})
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "password": "short"})
    assert r.status_code == 400 and users.get("엄마") is None
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "perms": ["research", "nope"]})
    assert r.status_code == 400 and "nope" in r.json()["message"]
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "perms": "research"})
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "active": "false"})
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "devices": "폰"})
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "bad name!"})
    assert r.status_code == 400
    assert users.all_records() == []


def test_admin_users_update_perms_devices_password(client):
    r = client.post("/api/admin/users", headers=AUTH, json={
        "name": "지수", "password": "first1234", "perms": ["research"],
    })
    assert r.status_code == 200

    r = client.post("/api/admin/users", headers=AUTH, json={
        "name": "지수", "perms": ["research", "memory", "photos"], "devices": ["지수 폰", "태블릿"],
        "password": "second1234",
    })
    assert r.status_code == 200
    j = r.json()
    assert j["action"] == "updated"
    assert j["user"]["perms"] == ["research", "memory", "photos"]
    assert j["user"]["devices"] == ["지수 폰", "태블릿"]
    assert users.login("지수", "second1234") and not users.login("지수", "first1234")
    token_before = users.get("지수").token_hash

    # 비밀번호를 안 보내면 비밀번호·토큰은 그대로
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "지수", "perms": ["nas_files"]})
    assert r.status_code == 200
    assert r.json()["user"]["perms"] == ["nas_files"]
    assert r.json()["user"]["devices"] == ["지수 폰", "태블릿"]
    assert users.login("지수", "second1234") and users.get("지수").token_hash == token_before

    # 비어 있는 권한 목록은 그대로 비운다
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "지수", "perms": []})
    assert r.status_code == 200 and r.json()["user"]["perms"] == []

    # 짧은 새 비밀번호는 거부되고 기존 비밀번호 유지
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "지수", "password": "short"})
    assert r.status_code == 400 and users.login("지수", "second1234")


def test_admin_users_deactivate_and_reactivate(client):
    client.post("/api/admin/users", headers=AUTH, json={
        "name": "엄마", "password": "haha1234", "devices": ["엄마 폰"],
    })
    old_hash = users.get("엄마").token_hash

    # active=false → 삭제(비활성)와 같음: 로그인·토큰 모두 막힘
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "active": False})
    assert r.status_code == 200 and r.json()["action"] == "deactivated"
    assert r.json()["user"]["active"] is False
    assert users.get("엄마") is None and users.login("엄마", "haha1234") is None
    assert users.all_records()[0].token_hash == ""  # 비활성 시 토큰 해시도 지움

    # 목록에는 비활성 기록이 active=false 로 남아 있다
    g = _by_name(client.get("/api/admin/users", headers=AUTH).json())
    assert g["엄마"]["active"] is False and g["엄마"]["has_password"] is True

    # active=false 를 다시 보내면 변화 없음
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "active": False})
    assert r.status_code == 200 and r.json()["action"] == "unchanged"

    # active=true → 다시 켜짐, 기존 비밀번호·기기 유지, 새 토큰 발급
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "active": True})
    assert r.status_code == 200 and r.json()["action"] == "reactivated"
    assert r.json()["user"]["active"] is True and r.json()["user"]["devices"] == ["엄마 폰"]
    assert users.login("엄마", "haha1234") is not None
    new_hash = users.get("엄마").token_hash
    assert new_hash and new_hash != old_hash


def test_admin_users_create_active_false_is_inactive(client):
    r = client.post("/api/admin/users", headers=AUTH, json={
        "name": "손님", "password": "guest1234", "active": False,
    })
    assert r.status_code == 200
    assert r.json()["user"]["active"] is False
    assert users.get("손님") is None and users.login("손님", "guest1234") is None


# ---- DELETE /api/admin/users/{name} -------------------------------------------

def test_admin_users_delete(client):
    client.post("/api/admin/users", headers=AUTH, json={"name": "엄마", "password": "haha1234"})
    client.post("/api/admin/users", headers=AUTH, json={"name": "아빠", "password": "papa12345"})
    assert users.login("엄마", "haha1234")

    r = client.delete("/api/admin/users/" + quote("엄마"), headers=AUTH)
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["deleted"] == "엄마" and j["user"]["active"] is False
    assert "token" not in j["user"] and "password_hash" not in j["user"] and "scrypt$" not in r.text
    assert users.login("엄마", "haha1234") is None
    assert "엄마" not in [u.name for u in users.all_users()]

    # 이미 삭제된 사용자 → 404
    r = client.delete("/api/admin/users/" + quote("엄마"), headers=AUTH)
    assert r.status_code == 404 and r.json()["error"] == "not_found"

    # POST /api/admin/users/delete 대안 경로
    r = client.post("/api/admin/users/delete", headers=AUTH, json={"name": "아빠"})
    assert r.status_code == 200 and r.json()["deleted"] == "아빠"
    assert users.get("아빠") is None
    r = client.post("/api/admin/users/delete", headers=AUTH, json={"name": "아빠"})
    assert r.status_code == 404
    r = client.post("/api/admin/users/delete", headers=AUTH, json={})
    assert r.status_code == 400
    r = client.post("/api/admin/users/delete", headers={**AUTH, "Content-Type": "application/json"},
                    content=b"not json")
    assert r.status_code == 400
    # 다른 사용자는 영향 없음
    client.post("/api/admin/users", headers=AUTH, json={"name": "지수", "password": "jisu1234"})
    assert users.login("지수", "jisu1234")


# ---- owner 보호 ----------------------------------------------------------------

def test_admin_users_owner_protected(client):
    # owner·주인 로그인 아이디는 만들거나 바꿀 수 없다
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "owner", "password": "ownerpass1"})
    assert r.status_code == 400 and r.json()["error"] == "owner_protected"
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "admin", "password": "adminpass1"})
    assert r.status_code == 400 and r.json()["error"] == "owner_protected"
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "owner", "active": False})
    assert r.status_code == 400
    r = client.post("/api/admin/users", headers=AUTH, json={"name": "owner", "perms": []})
    assert r.status_code == 400

    # owner 는 삭제할 수 없다 (DELETE·POST 대안 경로 모두)
    r = client.delete("/api/admin/users/owner", headers=AUTH)
    assert r.status_code == 400 and r.json()["error"] == "owner_protected"
    r = client.delete("/api/admin/users/admin", headers=AUTH)
    assert r.status_code == 400 and r.json()["error"] == "owner_protected"
    r = client.post("/api/admin/users/delete", headers=AUTH, json={"name": "owner"})
    assert r.status_code == 400 and r.json()["error"] == "owner_protected"
    # owner 레코드는 저장되지 않는다
    assert "owner" not in [u.name for u in users.all_records()]
    assert client.get("/api/admin/users", headers=AUTH).json()["users"] == []
