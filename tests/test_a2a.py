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


def _admin_client(setting, data_dir, monkeypatch):
    setting(admin_api_token="adm-test")
    return _client(setting, data_dir, monkeypatch)


def test_a2a_token_issue_and_use(setting, data_dir, monkeypatch):
    seen = {}
    async def fake_chat(user, history, text, *, free_first=True, surface="web"):
        seen["name"], seen["perms"] = user.name, list(user.perms)
        return agent.ChatResult(reply="ok", engine="fake", model="fake")
    with _admin_client(setting, data_dir, monkeypatch) as c:
        monkeypatch.setattr(agent, "chat", fake_chat)
        h = {"Authorization": "Bearer adm-test"}
        # 관리자 인증 없이는 발급 불가
        assert c.post("/api/admin/a2a-tokens",
                      json={"name": "muse-1", "agent": "muse"}).status_code == 401
        r = c.post("/api/admin/a2a-tokens",
                   json={"name": "muse-1", "agent": "muse", "expires_days": 30}, headers=h)
        assert r.status_code == 201
        plain = r.json()["token"]
        assert plain.startswith("a2a_") and "token_hash" not in r.text
        # 목록에는 평문·해시가 없다
        lst = c.get("/api/admin/a2a-tokens", headers=h).json()["tokens"]
        assert lst[0]["name"] == "muse-1" and plain not in str(lst)
        # DB에는 해시만
        from app import db
        row = db.conn().execute("SELECT token_hash FROM a2a_tokens").fetchone()
        assert plain not in row[0] and len(row[0]) == 64
        # 전용 토큰으로 작업 실행: user 권한, 주인 승격 없음
        tid = _rpc(c, "message/send", {"text": "안녕"}, token=plain).json()["result"]["id"]
        for _ in range(50):
            got = _rpc(c, "tasks/get", {"id": tid}, token=plain).json()["result"]
            if got["status"]["state"] == "completed":
                break
            time.sleep(0.1)
        assert got["status"]["state"] == "completed"
        assert seen["name"] == "a2a:muse" and seen["perms"] == ["research"]
        assert got["metadata"]["token_name"] == "muse-1"
        assert got["metadata"]["agent"] == "muse"
        # 감사 로그에 토큰 이름·에이전트만, 원문·해시 없음
        from app import db as _db
        details = " ".join(r["detail"] for r in _db.audit_recent(20))
        assert "token=muse-1" in details and plain not in details and row[0] not in details


def test_a2a_token_revoke_and_expiry(setting, data_dir, monkeypatch):
    with _admin_client(setting, data_dir, monkeypatch) as c:
        h = {"Authorization": "Bearer adm-test"}
        r = c.post("/api/admin/a2a-tokens",
                   json={"name": "arari-1", "agent": "arari"}, headers=h)
        plain, tid = r.json()["token"], r.json()["record"]["id"]
        assert _rpc(c, "message/send", {"text": "x"}, token=plain).status_code == 200
        # 1클릭 폐기 후에는 401
        assert c.post("/api/admin/a2a-tokens/revoke",
                      json={"id": tid}, headers=h).status_code == 200
        assert _rpc(c, "message/send", {"text": "x"}, token=plain).status_code == 401
        # 만료된 토큰도 401
        rec, plain2 = a2a.issue_token("old", "claude", expires_days=1)
        from app import db
        with db.write_tx() as conn:
            conn.execute("UPDATE a2a_tokens SET expires_at=? WHERE id=?",
                         (time.time() - 1, rec["id"]))
        assert a2a.verify_token(plain2) is None
        assert _rpc(c, "message/send", {"text": "x"}, token=plain2).status_code == 401


def test_expires_days_validation(setting, data_dir, monkeypatch):
    import math
    import pytest
    with _admin_client(setting, data_dir, monkeypatch) as c:
        for bad in (True, False, math.nan, math.inf, -1, 0, "30", 3651):
            with pytest.raises(ValueError):
                a2a.issue_token("t", "muse", expires_days=bad)
        h = {"Authorization": "Bearer adm-" + "test"}
        for bad in (True, -1, "30"):
            r = c.post("/api/admin/a2a-tokens",
                       json={"name": "t", "agent": "muse", "expires_days": bad}, headers=h)
            assert r.status_code == 400
        # JSON NaN 본문도 400
        r = c.post("/api/admin/a2a-tokens",
                   content='{"name":"t","agent":"muse","expires_days":NaN}',
                   headers={**h, "Content-Type": "application/json"})
        assert r.status_code == 400


def test_agent_card_no_personal_info(setting, data_dir, monkeypatch):
    with _client(setting, data_dir, monkeypatch) as c:
        card = c.get("/.well-known/agent-card.json").json()
        text = str(card)
        assert "왕수" not in text and "NAS" not in text
        assert card["name"] == "family-ai"


def test_status_message_and_stage_timestamps(setting, data_dir, monkeypatch):
    import asyncio
    task = a2a.create_task("owner", "hello")
    view = a2a.task_view(task)
    assert view["metadata"]["status_message"] == "작업 접수됨"
    assert view["status"]["message"]["parts"][0]["text"] == "작업 접수됨"

    async def fake_chat(user, history, text, **kw):
        # 실행 중에는 AI 대기 단계가 기록돼 있어야 한다
        mid = a2a.get_task(task["id"])
        assert mid["status_message"] == "AI 응답 대기 중"
        assert mid["stage_started_at"] and mid["stage_ai_waiting_at"]
        assert mid["stage_ai_waiting_at"] >= mid["stage_started_at"]
        class R:
            reply = "ok"
        return R()
    monkeypatch.setattr("app.agent.chat", fake_chat)
    monkeypatch.setattr("app.users.get", lambda name: object())
    asyncio.run(a2a.run_task(task["id"]))
    done = a2a.task_view(a2a.get_task(task["id"]))
    assert done["status"]["state"] == "completed"
    assert done["metadata"]["status_message"] == "완료"
    ts = done["metadata"]["stage_timestamps"]
    assert ts["started_at"] and ts["ai_waiting_at"] and ts["finished_at"]
    assert ts["finished_at"] >= ts["ai_waiting_at"]


def test_last_used_at_and_rate_limit(setting, data_dir, monkeypatch):
    rec, plain = a2a.issue_token("t1", "muse")
    assert rec["last_used_at"] is None
    assert a2a.verify_token(plain) is not None
    listed = [t for t in a2a.list_tokens() if t["id"] == rec["id"]][0]
    assert listed["last_used_at"] is not None
    # 분당 10회 초과 시 rate_limited
    for _ in range(a2a.RATE_LIMIT_PER_MINUTE):
        a2a.create_task("a2a:muse", "x")
    assert a2a.rate_limited("a2a:muse") is True
    assert a2a.rate_limited("a2a:other") is False
