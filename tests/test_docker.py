import asyncio
import json

import pytest

from app import dsm, server


class FakeDsm:
    """dsm.dsm.call 대신 쓰는 가짜 DSM 클라이언트."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def call(self, api, method, version=1, *, post=False, **params):
        self.calls.append({"api": api, "method": method, "version": version, "post": post, "params": params})
        r = self.handler(api, method, params)
        if isinstance(r, Exception):
            raise r
        return r


DSM_SETTING = dict(dsm_url="http://192.168.0.10:5000", dsm_user="watcher", dsm_password="pw-12345678")


def test_dsm_configured(setting):
    setting(**DSM_SETTING)
    assert dsm.configured()
    setting(dsm_url="")
    assert not dsm.configured()


def test_containers_parse_and_hide_env(setting, monkeypatch):
    setting(**DSM_SETTING)
    seen = []

    def handler(api, method, params):
        seen.append((api, method, params))
        return {
            "containers": [
                {
                    "name": "naver-mcp", "id": "abc123def4567890", "image": "ghcr.io/x/synology-mcp:latest",
                    "status": "running", "up_status": "Up 2 days (healthy)",
                    "State": {"Status": "running", "Running": True, "ExitCode": 0, "StartedAt": "2026-12-17T01:00:00Z",
                              "Health": {"Status": "healthy"}},
                    "Labels": {"com.docker.compose.project": "naver-mcp", "com.docker.compose.service": "naver-mcp",
                               "secret-label": "nope"},
                    "NetworkSettings": {"IPAddress": "172.1.0.2"}, "Env": ["SECRET=abc"],
                },
                {
                    "name": "traccar", "image": "traccar/traccar:latest", "status": "stopped",
                    "State": {"Status": "exited", "Running": False, "ExitCode": 137},
                },
            ]
        }

    monkeypatch.setattr(dsm, "dsm", FakeDsm(handler))
    cons = asyncio.run(dsm.containers())
    assert [c["name"] for c in cons] == ["naver-mcp", "traccar"]
    a, b = cons
    assert a["running"] is True and a["health"] == "healthy" and a["project"] == "naver-mcp"
    assert a["service"] == "naver-mcp" and a["id"] == "abc123def4567890" and a["up_status"].startswith("Up 2 days")
    assert b["running"] is False and b["exit_code"] == 137 and b["status"] == "stopped"
    # 환경변수(비밀 포함 가능)·라벨 원문·네트워크 정보는 돌려주지 않는다
    for key in ("Env", "Labels", "NetworkSettings", "State"):
        assert key not in a
    api, method, params = seen[0]
    assert (api, method) == ("SYNO.Docker.Container", "list")
    assert params["type"] == json.dumps("all") and params["limit"] == -1 and params["offset"] == 0


def test_containers_retries_plain_type_on_120(setting, monkeypatch):
    setting(**DSM_SETTING)
    seen = []

    def handler(api, method, params):
        seen.append(params["type"])
        if params["type"] == json.dumps("all"):
            raise dsm.DsmError("SYNO.Docker.Container.list 실패 (코드 120)", code=120)
        return {"containers": [{"name": "a", "status": "running", "State": {"Running": True}}]}

    monkeypatch.setattr(dsm, "dsm", FakeDsm(handler))
    cons = asyncio.run(dsm.containers())
    assert [c["name"] for c in cons] == ["a"] and seen == [json.dumps("all"), "all"]


def test_containers_error_not_retried_and_explained(setting, monkeypatch):
    setting(**DSM_SETTING)
    calls = []

    def handler(api, method, params):
        calls.append(method)
        raise dsm.DsmError("SYNO.Docker.Container.list 실패 (코드 102)", code=102)

    monkeypatch.setattr(dsm, "dsm", FakeDsm(handler))
    with pytest.raises(dsm.DsmError) as ei:
        asyncio.run(dsm.containers())
    assert len(calls) == 1 and ei.value.code == 102
    assert "Container Manager" in dsm.explain_docker_error(ei.value)
    assert "관리자 권한" in dsm.explain_docker_error(dsm.DsmError("x", code=105))
    assert "파라미터" in dsm.explain_docker_error(dsm.DsmError("x", code=120))
    assert "시작되지" in dsm.explain_docker_error(dsm.DsmError("x", code=1301))
    assert dsm.explain_docker_error(dsm.DsmError("그냥 오류")) == "그냥 오류"


def test_projects_normalize(setting, monkeypatch):
    setting(**DSM_SETTING)
    raw = {
        "uuid-1": {"id": "uuid-1", "name": "naver-mcp", "status": "RUNNING", "path": "/volume1/docker/naver-mcp",
                   "containerIds": ["c1", "c2"]},
        "uuid-2": {"name": "traccar", "state": "STOPPED", "share_path": "/docker/traccar"},
    }
    monkeypatch.setattr(dsm, "dsm", FakeDsm(lambda api, method, params: raw))
    projs = asyncio.run(dsm.projects())
    assert [p["name"] for p in projs] == ["naver-mcp", "traccar"]
    assert projs[0]["status"] == "running" and projs[0]["containers"] == ["c1", "c2"]
    assert projs[1]["status"] == "stopped" and projs[1]["path"] == "/docker/traccar"
    # {"projects": [...]} 래퍼도 허용
    assert dsm._norm_projects({"projects": [{"name": "p", "status": "RUNNING"}]})[0]["name"] == "p"


def test_container_logs(setting, monkeypatch):
    setting(**DSM_SETTING)
    fake = FakeDsm(lambda api, method, params: {
        "total": 2,
        "logs": [
            {"created": "2026-12-19T07:30:00.123Z", "stream": "stderr", "text": "Traceback: boom"},
            {"created": "2026-12-19T07:29:00Z", "stream": "stdout", "text": "server started"},
        ],
    })
    monkeypatch.setattr(dsm, "dsm", fake)
    logs = asyncio.run(dsm.container_logs("naver-mcp", lines=10, keyword="boom", level="error"))
    assert len(logs) == 2 and logs[0]["text"] == "Traceback: boom" and logs[0]["stream"] == "stderr"
    call = fake.calls[0]
    assert call["api"] == "SYNO.Docker.Container.Log" and call["method"] == "get"
    assert call["params"]["name"] == json.dumps("naver-mcp")
    assert call["params"]["sort_dir"] == "DESC" and call["params"]["limit"] == 10
    assert call["params"]["keyword"] == "boom" and call["params"]["level"] == "error"


def test_container_logs_retries_plain_name(setting, monkeypatch):
    setting(**DSM_SETTING)
    seen = []

    def handler(api, method, params):
        seen.append(params["name"])
        if params["name"] == json.dumps("naver-mcp"):
            raise dsm.DsmError("실패", code=120)
        return {"logs": [{"created": "t", "stream": "stdout", "text": "ok"}]}

    monkeypatch.setattr(dsm, "dsm", FakeDsm(handler))
    logs = asyncio.run(dsm.container_logs("naver-mcp", lines=999))
    assert logs[0]["text"] == "ok" and seen == [json.dumps("naver-mcp"), "naver-mcp"]


def test_restart_container_uses_post_and_quoted_name(setting, monkeypatch):
    setting(**DSM_SETTING)
    fake = FakeDsm(lambda api, method, params: {"name": "traccar", "cpu": 1, "memory": 100, "memoryPercent": 0.5})
    monkeypatch.setattr(dsm, "dsm", fake)
    res = asyncio.run(dsm.restart_container("traccar"))
    assert res["name"] == "traccar"
    call = fake.calls[0]
    assert (call["api"], call["method"]) == ("SYNO.Docker.Container", "restart")
    assert call["post"] is True and call["params"]["name"] == json.dumps("traccar")
    with pytest.raises(dsm.DsmError):
        asyncio.run(dsm.restart_container("  "))


def test_container_resources(setting, monkeypatch):
    setting(**DSM_SETTING)
    fake = FakeDsm(lambda api, method, params: {"resources": [
        {"name": "naver-mcp", "cpu": 2.5, "memory": 1048576, "memoryPercent": 12.3}]})
    monkeypatch.setattr(dsm, "dsm", fake)
    res = asyncio.run(dsm.container_resources())
    assert res["naver-mcp"]["cpu"] == 2.5 and res["naver-mcp"]["memory_percent"] == 12.3
    assert fake.calls[0]["api"] == "SYNO.Docker.Container.Resource"


def test_fmt_containers_and_overview():
    cons = [
        {"name": "naver-mcp", "image": "ghcr.io/x:latest", "running": True, "health": "healthy", "up_status": "Up 2 days",
         "project": "naver-mcp"},
        {"name": "traccar", "image": "traccar:latest", "running": False, "health": "", "up_status": "", "project": "traccar"},
    ]
    projs = [{"name": "naver-mcp", "status": "running", "path": "/volume1/docker/naver-mcp", "containers": ["a"]}]
    res = {"naver-mcp": {"cpu": 1.5, "memory_percent": 9.0}}
    out = dsm.fmt_containers(cons, projs, res)
    assert "도커 컨테이너 2개 (실행 1 · 중지 1)" in out and "naver-mcp" in out and "CPU 1.5%" in out
    assert "프로젝트 (1)" in out and "traccar" in out

    st = {
        "system": {"model": "DS918+", "firmware_ver": "DSM 7.2", "sys_temp": 41, "up_time": "3일"},
        "util": {"cpu": {"user_load": 5, "system_load": 3}, "memory": {"real_usage": 61}},
        "storage": {"volumes": [{"display_name": "볼륨 1", "size": {"total": str(4 * 1024**4), "used": str(1024**4)},
                                  "status": "normal"}],
                    "disks": [{"longName": "드라이브 1", "model": "WD", "temp": 37, "status": "normal", "smart_status": "normal"}]},
        "errors": [],
    }
    ov = dsm.fmt_overview(st, cons, projs, services=["Gemini: 켜짐"], errors=["도커: 일부"])
    assert ov.startswith("# NAS 한눈에")
    assert "DS918+" in ov and "CPU 8%" in ov and "(25%)" in ov and "37°C" in ov
    assert "도커: 2개 (실행 1 · 중지 1)" in ov and "Gemini: 켜짐" in ov and "일부 정보 못 가져옴" in ov
    assert "시스템 상태: 못 가져옴" in dsm.fmt_overview(None, None)


# ---- 서버 도구 -----------------------------------------------------------------


def test_nas_overview_tool(setting, monkeypatch):
    setting(**DSM_SETTING)

    async def fake_status():
        return {"system": {"model": "DS918+", "firmware_ver": "DSM 7.2", "sys_temp": 41, "up_time": "3일"},
                "util": {"cpu": {"user_load": 5, "system_load": 3}, "memory": {"real_usage": 61}},
                "storage": {"volumes": [], "disks": []}, "errors": []}

    async def fake_containers():
        return [{"name": "naver-mcp", "running": True, "up_status": "Up 2 days", "project": "naver-mcp"},
                {"name": "traccar", "running": False, "up_status": "", "project": "traccar"}]

    async def fake_projects():
        return [{"name": "naver-mcp", "status": "running", "path": "", "containers": []}]

    monkeypatch.setattr(dsm, "status", fake_status)
    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "projects", fake_projects)
    out = asyncio.run(server.nas_overview())
    assert "NAS 한눈에" in out and "DS918+" in out and "도커: 2개 (실행 1 · 중지 1)" in out
    assert "naver-mcp(running)" in out and "주요 서비스 연결" in out
    out2 = asyncio.run(server.nas_overview(include_stopped=False))
    assert "traccar" not in out2.split("## 주요 서비스")[0] or "도커: 1개" in out2


def test_docker_containers_tool(setting, monkeypatch):
    setting(**DSM_SETTING)

    async def fake_containers():
        return [{"name": "naver-mcp", "image": "img", "running": True, "health": "healthy", "up_status": "Up 1 day",
                 "project": "naver-mcp"}]

    async def fake_res():
        return {"naver-mcp": {"cpu": 3.0, "memory": 1, "memory_percent": 20.0}}

    async def fake_projects():
        return []

    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "container_resources", fake_res)
    monkeypatch.setattr(dsm, "projects", fake_projects)
    out = asyncio.run(server.docker_containers())
    assert "도커 컨테이너 1개 (실행 1 · 중지 0)" in out and "CPU 3.0%" in out
    setting(dsm_url="")
    assert asyncio.run(server.docker_containers()).startswith("❌")


def test_docker_logs_tool(setting, monkeypatch):
    setting(**DSM_SETTING)

    async def fake_containers():
        return [{"name": "naver-mcp", "running": True}, {"name": "traccar", "running": True}]

    async def fake_logs(name, lines=50, keyword="", level=""):
        return [{"created": "2026-12-19T07:30:00.123456Z", "stream": "stderr", "text": "x" * 700}]

    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "container_logs", fake_logs)
    out = asyncio.run(server.docker_logs("naver-mcp"))
    assert "# 도커 로그: naver-mcp" in out and "2026-12-19 07:30:00" in out and "…" in out
    out = asyncio.run(server.docker_logs("없는컨테이너"))
    assert out.startswith("❌") and "naver-mcp, traccar" in out
    setting(dsm_url="")
    assert asyncio.run(server.docker_logs("naver-mcp")).startswith("❌")


def test_docker_restart_tool_confirmation_and_guards(setting, monkeypatch):
    setting(**DSM_SETTING)
    state = {"running": True}
    restarted = []

    async def fake_containers():
        return [
            {"id": "abc123def4567890", "name": "naver-mcp", "running": True},
            {"id": "ffff", "name": "traccar", "running": state["running"]},
        ]

    async def fake_restart(name):
        restarted.append(name)
        state["running"] = True
        return {"name": name}

    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "restart_container", fake_restart)

    # 확인 없이 → 실행하지 않고 안내만
    out = asyncio.run(server.docker_restart("traccar"))
    assert out.startswith("⚠️") and "confirmed=True" in out and restarted == []
    # 오타/없는 이름
    out = asyncio.run(server.docker_restart("traccar2", confirmed=True))
    assert out.startswith("❌") and "naver-mcp, traccar" in out
    # 자기 자신(naver-mcp)은 확인해도 막는다
    out = asyncio.run(server.docker_restart("naver-mcp", confirmed=True))
    assert "이 MCP 서버" in out and restarted == []
    # 확인 후 실행
    out = asyncio.run(server.docker_restart("traccar", confirmed=True))
    assert restarted == ["traccar"] and out.startswith("✅") and "실행 중" in out


def test_docker_restart_blocks_self_by_hostname(setting, monkeypatch):
    setting(**DSM_SETTING)
    monkeypatch.setenv("HOSTNAME", "abc123def456")

    async def fake_containers():
        return [{"id": "abc123def4567890", "name": "mycontainer", "running": True}]

    async def fake_restart(name):
        raise AssertionError("재시작하면 안 됨")

    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "restart_container", fake_restart)
    out = asyncio.run(server.docker_restart("mycontainer", confirmed=True))
    assert "이 MCP 서버" in out


def test_docker_restart_error_message(setting, monkeypatch):
    setting(**DSM_SETTING)

    async def fake_containers():
        return [{"id": "x", "name": "traccar", "running": False}]

    async def fake_restart(name):
        raise dsm.DsmError("SYNO.Docker.Container.restart 실패 (코드 1301)", code=1301)

    monkeypatch.setattr(dsm, "containers", fake_containers)
    monkeypatch.setattr(dsm, "restart_container", fake_restart)
    out = asyncio.run(server.docker_restart("traccar", confirmed=True))
    assert out.startswith("❌") and "시작되지" in out
