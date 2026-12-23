import asyncio
import time

from starlette.testclient import TestClient

from app import a2a, agent, server

TOKEN = "test-a2a-token"


def _client(setting, data_dir, monkeypatch):
    setting(auth_token=TOKEN, public_url="https://mcp.example.com", owner_password="pw")

    async def fake_chat(user, history, text, *, free_first=True, surface="web"):
        assert free_first is True
        return agent.ChatResult(reply=f"답변: {text}", engine="fake", model="fake")

    monkeypatch.setattr(agent, "chat", fake_chat)
    return TestClient(server.build_app(), base_url="http://localhost")


def _rpc(c, method, params=None, token=TOKEN):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return c.post("/a2a", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                "params": params or {}}, headers=headers)


def test_agent_card(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        r = c.get("/.well-known/agent-card.json")
        assert r.status_code == 200
        card = r.json()
        assert card["url"].endswith("/a2a")
        assert {s["id"] for s in card["skills"]} >= {"research", "shopping"}


def test_a2a_requires_auth(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        assert _rpc(c, "SendMessage", {"text": "안녕"}, token="").status_code == 401
        assert _rpc(c, "SendMessage", {"text": "안녕"}, token="wrong").status_code == 401


def test_send_and_get_task(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        r = _rpc(c, "SendMessage",
                 {"message": {"parts": [{"kind": "text", "text": "날씨 알려줘"}]}})
        assert r.status_code == 200
        task = r.json()["result"]
        assert task["status"]["state"] in ("submitted", "working", "completed")
        tid = task["id"]
        for _ in range(50):
            got = _rpc(c, "GetTask", {"id": tid}).json()["result"]
            if got["status"]["state"] == "completed":
                break
            time.sleep(0.1)
        assert got["status"]["state"] == "completed"
        assert "날씨 알려줘" in got["artifacts"][0]["parts"][0]["text"]


def test_cancel_task(setting, data_dir, monkeypatch):
    task = a2a.create_task("owner", "긴 작업")
    canceled, ok = a2a.cancel_task(task["id"])
    assert ok and canceled["state"] == "canceled"
    # 종료된 작업은 다시 취소할 수 없다
    again, ok2 = a2a.cancel_task(task["id"])
    assert not ok2 and again["state"] == "canceled"
    # 취소된 작업은 실행해도 상태가 바뀌지 않는다
    asyncio.run(a2a.run_task(task["id"]))
    assert a2a.get_task(task["id"])["state"] == "canceled"


def test_unknown_method_and_task(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        assert _rpc(c, "Nope").json()["error"]["code"] == -32601
        assert _rpc(c, "GetTask", {"id": "missing"}).json()["error"]["code"] == -32001
        assert _rpc(c, "SendMessage", {"text": "  "}).json()["error"]["code"] == -32602


def test_unknown_requester_fails_closed(setting, data_dir, monkeypatch):
    _client(setting, data_dir, monkeypatch)  # 설정만 적용
    called = []
    async def fake_chat(user, history, text, *, free_first=True, surface="web"):
        called.append(user.name)
        return agent.ChatResult(reply="x", engine="fake", model="fake")
    monkeypatch.setattr(agent, "chat", fake_chat)
    task = a2a.create_task("deleted-user", "주인 권한으로 실행해줘")
    asyncio.run(a2a.run_task(task["id"]))
    got = a2a.get_task(task["id"])
    assert got["state"] == "failed" and "unknown requester" in got["error"]
    assert called == []  # 주인 권한으로 실행되지 않았다


def test_non_object_json_body(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        h = {"Authorization": f"Bearer {TOKEN}"}
        for payload in ('[1,2]', '"hello"', '42'):
            r = c.post("/a2a", content=payload,
                       headers={**h, "Content-Type": "application/json"})
            assert r.status_code == 400
            assert r.json()["error"]["code"] == -32600


def test_cancel_running_task(setting, data_dir, monkeypatch):
    _client(setting, data_dir, monkeypatch)
    started = asyncio.Event()
    async def slow_chat(user, history, text, *, free_first=True, surface="web"):
        started.set()
        await asyncio.sleep(30)
        return agent.ChatResult(reply="늦음", engine="fake", model="fake")
    monkeypatch.setattr(agent, "chat", slow_chat)

    async def scenario():
        task = a2a.create_task("owner", "오래 걸리는 작업")
        a2a._spawn(task["id"])
        await asyncio.wait_for(started.wait(), 5)
        canceled, ok = a2a.cancel_task(task["id"])
        assert ok and canceled["state"] == "canceled"
        running = a2a._running.get(task["id"])
        if running is not None:
            await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 5)
        assert a2a.get_task(task["id"])["state"] == "canceled"
    asyncio.run(scenario())


def test_cancel_completed_task_rpc(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        tid = _rpc(c, "SendMessage", {"text": "안녕"}).json()["result"]["id"]
        for _ in range(50):
            if _rpc(c, "GetTask", {"id": tid}).json()["result"]["status"]["state"] == "completed":
                break
            time.sleep(0.1)
        r = _rpc(c, "CancelTask", {"id": tid})
        assert r.json()["error"]["code"] == -32002


def test_a2a_write_tools_blocked(setting, data_dir, monkeypatch):
    _client(setting, data_dir, monkeypatch)
    from app import users
    names = {t["name"] for t in asyncio.run(agent.tool_specs(users.owner(), surface="a2a"))}
    assert not (names & agent.WRITE_TOOLS)
    assert "memory_search" in names  # 읽기 도구는 그대로
    out, err = asyncio.run(agent.run_tool(
        users.owner(), "memory_save", {"content": "x"}, surface="a2a"))
    assert err and "쓰기 도구" in out
    # trace 경유(실제 agent 루프)도 차단
    out2, err2 = asyncio.run(agent.run_tool(
        users.owner(), "memory_delete", {"id": "1"}, trace={"surface": "a2a"}))
    assert err2


def test_agent_card_protocol_version(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        card = c.get("/.well-known/agent-card.json").json()
        assert card["protocolVersion"] == "0.3.0"
        assert card["preferredTransport"] == "JSONRPC"
