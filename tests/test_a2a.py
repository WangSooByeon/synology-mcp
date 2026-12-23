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
    canceled = a2a.cancel_task(task["id"])
    assert canceled["state"] == "canceled"
    # 취소된 작업은 실행해도 상태가 바뀌지 않는다
    asyncio.run(a2a.run_task(task["id"]))
    assert a2a.get_task(task["id"])["state"] == "canceled"


def test_unknown_method_and_task(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        assert _rpc(c, "Nope").json()["error"]["code"] == -32601
        assert _rpc(c, "GetTask", {"id": "missing"}).json()["error"]["code"] == -32002
        assert _rpc(c, "SendMessage", {"text": "  "}).json()["error"]["code"] == -32602
