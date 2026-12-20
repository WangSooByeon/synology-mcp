import asyncio
import datetime as dt

from app import briefings, gemini, openrouter, server

KST = briefings.tz()


def _t(y, mo, d, h, mi):
    return dt.datetime(y, mo, d, h, mi, tzinfo=KST)


def test_due_slots_weekdays_and_once(data_dir):
    fri = _t(2026, 12, 18, 8, 21)  # 금요일
    kinds = [j.kind for j, _ in briefings.due(fri)]
    assert "증시브리핑" in kinds and "아침브리핑" in kinds  # 07:45 도 90분 안
    briefings._upsert("증시브리핑", last_slot="2026-12-18 08:20")
    assert "증시브리핑" not in [j.kind for j, _ in briefings.due(fri)]
    sat = _t(2026, 12, 19, 8, 21)
    assert "증시브리핑" not in [j.kind for j, _ in briefings.due(sat)]
    late = _t(2026, 12, 18, 10, 0)
    assert "아침브리핑" not in [j.kind for j, _ in briefings.due(late)]
    briefings.set_enabled("아침브리핑", False)
    assert "아침브리핑" not in [j.kind for j, _ in briefings.due(fri)]
    # 항공권: 하루 두 번, 3/10 지나면 끝
    assert [s for j, s in briefings.due(_t(2026, 12, 18, 19, 50)) if j.kind == "항공권"] == ["2026-12-18 19:47"]
    assert not [j for j, _ in briefings.due(_t(2027, 3, 11, 8, 50)) if j.kind == "항공권"]


def test_split_improve_and_clean():
    body, imp = briefings.split_improve("☀️ 아침 브리핑 12/18\n**뉴스**\n- a\n\n## 다음 번 개선점\n- 환율 새벽 종가 찾기")
    assert imp == "- 환율 새벽 종가 찾기"
    assert briefings.kakao_clean(body) == "☀️ 아침 브리핑 12/18\n뉴스\n- a"
    assert briefings.split_improve("그냥 글") == ("그냥 글", "")


def test_run_briefing_saves_reads_previous_and_sends(monkeypatch, data_dir, setting, tmp_path):
    setting(nas_save_dir=str(tmp_path / "MCP"))
    folder = tmp_path / "MCP" / briefings.FOLDER
    folder.mkdir(parents=True)
    (folder / "2026-12-17 아침브리핑.md").write_text("어제 뉴스 A\n## 다음 번 개선점\n- 금값 다시", encoding="utf-8")
    monkeypatch.setattr(briefings, "now", lambda: _t(2026, 12, 18, 7, 45))
    seen, sent = {}, []

    async def market(parts):
        return "KOSPI: closePrice=4,000"

    async def news(qs, per=4):
        return "[뉴스] 제목"

    async def write(prompt, system, search=True):
        seen["prompt"], seen["search"] = prompt, search
        return "☀️ 아침 브리핑 12/18\n📰 뉴스 B\n\n## 다음 번 개선점\n- 미세먼지 출처", "Gemini gemini-9-flash"

    async def deliver(title, body, url=""):
        sent.append((title, body))

    monkeypatch.setattr(briefings, "collect_market", market)
    monkeypatch.setattr(briefings, "collect_news", news)
    monkeypatch.setattr(briefings, "write", write)
    monkeypatch.setattr(briefings, "_deliver", deliver)
    res = asyncio.run(briefings.run("아침브리핑"))
    assert res.startswith("보냄 · Gemini")
    assert "어제 뉴스 A" in seen["prompt"] and "KOSPI: closePrice=4,000" in seen["prompt"] and seen["search"]
    assert sent[0][0] == "☀️ 아침 브리핑 12/18"
    assert "뉴스 B" in sent[0][1] and "개선점" not in sent[0][1]
    saved = (folder / "2026-12-18 아침브리핑.md").read_text(encoding="utf-8")
    assert "뉴스 B" in saved and "- 미세먼지 출처" in saved
    assert "보냄" in asyncio.run(server.briefing_status())


def test_write_falls_back_to_openrouter(monkeypatch, setting):
    setting(gemini_api_key="g", openrouter_api_key="o")

    async def g(*a, **kw):
        raise gemini.GeminiError("한도")

    async def o(prompt, system="", model="", max_tokens=4096):
        return {"model": "free/x", "text": "대신 씀"}

    monkeypatch.setattr(gemini, "ask", g)
    monkeypatch.setattr(openrouter, "ask", o)
    assert asyncio.run(briefings.write("p", "s")) == ("대신 씀", "OpenRouter free/x")


def test_flight_alert_only_under_limit(monkeypatch, data_dir):
    from app import extract

    sent = []

    async def read(url, use_browser=None, max_chars=8000):
        return {"text": "항공권 목록 " * 50}

    async def deliver(title, body, url=""):
        sent.append(body)

    monkeypatch.setattr(extract, "read", read)
    monkeypatch.setattr(briefings, "_deliver", deliver)
    for out, back, expect in ((47400, 33000, "기준 초과"), (21000, 25000, "알림 보냄")):
        async def write(prompt, system, search=True, out=out, back=back):
            return f'{{"out": {out}, "out_info": "진에어 07:00", "back": {back}, "back_info": "에어부산 18:00"}}', "Gemini x"

        monkeypatch.setattr(briefings, "write", write)
        assert asyncio.run(briefings.run("항공권")).startswith(expect)
    assert len(sent) == 1 and "46,000원" in sent[0]


def test_collect_news_uses_web_news_when_naver_off(setting, monkeypatch):
    import asyncio

    from app import briefings, websearch

    setting(naver_search_enabled=False)
    seen = []

    async def fake_news(q, n=7):
        seen.append(q)
        return [{"title": "한국 기사", "url": "https://k/1", "snippet": "요약", "date": None}]

    monkeypatch.setattr(websearch, "news", fake_news)
    out = asyncio.run(briefings.collect_news(["경제"], per=3))
    assert seen == ["경제"] and "한국 기사" in out and "https://k/1" in out
