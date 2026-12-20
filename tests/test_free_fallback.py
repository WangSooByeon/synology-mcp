"""무료 AI 순서·건너뛰기·재시도 규칙 (네트워크 없이 _oai_loop 를 바꿔 끼워 확인)."""
import asyncio

import pytest

from app import agent, gemini, users


@pytest.fixture
def keys(setting, monkeypatch):
    setting(groq_api_key="g", gemini_api_key="k", openrouter_api_key="", groq_model="openai/gpt-oss-120b")
    agent._last_win.clear()
    agent._cooldown.clear()

    async def pick(*a, **k):
        return ["gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash"]

    monkeypatch.setattr(gemini, "pick_models", pick)


def _script(monkeypatch, plan):
    """plan: 모델 이름 → 순서대로 돌려줄 결과 목록(문자열=답, Exception=실패). 부른 순서를 기록한다."""
    calls = []

    async def fake(c, url, headers, model, user, history, text, tools, trace=None, system_text=None, **kw):
        calls.append((model, kw.get("temperature")))
        if trace is not None:
            trace["model"] = model
        res = plan.get(model, [agent.AgentError(f"{model}: 500 x")])
        r = res.pop(0) if len(res) > 1 else res[0]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(agent, "_oai_loop", fake)
    return calls


def _run(text="안녕", budget=40):
    return asyncio.run(agent._free(users.owner(), [], text, [], budget=budget))


def test_order_groq_then_stable_gemini_then_newest(keys, monkeypatch):
    calls = _script(monkeypatch, {"gemini-helium": ["답"]})
    out, engine = _run()
    assert (out, engine) == ("답", "gemini")
    assert [m for m, _ in calls] == ["openai/gpt-oss-120b", "gemini-4-hydrogen", "gemini-helium"]


def test_last_winner_goes_first(keys, monkeypatch):
    _script(monkeypatch, {"gemini-helium": ["답"]})
    _run()
    calls = _script(monkeypatch, {"gemini-helium": ["또 답"]})
    out, _ = _run()
    assert out == "또 답" and calls[0][0] == "gemini-helium"


def test_429_model_is_skipped_for_a_while(keys, monkeypatch):
    calls = _script(monkeypatch, {"openai/gpt-oss-120b": [agent.AgentError("openai/gpt-oss-120b: 429 rate")],
                                  "gemini-4-hydrogen": ["답"]})
    _run()
    assert calls[0][0] == "openai/gpt-oss-120b"
    agent._last_win.clear()
    calls = _script(monkeypatch, {"gemini-4-hydrogen": ["답"]})
    _run()
    assert "openai/gpt-oss-120b" not in [m for m, _ in calls]


def test_503_is_retried_once(keys, monkeypatch):
    monkeypatch.setattr(agent.asyncio, "sleep", _no_sleep)
    calls = _script(monkeypatch, {"gemini-4-hydrogen": [agent.AgentError("gemini-4-hydrogen: 503 busy"), "답"]})
    out, _ = _run()
    assert out == "답" and [m for m, _ in calls].count("gemini-4-hydrogen") == 2


def test_groq_tool_call_400_retries_with_low_temperature(keys, monkeypatch):
    err = agent.AgentError("openai/gpt-oss-120b: 400 Tool call validation failed")
    calls = _script(monkeypatch, {"openai/gpt-oss-120b": [err, "그록 답"]})
    out, engine = _run()
    assert (out, engine) == ("그록 답", "groq")
    assert calls[:2] == [("openai/gpt-oss-120b", None), ("openai/gpt-oss-120b", 0.2)]


def test_all_fail_reports_each_provider(keys, monkeypatch):
    _script(monkeypatch, {})
    with pytest.raises(agent.AgentError) as e:
        _run(text="안녕")
    msg = str(e.value)
    assert "Groq" in msg and "Gemini" in msg and "OpenRouter: 키가 없어" in msg


def test_timing_line_is_logged(keys, monkeypatch, caplog):
    _script(monkeypatch, {"openai/gpt-oss-120b": ["답"]})
    with caplog.at_level("INFO", logger="app.agent"):
        _run()
    line = [r.getMessage() for r in caplog.records if "채팅 시간" in r.getMessage()]
    assert line and "Groq openai/gpt-oss-120b" in line[0] and "ok" in line[0]


def test_second_model_does_not_save_again():
    trace = {"_tool_tasks": {}, "model": "m1"}
    trace["_writes"] = {"memory_save": "m1"}
    trace["model"] = "m2"
    out = asyncio.run(agent._cached_tool(users.owner(), "memory_save", {"content": "x"}, trace))
    assert "이미 저장" in out


async def _no_sleep(*a, **k):
    return None
