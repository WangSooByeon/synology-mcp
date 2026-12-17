import asyncio
import json
from types import SimpleNamespace

import httpx
from starlette.testclient import TestClient

from app import agent, kakaochat, server, users


def _mom():
    asyncio.run(server.user_add("엄마", password="pass12345"))
    return users.get("엄마")


def _body(key="kakao-user-1", text="안녕", cb=""):
    ur = {"utterance": text, "user": {"id": key, "type": "botUserKey", "properties": {"botUserKey": key}}}
    if cb:
        ur["callbackUrl"] = cb
    return {"userRequest": ur, "bot": {"id": "b"}, "action": {"params": {}}}


def _text(resp: dict) -> str:
    return "\n".join(o["simpleText"]["text"] for o in resp["template"]["outputs"])


def test_link_with_code(setting, data_dir):
    setting(kakao_skill_secret="s3cret")
    mom = _mom()
    assert "먼저 계정을 연결" in _text(asyncio.run(kakaochat.handle("k1", "안녕")))
    tok = users.current.set(mom)
    try:
        out = asyncio.run(server.kakao_chat_link())
    finally:
        users.current.reset(tok)
    code = out.split("연결 ")[1][:6]
    assert "✅ 엄마 님" in _text(asyncio.run(kakaochat.handle("k1", f"연결 {code}")))
    assert kakaochat.user_for("k1").name == "엄마"
    # 같은 코드는 한 번만
    assert "맞지 않거나" in _text(asyncio.run(kakaochat.handle("k2", f"연결 {code}")))
    assert kakaochat.user_for("k2") is None


def test_wrong_codes_lock(setting, data_dir):
    setting(kakao_skill_secret="s3cret")
    for _ in range(5):
        asyncio.run(kakaochat.handle("k9", "연결 000000"))
    code = kakaochat.new_code("owner")
    assert "막혔어요" in _text(asyncio.run(kakaochat.handle("k9", f"연결 {code}")))


def test_skill_route_secret_and_quick_answer(setting, data_dir, monkeypatch):
    setting(kakao_skill_secret="s3cret")
    code = kakaochat.new_code("owner")
    asyncio.run(kakaochat.handle("kk", f"연결 {code}"))

    async def fake_answer(user, hist, text):
        return f"{user.name}:{text}:{len(hist)}", "gemini"

    monkeypatch.setattr(agent, "answer", fake_answer)
    app = server.build_app()
    with TestClient(app) as c:
        assert c.post("/kakao/skill/wrong", json=_body("kk")).status_code == 404
        r = c.post("/kakao/skill/s3cret", json=_body("kk", "질문1"))
        assert r.status_code == 200 and _text(r.json()) == "owner:질문1:0"
        r = c.post("/kakao/skill/s3cret", json=_body("kk", "질문2"))
        assert _text(r.json()) == "owner:질문2:2"  # 앞 대화 2개가 이어짐
        assert "새 대화" in _text(c.post("/kakao/skill/s3cret", json=_body("kk", "새 대화")).json())
        assert _text(c.post("/kakao/skill/s3cret", json=_body("kk", "질문3")).json()) == "owner:질문3:0"
    log = kakaochat.recent_log("owner")
    assert [r["role"] for r in log] == ["user", "bot", "user", "bot", "user", "bot"]


def test_callback_flow(setting, data_dir, monkeypatch):
    setting(kakao_skill_secret="s3cret")
    asyncio.run(kakaochat.handle("kc", f"연결 {kakaochat.new_code('owner')}"))
    sent = {}

    async def fake_answer(user, hist, text):
        await asyncio.sleep(0.05)
        return "긴 답", "claude"

    async def fake_post(url, payload):
        sent["url"], sent["payload"] = url, payload

    monkeypatch.setattr(agent, "answer", fake_answer)
    monkeypatch.setattr(kakaochat, "_post_callback", fake_post)

    async def run():
        r = await kakaochat.handle("kc", "알려줘", "https://bot-api.kakao.com/v1/callback/abc")
        assert r["useCallback"] is True and "생각 중" in r["data"]["text"]
        await asyncio.gather(*list(kakaochat._tasks))
        # 카카오가 아닌 주소는 콜백으로 안 씀
        r2 = await kakaochat.handle("kc", "또", "https://evil.example.com/cb")
        assert "template" in r2

    asyncio.run(run())
    assert sent["url"].startswith("https://bot-api.kakao.com/")
    assert _text(sent["payload"]) == "긴 답"


def test_bubbles_split():
    parts = kakaochat.bubbles("가" * 3500)
    assert len(parts) == 3 and all(len(p) <= 1000 for p in parts) and "잘랐어요" in parts[-1]
    assert kakaochat.bubbles("짧은 답") == ["짧은 답"]


def test_tools_follow_permissions(setting, data_dir):
    mom = _mom()
    names = {t["name"] for t in asyncio.run(agent.tool_specs(mom))}
    assert {"research", "memory_save", "price_watch_list", "help"} <= names
    assert not names & {"nas_read_file", "obsidian_write", "user_add", "browser_act", "photo_apply", "location_now"}
    owner_names = {t["name"] for t in asyncio.run(agent.tool_specs(users.owner()))}
    assert {"nas_read_file", "obsidian_write", "location_now"} <= owner_names
    assert "user_add" not in owner_names
    out, err = asyncio.run(agent.run_tool(mom, "nas_read_file", {"path": "x"}))
    assert err
    out, err = asyncio.run(agent.run_tool(mom, "memory_save", {"content": "엄마는 단 음식을 싫어함", "kind": "preference"}))
    assert not err
    # 엄마 기억에만 저장됨
    assert "싫어함" in asyncio.run(agent.run_tool(mom, "memory_search", {"query": "단 음식"}))[0]
    assert "싫어함" not in asyncio.run(agent.run_tool(users.owner(), "memory_search", {"query": "단 음식"}))[0]


def test_claude_only_with_permission_and_budget(setting, data_dir):
    setting(anthropic_api_key="sk-test", claude_monthly_usd=1.0)
    mom = _mom()
    assert agent.claude_allowed(mom)[0] is False
    assert agent.claude_allowed(users.owner())[0] is True
    agent.add_usage("owner", "claude", 10, 10, 1.5)
    ok, note = agent.claude_allowed(users.owner())
    assert ok is False and "한도" in note


def test_clean_schema():
    s = {"title": "X", "type": "object", "properties": {"a": {"anyOf": [{"type": "string"}, {"type": "null"}],
                                                              "default": None, "title": "A"}}}
    assert agent._clean_schema(s) == {"type": "object", "properties": {"a": {"type": "string", "default": None}}}


class _Block(SimpleNamespace):
    pass


def test_claude_tool_loop(setting, data_dir, monkeypatch):
    import anthropic

    setting(anthropic_api_key="sk-test", claude_monthly_usd=0)
    calls = []

    class FakeMessages:
        async def create(self, **kw):
            calls.append(kw)
            usage = SimpleNamespace(input_tokens=1000, output_tokens=100, cache_read_input_tokens=0,
                                    cache_creation_input_tokens=0)
            if len(calls) == 1:
                return SimpleNamespace(stop_reason="tool_use", usage=usage, content=[
                    _Block(type="tool_use", id="t1", name="memory_save",
                           input={"content": "카톡에서 저장한 기억", "kind": "note"})])
            return SimpleNamespace(stop_reason="end_turn", usage=usage,
                                   content=[_Block(type="text", text="저장했어요!")])

    class FakeClient:
        def __init__(self, **kw):
            self.beta = SimpleNamespace(messages=FakeMessages())

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClient)
    out, engine = asyncio.run(agent.answer(users.owner(), [], "이거 기억해줘"))
    assert (out, engine) == ("저장했어요!", "claude")
    assert calls[0]["model"] == "claude-opus-5-5" and calls[0]["fallbacks"] == "default"
    tr = calls[1]["messages"][-2]["content"][0]
    assert tr["type"] == "tool_result" and tr["tool_use_id"] == "t1" and not tr["is_error"]
    assert "카톡에서 저장한 기억" in asyncio.run(server.memory_search("카톡에서"))
    assert agent.claude_spent() > 0


def test_openai_compatible_loop(setting, data_dir):
    mom = _mom()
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
        tools = await agent.tool_specs(mom)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await agent._oai_loop(c, "https://x/chat", {}, "m", mom, [], "내 기억", tools)

    assert asyncio.run(run()) == "찾아봤어요"
    assert seen[1]["messages"][-1]["role"] == "tool"
    assert all("title" not in json.dumps(t["function"]["parameters"]) for t in seen[0]["tools"])
