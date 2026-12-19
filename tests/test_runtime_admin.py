import asyncio
import json
import os

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import admin, dsm, gemini, runtime_config, server

AUTH = {"Authorization": "Bearer adm-token-1234"}


@pytest.fixture
def rt(data_dir, setting):
    """런타임 설정을 비우고 시작·종료한다 (다른 테스트로 새지 않게)."""
    runtime_config.reset_for_tests()
    yield
    runtime_config.reset_for_tests()


def _client():
    app = Starlette(routes=[
        Route("/api/admin/status", admin.status_endpoint, methods=["GET", "OPTIONS"]),
        Route("/api/admin/config", admin.config_endpoint, methods=["GET", "POST", "OPTIONS"]),
        Route("/api/admin/test", admin.test_endpoint, methods=["POST", "OPTIONS"]),
    ])
    return TestClient(app, base_url="http://localhost")


def _tool_names():
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


# ---- runtime_config -----------------------------------------------------------


def test_runtime_config_mask_and_describe(rt, setting):
    secret = "sk-super-secret-key-9876"
    setting(gemini_api_key=secret, openrouter_api_key="", gemini_model="auto")
    d = runtime_config.describe()
    assert d["gemini_api_key"]["configured"] is True
    assert d["gemini_api_key"]["value"] == "••••9876"
    assert secret not in json.dumps(d, ensure_ascii=False)
    assert d["openrouter_api_key"]["configured"] is False
    assert d["gemini_model"]["value"] == "auto"
    assert runtime_config.mask("short") == "••••"
    assert runtime_config.mask("") == ""


def test_runtime_config_persist_and_reload(rt, setting):
    setting(gemini_api_key="", dsm_url="", dsm_verify_ssl=False)
    runtime_config.apply({"GEMINI_API_KEY": "AIza-key-abcdefgh-1234", "dsm_url": "http://192.168.0.10:5000",
                          "dsm_verify_ssl": "true", "dsm_user": "watcher", "dsm_password": "pw-12345678"})
    from app.config import settings
    assert settings.gemini_api_key == "AIza-key-abcdefgh-1234"
    assert settings.dsm_verify_ssl is True
    f = runtime_config.path()
    assert f.exists() and f.parent == runtime_config.path().parent
    saved = json.loads(f.read_text(encoding="utf-8"))
    assert saved["gemini_api_key"] == "AIza-key-abcdefgh-1234" and saved["dsm_verify_ssl"] is True
    # 컨테이너 재시작 흉내: 메모리 상태를 비우고 파일에서 다시 읽음
    runtime_config.reset_for_tests()
    assert settings.gemini_api_key == ""
    runtime_config.load()
    assert settings.gemini_api_key == "AIza-key-abcdefgh-1234"
    assert settings.dsm_url == "http://192.168.0.10:5000" and settings.dsm_verify_ssl is True
    # 빈 문자열 → 환경변수 값으로 되돌리고 파일에서도 뺌
    runtime_config.apply({"gemini_api_key": ""})
    assert settings.gemini_api_key == ""
    assert "gemini_api_key" not in json.loads(f.read_text(encoding="utf-8"))


def test_runtime_config_validation(rt):
    with pytest.raises(ValueError, match="바꿀 수 없는"):
        runtime_config.apply({"owner_password": "hacked"})
    with pytest.raises(ValueError, match="true"):
        runtime_config.apply({"dsm_verify_ssl": "아마도"})
    with pytest.raises(ValueError, match="http"):
        runtime_config.apply({"dsm_url": "ftp://nas"})
    with pytest.raises(ValueError, match="문자열"):
        runtime_config.apply({"gemini_api_key": {"a": 1}})
    with pytest.raises(ValueError):
        runtime_config.apply(["not", "dict"])  # type: ignore[arg-type]


# ---- 관리 HTTP API 인증·CORS ---------------------------------------------------


def test_admin_disabled_without_token(rt, setting):
    setting(admin_api_token="")
    c = _client()
    r = c.get("/api/admin/status")
    assert r.status_code == 503
    assert r.json()["error"] == "disabled"
    assert c.post("/api/admin/config", json={"gemini_api_key": "x"}).status_code == 503


def test_admin_requires_bearer(rt, setting):
    setting(admin_api_token="adm-token-1234")
    c = _client()
    r = c.get("/api/admin/status")
    assert r.status_code == 401 and r.headers.get("www-authenticate") == "Bearer"
    r = c.get("/api/admin/status", headers={"Authorization": "Bearer wrong-token-9999"})
    assert r.status_code == 401
    r = c.get("/api/admin/status", headers=AUTH)
    assert r.status_code == 200 and r.json()["ok"] is True


def test_admin_cors(rt, setting):
    setting(admin_api_token="adm-token-1234", admin_cors_origins="https://miniapp.example")
    c = _client()
    r = c.options("/api/admin/config", headers={"Origin": "https://miniapp.example",
                                                "Access-Control-Request-Method": "POST"})
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "https://miniapp.example"
    assert "Authorization" in r.headers["access-control-allow-headers"]
    r = c.get("/api/admin/status", headers={**AUTH, "Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    setting(admin_cors_origins="*")
    r = c.get("/api/admin/status", headers={**AUTH, "Origin": "https://x.example"})
    assert r.headers["access-control-allow-origin"] == "*"


def test_admin_routes_registered_on_server():
    paths = {getattr(r, "path", "") for r in server.mcp._custom_starlette_routes}
    assert {"/api/admin/status", "/api/admin/config", "/api/admin/test"} <= paths


# ---- GET /api/admin/status ----------------------------------------------------


def test_admin_status_masks_and_reports(rt, setting, monkeypatch):
    setting(admin_api_token="adm-token-1234", gemini_api_key="AIzaSy-super-secret-9876",
            openrouter_api_key="sk-or-v1-secret-4321", dsm_url="", dsm_user="", dsm_password="")
    c = _client()
    r = c.get("/api/admin/status", headers=AUTH)
    body = r.text
    assert r.status_code == 200
    assert "AIzaSy-super-secret-9876" not in body and "sk-or-v1-secret-4321" not in body
    j = r.json()
    assert j["integrations"]["gemini"]["configured"] is True
    assert j["integrations"]["gemini"]["fields"]["gemini_api_key"]["value"] == "••••9876"
    assert j["integrations"]["openrouter"]["fields"]["openrouter_api_key"]["value"] == "••••4321"
    assert j["server"]["version"] == admin.VERSION
    assert j["nas"]["configured"] is False and j["nas"]["error"]
    assert j["docker"]["configured"] is False

    # NAS·도커 요약 (DSM 응답은 가짜로)
    setting(dsm_url="http://192.168.0.10:5000", dsm_user="watcher", dsm_password="pw-12345678")
    caught = {}

    async def fake_status():
        return {
            "system": {"model": "DS918+", "firmware_ver": "DSM 7.2", "sys_temp": 41, "up_time": "3일"},
            "util": {"cpu": {"user_load": 5, "system_load": 3}, "memory": {"real_usage": 61}},
            "storage": {"volumes": [{"display_name": "볼륨 1", "size": {"total": str(4 * 1024**4),
                                                                         "used": str(1024**4)}, "status": "normal"}],
                        "disks": [{"longName": "드라이브 1", "model": "WD40 ", "temp": 37, "status": "normal",
                                   "smart_status": "normal"}]},
            "errors": [],
        }

    async def fake_containers():
        return [
            {"id": "abc", "name": "naver-mcp", "image": "ghcr.io/x:latest", "status": "running", "running": True,
             "state": "running", "health": "healthy", "up_status": "Up 2 days", "exit_code": 0, "started_at": "",
             "project": "naver-mcp", "service": "naver-mcp"},
            {"id": "def", "name": "traccar", "image": "traccar:latest", "status": "stopped", "running": False,
             "state": "exited", "health": "", "up_status": "", "exit_code": 0, "started_at": "",
             "project": "traccar", "service": "traccar"},
        ]

    async def fake_projects():
        return [{"id": "1", "name": "naver-mcp", "status": "running", "path": "/volume1/docker/naver-mcp",
                 "containers": []}]

    async def fake_call(api, method, version=1, **kw):
        caught[api] = kw
        raise dsm.DsmError("unexpected", code=102)

    monkeypatch.setattr(dsm, "status", fake_status)
    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "projects", fake_projects)
    monkeypatch.setattr(dsm, "dsm", type("FakeDsm", (), {"call": staticmethod(fake_call)})())
    j = c.get("/api/admin/status", headers=AUTH).json()
    assert j["nas"]["reachable"] is True and j["nas"]["system"]["model"] == "DS918+"
    assert j["nas"]["system"]["cpu_pct"] == 8 and j["nas"]["system"]["mem_pct"] == 61
    assert j["nas"]["system"]["volumes"][0]["used_pct"] == 25
    assert j["docker"]["counts"] == {"total": 2, "running": 1, "stopped": 1}
    assert [p["name"] for p in j["docker"]["projects"]] == ["naver-mcp"]
    # ?nas=0 → DSM 조회를 건너뛴다
    j2 = c.get("/api/admin/status?nas=0", headers=AUTH).json()
    assert j2["nas"]["reachable"] is False and j2["nas"]["system"] is None


def test_admin_status_dsm_error_is_graceful(rt, setting, monkeypatch):
    setting(admin_api_token="adm-token-1234", dsm_url="http://192.168.0.10:5000", dsm_user="u", dsm_password="p")

    async def boom():
        raise dsm.DsmError("DSM 로그인 실패 (코드 403) 2단계 인증", code=403)

    async def no_docker():
        raise dsm.DsmError("SYNO.Docker.Container.list 실패 (코드 102)", code=102)

    monkeypatch.setattr(dsm, "status", boom)
    monkeypatch.setattr(dsm, "containers", no_docker)
    j = _client().get("/api/admin/status", headers=AUTH).json()
    assert j["nas"]["reachable"] is False and "로그인 실패" in j["nas"]["error"]
    assert j["docker"]["reachable"] is False and "Container Manager" in j["docker"]["error"]


# ---- /api/admin/config --------------------------------------------------------


def test_admin_config_get_post_and_tool_toggle(rt, setting):
    setting(admin_api_token="adm-token-1234", gemini_api_key="", openrouter_api_key="", kakao_rest_key="",
            dsm_url="", dsm_user="", dsm_password="")
    from app.config import settings
    server.sync_tool_registration()
    assert "ask_gemini" not in _tool_names()

    c = _client()
    r = c.post("/api/admin/config", headers=AUTH,
               json={"gemini_api_key": "AIza-new-secret-5555", "kakao_rest_key": "kakao-key-7777"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["restart_required"] is False
    assert set(j["updated"]) == {"gemini_api_key", "kakao_rest_key"}
    assert "AIza-new-secret-5555" not in r.text and "••••5555" in r.text
    assert settings.gemini_api_key == "AIza-new-secret-5555" and settings.kakao_rest_key == "kakao-key-7777"
    # 컨테이너 재빌드 없이 조건부 도구가 바로 켜짐
    names = _tool_names()
    assert "ask_gemini" in names and "place_search" in names
    # 파일에 저장됨
    saved = json.loads(runtime_config.path().read_text(encoding="utf-8"))
    assert saved["gemini_api_key"] == "AIza-new-secret-5555"
    assert oct(os.stat(runtime_config.path()).st_mode & 0o777) == "0o600"

    # GET 은 마스킹된 값만
    g = c.get("/api/admin/config", headers=AUTH)
    assert g.status_code == 200 and "AIza-new-secret-5555" not in g.text
    assert g.json()["config"]["gemini_api_key"]["value"] == "••••5555"

    # values 래퍼도 허용, 빈 값은 해제 → 도구도 내려감
    r = c.post("/api/admin/config", headers=AUTH, json={"values": {"gemini_api_key": "", "KAKAO_REST_KEY": None}})
    assert r.status_code == 200 and settings.gemini_api_key == "" and settings.kakao_rest_key == ""
    names = _tool_names()
    assert "ask_gemini" not in names and "place_search" not in names


def test_admin_config_rejects_bad_input(rt, setting):
    setting(admin_api_token="adm-token-1234")
    c = _client()
    r = c.post("/api/admin/config", headers={**AUTH, "Content-Type": "application/json"}, content=b"not json")
    assert r.status_code == 400
    r = c.post("/api/admin/config", headers=AUTH, json={})
    assert r.status_code == 400
    r = c.post("/api/admin/config", headers=AUTH, json={"owner_password": "x"})
    assert r.status_code == 400 and "바꿀 수 없는" in r.json()["message"]
    r = c.post("/api/admin/config", headers=AUTH, json={"dsm_url": "ftp://bad"})
    assert r.status_code == 400


# ---- POST /api/admin/test -----------------------------------------------------


def test_admin_test_endpoint(rt, setting, monkeypatch):
    setting(admin_api_token="adm-token-1234", gemini_api_key="gk-12345678", openrouter_api_key="",
            naver_client_id="", naver_hub_id="", naver_hub_secret="", kakao_rest_key="", tavily_api_key="",
            dsm_url="", dsm_user="", dsm_password="")

    async def ok_ping():
        return "키 확인됨 (모델 목록 조회 1건)"

    monkeypatch.setattr(gemini, "ping", ok_ping)
    c = _client()
    r = c.post("/api/admin/test", headers=AUTH, json={"services": ["gemini", "openrouter"]})
    assert r.status_code == 200
    j = r.json()
    res = {x["service"]: x for x in j["results"]}
    assert res["gemini"]["ok"] is True and "키 확인됨" in res["gemini"]["message"]
    assert res["openrouter"]["skipped"] is True and res["openrouter"]["configured"] is False
    assert j["all_ok"] is True  # 건너뛴 것은 실패로 치지 않음

    async def bad_key():
        raise gemini.GeminiError("Gemini API 키가 잘못됐어요.")

    monkeypatch.setattr(gemini, "ping", bad_key)
    j = c.post("/api/admin/test", headers=AUTH, json={"services": ["gemini"]}).json()
    assert j["results"][0]["ok"] is False and "잘못" in j["results"][0]["message"]
    assert j["all_ok"] is False

    # services 생략 → 전체 목록 점검
    j = c.post("/api/admin/test", headers=AUTH, json={}).json()
    assert [x["service"] for x in j["results"]] == list(admin.TESTERS)
    # 모르는 서비스 → 400
    r = c.post("/api/admin/test", headers=AUTH, json={"services": ["nope"]})
    assert r.status_code == 400 and "nope" in r.json()["message"]


def test_admin_test_naver_and_dsm(rt, setting, monkeypatch):
    setting(admin_api_token="adm-token-1234", naver_client_id="nid", naver_client_secret="nsec",
            naver_hub_id="", naver_hub_secret="", dsm_url="http://nas:5000", dsm_user="u", dsm_password="p")

    async def fake_search_api(kind, query, n, sort="sim"):
        return [{"title": "t"}]

    async def fake_dsm_status():
        return {"system": {"model": "DS918+", "firmware_ver": "DSM 7.2"}, "util": {}, "storage": {}, "errors": []}

    async def fake_dsm_containers():
        return [{"name": "a", "running": True}, {"name": "b", "running": False}]

    from app import naver
    monkeypatch.setattr(naver, "search_api", fake_search_api)
    monkeypatch.setattr(dsm, "status", fake_dsm_status)
    monkeypatch.setattr(dsm, "containers", fake_dsm_containers)
    j = _client().post("/api/admin/test", headers=AUTH,
                       json={"services": ["naver_search", "dsm", "docker"]}).json()
    res = {x["service"]: x for x in j["results"]}
    assert res["naver_search"]["ok"] and "1건" in res["naver_search"]["message"]
    assert res["dsm"]["ok"] and "DS918+" in res["dsm"]["message"]
    assert res["docker"]["ok"] and "2개" in res["docker"]["message"]


# ---- 조건부 도구 등록 ----------------------------------------------------------


def test_conditional_tool_registration(rt, setting):
    setting(gemini_api_key="", openrouter_api_key="", kakao_rest_key="",
            dsm_url="", dsm_user="", dsm_password="", traccar_url="", traccar_user="", traccar_token="")
    server.sync_tool_registration()
    names = _tool_names()
    for hidden in ("ask_gemini", "ask_openrouter", "compare_ai", "place_search",
                   "nas_status", "nas_overview", "docker_containers", "docker_logs", "docker_restart"):
        assert hidden not in names, hidden
    # 키가 필요 없는 도구는 늘 있음
    for shown in ("research", "naver_search", "naver_shopping_trend", "memory_save", "help", "nas_find_files"):
        assert shown in names, shown

    setting(gemini_api_key="gk", openrouter_api_key="or", kakao_rest_key="kk",
            dsm_url="http://nas:5000", dsm_user="u", dsm_password="p")
    server.sync_tool_registration()
    names = _tool_names()
    for shown in ("ask_gemini", "ask_openrouter", "compare_ai", "place_search", "nas_status", "nas_overview",
                  "docker_containers", "docker_logs", "docker_restart"):
        assert shown in names, shown
    # 다시 키를 빼면 도구도 내려감
    setting(gemini_api_key="", openrouter_api_key="", kakao_rest_key="", dsm_url="")
    server.sync_tool_registration()
    names = _tool_names()
    assert "ask_gemini" not in names and "nas_status" not in names


def test_build_app_loads_runtime_config_and_serves_admin(rt, setting, data_dir):
    """재시작(build_app) 때 runtime_config.json 을 먼저 읽어 조건부 도구가 켜지고 관리 API가 보인다."""
    setting(admin_api_token="adm-token-9999")
    f = runtime_config.path()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"gemini_api_key": "AIza-preloaded-key-7777"}), encoding="utf-8")
    app = server.build_app()
    with TestClient(app, base_url="http://localhost") as c:
        from app.config import settings
        assert settings.gemini_api_key == "AIza-preloaded-key-7777"
        assert "ask_gemini" in _tool_names()
        r = c.get("/api/admin/status", headers={"Authorization": "Bearer adm-token-9999"})
        assert r.status_code == 200
        assert r.json()["integrations"]["gemini"]["fields"]["gemini_api_key"]["value"] == "••••7777"
        assert "AIza-preloaded-key-7777" not in r.text
        assert c.get("/api/admin/status").status_code == 401
        assert c.post("/api/admin/config", headers={"Authorization": "Bearer adm-token-9999"},
                      json={"gemini_api_key": ""}).status_code == 200
        assert settings.gemini_api_key == "" and "ask_gemini" not in _tool_names()
        assert c.get("/health").status_code == 200


def test_conditional_tools_keep_permissions(rt, setting):
    """조건부 등록된 도구도 권한 검사(needs)를 그대로 한다."""
    from app import users
    setting(gemini_api_key="gk")
    server.sync_tool_registration()
    tok = users.current.set(users.User(name="엄마", token="t", perms=["research"]))
    try:
        assert asyncio.run(server.ask_gemini("hi")).startswith("🔒")
    finally:
        users.current.reset(tok)
    # 권한이 없으면 도구 결과가 🔒 이므로 MCP 등록 자체는 되어 있어도 된다
    assert "ask_gemini" in _tool_names()
