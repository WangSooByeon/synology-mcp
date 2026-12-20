import asyncio
import json

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import admin, agent, server, users

AUTH = {"Authorization": "Bearer adm-token-1234"}


@pytest.fixture
def client(data_dir, setting):
    setting(admin_api_token="adm-token-1234", admin_cors_origins="*", owner_id="admin", owner_password="")
    app = Starlette(routes=[
        Route("/api/admin/chat", admin.chat_endpoint, methods=["POST", "DELETE", "OPTIONS"]),
    ])
    admin._chat_busy.clear()
    yield TestClient(app, base_url="http://localhost")
    admin._chat_busy.clear()


# ---- 인증·라우트 ----------------------------------------------------------------

def test_admin_chat_requires_bearer(client, setting):
    r = client.post("/api/admin/chat", json={"message": "안녕"})
    assert r.status_code == 401 and r.headers.get("www-authenticate") == "Bearer"
    r = client.delete("/api/admin/chat")
    assert r.status_code == 401
    r = client.post("/api/admin/chat", headers={"Authorization": "Bearer wrong-token-9999"}, json={"message": "안녕"})
    assert r.status_code == 401
    setting(admin_api_token="")
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕"})
    assert r.status_code == 503 and r.json()["error"] == "disabled"


def test_admin_chat_cors_preflight(client):
    r = client.options("/api/admin/chat", headers={
        "Origin": "https://miniapp.example",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization, content-type",
    })
    assert r.status_code == 204
    assert "POST" in r.headers["access-control-allow-methods"]
    assert "DELETE" in r.headers["access-control-allow-methods"]
    assert "Authorization" in r.headers["access-control-allow-headers"]


def test_admin_chat_route_registered_on_server():
    paths = {getattr(r, "path", "") for r in server.mcp._custom_starlette_routes}
    assert "/api/admin/chat" in paths


# ---- POST /api/admin/chat --------------------------------------------------------

def _fake_chat(monkeypatch, reply="안녕하세요! 도와드릴게요.", model="gemini-3-flash", engine="gemini",
               tools=None, error=None, calls=None):
    async def fake(user, history, text):
        if calls is not None:
            calls.append({"user": user.name, "history": list(history), "text": text})
        if error is not None:
            raise error
        return agent.ChatResult(reply=reply, engine=engine, model=model,
                                tools_used=list(tools or []), elapsed_ms=12)
    monkeypatch.setattr(agent, "chat", fake)


def test_admin_chat_basic_response_and_history(client, monkeypatch):
    calls = []
    _fake_chat(monkeypatch, reply="오늘은 맑아요", model="gemini-3-flash", engine="gemini",
               tools=["naver_search"], calls=calls)

    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "오늘 날씨 어때?"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["reply"] == "오늘은 맑아요"
    assert j["model"] == "gemini-3-flash" and j["engine"] == "gemini"
    assert j["tools_used"] == ["naver_search"]
    assert isinstance(j["elapsed_ms"], int) and j["elapsed_ms"] >= 0
    assert j["session_id"] == "miniapp"
    assert "reset" not in j
    # 기본 권한은 주인, 첫 질문은 빈 대화 기록으로
    assert calls[0] == {"user": "owner", "history": [], "text": "오늘 날씨 어때?"}

    # 두 번째 질문에는 앞 질문·답이 history 로 이어진다
    r2 = client.post("/api/admin/chat", headers=AUTH, json={"message": "내일은?"})
    assert r2.status_code == 200
    assert [m["role"] for m in calls[1]["history"]] == ["user", "assistant"]
    assert calls[1]["history"][0]["content"] == "오늘 날씨 어때?"
    assert calls[1]["history"][1]["content"] == "오늘은 맑아요"
    assert calls[1]["text"] == "내일은?"


def test_admin_chat_sessions_are_separate(client, monkeypatch):
    calls = []
    _fake_chat(monkeypatch, calls=calls)
    assert client.post("/api/admin/chat", headers=AUTH, json={"message": "A질문"}).status_code == 200
    assert client.post("/api/admin/chat", headers=AUTH,
                       json={"message": "B질문", "session_id": "owner"}).status_code == 200
    assert calls[1]["history"] == []          # 다른 세션은 기록이 안 섞인다
    assert client.post("/api/admin/chat", headers=AUTH, json={"message": "A2"}).status_code == 200
    assert len(calls[2]["history"]) == 2      # miniapp 세션에만 앞 대화 2개
    assert admin.chat_history("owner")[0]["content"] == "B질문"


def test_admin_chat_reset_by_flag_and_command(client, monkeypatch):
    calls = []
    _fake_chat(monkeypatch, calls=calls)
    client.post("/api/admin/chat", headers=AUTH, json={"message": "질문1"})
    client.post("/api/admin/chat", headers=AUTH, json={"message": "질문2"})
    assert len(admin.chat_history("miniapp")) == 4

    # reset: true → 기록 삭제 + 안내 응답 (AI 호출 안 함)
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "x", "reset": True})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["reset"] is True and j["cleared"] == 4
    assert j["session_id"] == "miniapp" and j["tools_used"] == []
    assert "새 대화" in j["reply"]
    assert admin.chat_history("miniapp") == []
    assert len(calls) == 2

    # message == "/초기화" 도 같은 동작
    client.post("/api/admin/chat", headers=AUTH, json={"message": "질문3"})
    assert len(admin.chat_history("miniapp")) == 2
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "/초기화"})
    assert r.status_code == 200 and r.json()["reset"] is True and r.json()["cleared"] == 2
    assert admin.chat_history("miniapp") == []
    # 다른 세션은 그대로
    client.post("/api/admin/chat", headers=AUTH, json={"message": "다른세션", "session_id": "other"})
    client.post("/api/admin/chat", headers=AUTH, json={"message": "/초기화"})
    assert len(admin.chat_history("other")) == 2


def test_admin_chat_delete_resets_session(client, monkeypatch):
    calls = []
    _fake_chat(monkeypatch, calls=calls)
    client.post("/api/admin/chat", headers=AUTH, json={"message": "지울 질문"})
    client.post("/api/admin/chat", headers=AUTH, json={"message": "남길 질문", "session_id": "keep"})

    r = client.delete("/api/admin/chat?session_id=miniapp", headers=AUTH)
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["reset"] is True and j["cleared"] == 2 and j["session_id"] == "miniapp"
    assert admin.chat_history("miniapp") == []
    assert len(admin.chat_history("keep")) == 2

    # 본문으로도 초기화 가능하고, 기본 세션(miniapp)도 지울 수 있다
    r = client.request("DELETE", "/api/admin/chat", headers=AUTH, json={"session_id": "keep"})
    assert r.status_code == 200 and r.json()["cleared"] == 2
    assert admin.chat_history("keep") == []
    r = client.delete("/api/admin/chat", headers=AUTH)
    assert r.status_code == 200 and r.json()["session_id"] == "miniapp" and r.json()["cleared"] == 0


def test_admin_chat_validation_errors(client, monkeypatch):
    _fake_chat(monkeypatch)
    r = client.post("/api/admin/chat", headers={**AUTH, "Content-Type": "application/json"}, content=b"not json")
    assert r.status_code == 400 and r.json()["ok"] is False and r.json()["error"] == "bad_request"
    r = client.post("/api/admin/chat", headers=AUTH, json=[1, 2])
    assert r.status_code == 400
    r = client.post("/api/admin/chat", headers=AUTH, json={})
    assert r.status_code == 400 and r.json()["error"] == "bad_request"
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "   "})
    assert r.status_code == 400
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": 123})
    assert r.status_code == 400
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕", "reset": "yes"})
    assert r.status_code == 400
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕", "session_id": "bad id!!"})
    assert r.status_code == 400 and "session_id" in r.json()["message"]
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "가" * (admin.CHAT_MAX_CHARS + 1)})
    assert r.status_code == 400 and "길어요" in r.json()["message"]
    # 없는 사용자 지정
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕", "user": "없는사람"})
    assert r.status_code == 404 and r.json()["error"] == "unknown_user"


def test_admin_chat_optional_user_uses_their_perms(client, monkeypatch):
    calls = []
    _fake_chat(monkeypatch, calls=calls)
    users.add("엄마", ["research", "memory"], password="haha1234")
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕", "user": "엄마"})
    assert r.status_code == 200 and calls[0]["user"] == "엄마"
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕", "user": "owner"})
    assert r.status_code == 200 and calls[1]["user"] == "owner"


def test_admin_chat_errors_do_not_pollute_history(client, monkeypatch):
    calls = []
    _fake_chat(monkeypatch, error=agent.AgentError("무료 AI들이 지금 붐벼요"), calls=calls)
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "실패할 질문"})
    assert r.status_code == 502
    j = r.json()
    assert j["ok"] is False and j["error"] == "agent_error" and "붐벼요" in j["message"]
    assert admin.chat_history("miniapp") == []   # 실패한 질문은 기록에 남지 않는다

    # 예상 밖 오류 → 500 server_error
    async def boom(user, history, text):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(agent, "chat", boom)
    r = client.post("/api/admin/chat", headers=AUTH, json={"message": "또"})
    assert r.status_code == 500 and r.json()["error"] == "server_error"
    assert admin.chat_history("miniapp") == []

    # 성공하면 그제서야 기록에 남고, 다음 질문에 이어진다
    _fake_chat(monkeypatch, calls=calls)
    assert client.post("/api/admin/chat", headers=AUTH, json={"message": "성공 질문"}).status_code == 200
    assert calls[-1]["history"] == []
    assert [m["content"] for m in admin.chat_history("miniapp")] == ["성공 질문", "안녕하세요! 도와드릴게요."]


def test_admin_chat_busy_session(client, monkeypatch):
    _fake_chat(monkeypatch)
    admin._chat_busy.add("miniapp")
    try:
        r = client.post("/api/admin/chat", headers=AUTH, json={"message": "안녕"})
        assert r.status_code == 409 and r.json()["error"] == "busy"
    finally:
        admin._chat_busy.discard("miniapp")
    # 다른 세션은 영향 없음
    assert client.post("/api/admin/chat", headers=AUTH,
                       json={"message": "안녕", "session_id": "other"}).status_code == 200


# ---- agent.chat (진입 함수) -------------------------------------------------------

def test_agent_chat_free_first_gemini_before_claude(setting, data_dir, monkeypatch):
    setting(anthropic_api_key="sk-test", claude_monthly_usd=0, gemini_api_key="g-test")
    seen = {}

    async def fake_claude(*a, **kw):
        raise AssertionError("free_first 이면 Claude 를 쓰면 안 된다")

    async def fake_free(user, history, text, tools, trace=None, system_text=None, budget=150):
        seen["system_text"] = system_text
        trace["model"] = "gemini-3-flash"
        trace.setdefault("tools_used", []).extend(["memory_search", "naver_search", "memory_search"])
        return "찾아봤어요", "gemini"

    monkeypatch.setattr(agent, "_claude", fake_claude)
    monkeypatch.setattr(agent, "_free", fake_free)
    res = asyncio.run(agent.chat(users.owner(), [], "내 기억 찾아줘"))
    assert res.reply == "찾아봤어요" and res.engine == "gemini" and res.model == "gemini-3-flash"
    assert res.tools_used == ["memory_search", "naver_search"]  # 순서 유지, 중복 제거
    assert res.elapsed_ms >= 0
    assert "NAS AI" in seen["system_text"]   # 웹/미니앱용 시스템 프롬프트


def test_agent_oai_loop_records_tools_and_model(setting, data_dir):
    setting(data_dir=str(data_dir))
    seen = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        seen.append(body)
        if len(seen) == 1:
            msg = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "memory_search", "arguments": '{"query": ""}'}}]}
        else:
            msg = {"role": "assistant", "content": "찾아봤어요"}
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    async def run():
        trace = {"model": "", "tools_used": []}
        tools = await agent.tool_specs(users.owner())
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            out = await agent._oai_loop(c, "https://x/chat", {}, "gemini-x", users.owner(), [], "내 기억", tools,
                                        trace=trace, system_text="웹 프롬프트")
        return out, trace

    out, trace = asyncio.run(run())
    assert out == "찾아봤어요"
    assert trace["model"] == "gemini-x" and trace["tools_used"] == ["memory_search"]
    assert seen[0]["messages"][0]["content"].startswith("웹 프롬프트")
    # 권한 없는 도구는 trace 에 기록되지 않는다
    mom = users.add("엄마", ["research"], password="haha1234")[0]
    trace2 = {"model": "", "tools_used": []}
    asyncio.run(agent.run_tool(mom, "nas_read_file", {"path": "x"}, trace=trace2))
    assert trace2["tools_used"] == []
