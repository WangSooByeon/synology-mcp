"""정기 브리핑을 NAS가 직접 만들어 보내기 (Claude 사용량 0).

정해진 시각에 네이버 증시 API·뉴스 검색으로 자료를 모으고, Gemini(구글 검색 포함)가 글을 쓰고,
Gemini가 안 되면 OpenRouter 무료 모델이 대신 쓴다. 결과는 카톡·Claude 알림함으로 보내고
NAS `/MCP/Claude/브리핑/YYYY-MM-DD 종류.md` 에 저장한다. 쓰기 전에 지난 같은 종류 2개를 읽어
반복을 피하고 '다음 번 개선점'을 반영한다 (기존 Claude 예약 작업과 같은 규칙).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from . import db
from .config import settings

log = logging.getLogger(__name__)

FOLDER = "Claude/브리핑"  # settings.nas_save_dir 기준
IMPROVE = "## 다음 번 개선점"
KAKAO_LIMIT = 1300  # 카톡은 200자 x 8개까지라 본문을 이 정도로

HOLDINGS = {  # 보유 종목 (수량·계좌는 절대 넣지 않음)
    "360750": "TIGER 미국S&P500",
    "498400": "KODEX 200타겟위클리커버드콜",
    "498410": "KODEX 금융고배당TOP10타겟위클리커버드콜",
    "378340": "필에너지",
    "396470": "워트",
    "058470": "리노공업",
}

STOCK = "https://m.stock.naver.com"
METALS = STOCK + "/front-api/marketIndex/productDetail?category=metals&reutersCode="


def tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone or "Asia/Seoul")
    except Exception:  # noqa: BLE001
        return ZoneInfo("Asia/Seoul")


def now() -> dt.datetime:
    return dt.datetime.now(tz())


# ---- 작업 목록 -------------------------------------------------------------------


@dataclass
class Job:
    kind: str            # 파일 이름에도 쓰는 종류 (아침브리핑 / 증시브리핑 / 장마감 / 항공권)
    title: str
    times: list[str]     # "HH:MM" (KST)
    weekdays: bool       # True = 월~금만
    news: list[str] = field(default_factory=list)   # 네이버 뉴스 검색어
    data: list[str] = field(default_factory=list)   # 모을 자료: indices, flows, holdings, gold, fx
    guide: str = ""
    until: str = ""      # 이 날짜(YYYY-MM-DD)가 지나면 자동으로 안 함


JOBS: dict[str, Job] = {j.kind: j for j in [
    Job("아침브리핑", "☀️ 아침 브리핑", ["07:45"], False,
        news=["[오늘아침]", "뉴욕증시 마감", "원·달러 환율", "[날씨] 창원", "미세먼지 경남"],
        data=["indices", "gold"],
        guide=("주요 뉴스 5~6개(정치적으로 중립, 한 줄씩), 코스피·코스닥 전일 종가, 미국 다우·S&P500·나스닥 마감, "
               "원·달러 환율, 금값(KRX 1g 원화 + 국제 금 달러), 경남 창원 오늘 날씨(최저·최고, 강수확률)와 미세먼지.")),
    Job("증시브리핑", "📈 평일 아침 증시 브리핑", ["08:20"], True,
        news=["뉴욕증시 필라델피아 반도체지수", "국채 10년물 금리 달러인덱스", "원·달러 NDF", "국제 금값"]
        + [n for n in HOLDINGS.values()],
        data=["indices", "holdings", "gold"],
        guide=("미국 3대 지수와 필라델피아 반도체(SOX), 미 국채 10년물·달러인덱스·WTI·원달러(NDF), 오늘 코스피·코스닥에 "
               "영향을 줄 요인, 보유 종목별 뉴스·공시(없으면 '특이 없음'), 금값. 지난 장마감 내용과 이어서 쓰세요.")),
    Job("장마감", "🔔 평일 장 마감", ["15:40"], True,
        news=["코스피 마감", "코스닥 마감", "원·달러 환율 마감"] + [n for n in HOLDINGS.values()],
        data=["indices", "flows", "holdings", "gold"],
        guide=("코스피·코스닥 종가와 등락률, 개인·외국인·기관 수급(억원), 강했던/약했던 업종, 원·달러 마감, "
               "보유 종목 종가·등락률(±5% 이상이면 이유 한 줄), 금값. 오늘 아침 증시 브리핑과 비교해 한 줄 평."),
    ),
    Job("항공권", "✈️ 김해↔제주 항공권", ["08:47", "19:47"], False, until="2027-03-10"),
]}

FLIGHT = {
    "url": "https://flight.naver.com/flights/domestic/PUS-CJU-20270310/CJU-PUS-20270311?adult=1&fareType=YC",
    "label": "김해→제주 3/10 · 제주→김해 3/11 (성인 1)",
    "limit": 50000,
}

RULES = (
    "당신은 한국어 금융·생활 브리핑 작성자입니다. 규칙:\n"
    "- 숫자는 [자료]나 검색으로 확인한 것만 쓰고, 못 찾은 값은 지어내지 말고 '확인 불가'라고 쓰세요.\n"
    "- 투자 권유·매수/매도 의견 금지. 계좌번호·수량·손익은 절대 쓰지 마세요.\n"
    "- 날짜는 한국 시간(KST) 기준입니다. 어제 기사를 오늘 것처럼 쓰지 마세요.\n"
    "- 카카오톡으로 보낼 글입니다: 마크다운 표·굵게(**) 쓰지 말고, 이모지 머리표와 짧은 줄로 쓰세요.\n"
    f"- 본문은 {KAKAO_LIMIT}자 이내.\n"
    "- 지난 브리핑과 같은 뉴스를 되풀이하지 말고, 이어지는 소식이면 '(후속)'이라고 표시하세요.\n"
    f"- 본문 끝에 빈 줄 하나 두고 '{IMPROVE}' 제목 아래에 다음 번에 더 잘 찾을 점을 1~3줄 적으세요 "
    "(이 부분은 카톡엔 안 가고 NAS 기록에만 남습니다)."
)


# ---- 저장소 (실행 기록) ------------------------------------------------------------


def _table() -> None:
    db.conn().execute(
        "CREATE TABLE IF NOT EXISTS briefing_jobs (kind TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1,"
        " last_slot TEXT NOT NULL DEFAULT '', last_result TEXT NOT NULL DEFAULT '', last_ts REAL)"
    )


def _row(kind: str) -> dict:
    _table()
    r = db.conn().execute("SELECT * FROM briefing_jobs WHERE kind=?", (kind,)).fetchone()
    return dict(r) if r else {"kind": kind, "enabled": 1, "last_slot": "", "last_result": "", "last_ts": None}


def _upsert(kind: str, **kw) -> None:
    row = {**_row(kind), **kw}
    db.conn().execute(
        "INSERT OR REPLACE INTO briefing_jobs(kind, enabled, last_slot, last_result, last_ts) VALUES (?,?,?,?,?)",
        (kind, int(row["enabled"]), row["last_slot"], row["last_result"][:500], row["last_ts"]),
    )


def enabled(kind: str) -> bool:
    return bool(_row(kind)["enabled"])


def set_enabled(kind: str, on: bool) -> None:
    _upsert(kind, enabled=on)


def status() -> list[dict]:
    out = []
    for j in JOBS.values():
        r = _row(j.kind)
        out.append({"kind": j.kind, "title": j.title, "times": j.times, "weekdays": j.weekdays, "until": j.until,
                    "enabled": bool(r["enabled"]), "last_result": r["last_result"],
                    "last_run": dt.datetime.fromtimestamp(r["last_ts"], tz()).strftime("%m-%d %H:%M") if r["last_ts"] else ""})
    return out


def due(t: dt.datetime) -> list[tuple[Job, str]]:
    """지금 돌릴 작업들 (작업, 슬롯 id). 시각이 지났고 90분 안이며 그 슬롯을 아직 안 돌렸으면."""
    out = []
    for j in JOBS.values():
        if j.weekdays and t.weekday() >= 5:
            continue
        if j.until and t.date().isoformat() > j.until:
            continue
        if not enabled(j.kind):
            continue
        for hm in j.times:
            h, m = map(int, hm.split(":"))
            start = t.replace(hour=h, minute=m, second=0, microsecond=0)
            slot = f"{t.date().isoformat()} {hm}"
            if start <= t < start + dt.timedelta(minutes=90) and _row(j.kind)["last_slot"] < slot:
                out.append((j, slot))
    return out


# ---- 자료 모으기 -------------------------------------------------------------------


async def _get_json(c: httpx.AsyncClient, url: str):
    try:
        r = await c.get(url)
        if r.status_code == 200:
            return r.json()
    except Exception as e:  # noqa: BLE001
        log.info("자료 실패 %s: %s", url, e)
    return None


def _pick(d, *keys) -> str:
    if not isinstance(d, dict):
        return "확인 불가"
    return " · ".join(f"{k}={d[k]}" for k in keys if d.get(k) not in (None, ""))


def _short(d, n: int = 1500) -> str:
    return json.dumps(d, ensure_ascii=False)[:n] if d is not None else "확인 불가"


async def collect_market(parts: list[str]) -> str:
    """네이버 증시 API에서 숫자를 모아 글로 (AI가 읽을 [자료])."""
    lines: list[str] = []
    headers = {"User-Agent": settings.user_agent, "Referer": STOCK + "/"}
    async with httpx.AsyncClient(timeout=15, headers=headers, follow_redirects=True) as c:
        if "indices" in parts or "flows" in parts:
            for idx in ("KOSPI", "KOSDAQ"):
                d = await _get_json(c, f"{STOCK}/api/index/{idx}/basic")
                lines.append(f"{idx}: " + _pick(d, "closePrice", "compareToPreviousClosePrice", "fluctuationsRatio",
                                               "marketStatus", "localTradedAt"))
                if "flows" in parts:
                    d = await _get_json(c, f"{STOCK}/api/index/{idx}/integration")
                    deal = d.get("dealTrendInfo") if isinstance(d, dict) else None
                    lines.append(f"{idx} 수급(억원, 잠정): " + _short(deal, 600))
        if "holdings" in parts:
            for code, name in HOLDINGS.items():
                d = await _get_json(c, f"{STOCK}/api/stock/{code}/basic")
                lines.append(f"{name}({code}): " + _pick(d, "closePrice", "compareToPreviousClosePrice",
                                                         "fluctuationsRatio", "marketStatus", "localTradedAt"))
                dis = await _get_json(c, f"{STOCK}/api/stock/{code}/disclosure?pageSize=3&page=1")
                if isinstance(dis, list) and dis:
                    lines.append("  공시: " + " / ".join(
                        f"{x.get('title', '')} ({x.get('datetime', '')[:10]})" for x in dis[:3] if isinstance(x, dict)))
        if "gold" in parts:
            for code, label in (("M04020000", "KRX 금 1g(원)"), ("GCcv1", "COMEX 금(달러/온스)")):
                d = await _get_json(c, METALS + code)
                lines.append(f"{label}: " + _short(d, 700))
    return "\n".join(lines)


async def collect_news(queries: list[str], per: int = 4) -> str:
    """브리핑용 뉴스. 네이버 검색이 켜져 있고 키가 있으면 네이버 뉴스, 아니면 웹 뉴스 검색(Tavily 뉴스 → 웹)."""
    from . import naver, websearch

    use_naver = settings.has_naver_api

    async def one(q: str) -> str:
        try:
            if use_naver:
                items = await naver.search_api("news", q, display=per, sort="date")
            else:
                items = await asyncio.wait_for(websearch.news(q, per), timeout=25)
        except Exception as e:  # noqa: BLE001
            return f"[{q}] 검색 실패: {e}"
        return f"[{q}]\n" + "\n".join(
            f"- {str(i.get('date') or '')[:16]} {i.get('title', '')}: {str(i.get('snippet') or '')[:160]} ({i.get('url', '')})"
            for i in items)

    res = await asyncio.gather(*(one(q) for q in queries))
    return "\n".join(res)


def previous(kind: str, today: dt.date, n: int = 2, chars: int = 2500) -> str:
    """NAS에 저장된 지난 같은 종류 브리핑 n개 (오늘 것 제외)."""
    folder = Path(settings.nas_save_dir) / FOLDER
    if not folder.is_dir():
        return ""
    files = sorted((p for p in folder.glob(f"* {kind}*.md") if not p.name.startswith(today.isoformat())),
                   key=lambda p: p.name, reverse=True)[:n]
    out = []
    for p in files:
        try:
            out.append(f"### {p.stem}\n{p.read_text(encoding='utf-8')[:chars]}")
        except OSError:
            continue
    return "\n\n".join(out)


def today_file(kind: str, today: dt.date, chars: int = 2500) -> str:
    folder = Path(settings.nas_save_dir) / FOLDER
    for p in sorted(folder.glob(f"{today.isoformat()} {kind}*.md")) if folder.is_dir() else []:
        try:
            return p.read_text(encoding="utf-8")[:chars]
        except OSError:
            pass
    return ""



async def collect_personal() -> str:
    """아침 브리핑용 개인 자료: 오늘 캘린더 일정 + RSS 구독 최신 글 (설정 없으면 빈 문자열)."""
    parts: list[str] = []
    try:
        from . import calendar_sync

        if calendar_sync.configured():
            events = await calendar_sync.today()
            parts.append("[오늘 일정]\n" + calendar_sync.fmt(events, "오늘 일정"))
    except Exception as e:  # noqa: BLE001
        log.info("캘린더 자료 실패: %s", e)
    try:
        from . import rss

        feeds = rss.list_feeds("owner")
        if feeds:
            parts.append("[RSS 구독 최신 글]\n" + await rss.digest("owner", per_feed=2))
    except Exception as e:  # noqa: BLE001
        log.info("RSS 자료 실패: %s", e)
    return "\n\n".join(parts)

# ---- 글쓰기 (Gemini → OpenRouter) --------------------------------------------------


async def write(prompt: str, system: str, search: bool = True) -> tuple[str, str]:
    """(글, 모델). Gemini 우선, 실패하면 OpenRouter 무료 모델."""
    from . import gemini, openrouter

    errors = []
    if gemini.configured():
        try:
            r = await gemini.ask(prompt, system=system, google_search=search, max_tokens=8192)
            if r["text"].strip():
                return r["text"].strip(), f"Gemini {r['model']}"
        except Exception as e:  # noqa: BLE001
            errors.append(f"Gemini: {e}")
    if openrouter.configured():
        try:
            r = await openrouter.ask(prompt, system=system, max_tokens=6000)
            if r["text"].strip():
                return r["text"].strip(), f"OpenRouter {r['model']}"
        except Exception as e:  # noqa: BLE001
            errors.append(f"OpenRouter: {e}")
    raise RuntimeError(" / ".join(errors) or "GEMINI_API_KEY 나 OPENROUTER_API_KEY 가 없어요.")


def split_improve(text: str) -> tuple[str, str]:
    """(카톡 본문, 개선점). 개선점 제목이 없으면 개선점은 빈 문자열."""
    i = text.find(IMPROVE)
    if i < 0:
        m = re.search(r"\n#+\s*다음 ?번 ?개선점", text)
        i = m.start() if m else -1
    if i < 0:
        return text.strip(), ""
    return text[:i].strip(), text[i:].split("\n", 1)[-1].strip()


def kakao_clean(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    return text.strip()


# ---- 실행 ------------------------------------------------------------------------


async def _deliver(title: str, body: str, url: str = "") -> None:
    from . import notify

    await notify.send(title, body, url, user="owner")


def _save(kind: str, day: dt.date, title: str, body: str, improve: str, model: str, sources: str) -> str:
    from . import nasfiles

    md = (f"# {title} ({day.isoformat()})\n\n{body}\n\n"
          f"---\n작성: NAS 자동 브리핑 · {model} · {now().strftime('%H:%M')} KST\n")
    if sources:
        md += f"\n<details><summary>모은 자료</summary>\n\n{sources[:6000]}\n\n</details>\n"
    md += f"\n{IMPROVE}\n{improve or '- (없음)'}\n"
    return nasfiles.save(f"{day.isoformat()} {kind}.md", md, FOLDER)


async def run_briefing(job: Job, send: bool = True) -> str:
    t = now()
    day = t.date()
    if job.kind == "장마감" and "indices" in job.data:
        # 휴장일이면 건너뛰기: 코스피 마지막 거래일이 오늘이 아니면
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": settings.user_agent}) as c:
            d = await _get_json(c, f"{STOCK}/api/index/KOSPI/basic")
        traded = str((d or {}).get("localTradedAt", ""))[:10]
        if traded and traded != day.isoformat():
            return f"휴장일이라 건너뜀 (마지막 거래 {traded})"

    market, news = await asyncio.gather(collect_market(job.data), collect_news(job.news))
    personal = await collect_personal() if job.kind == "아침브리핑" else ""
    prev = previous(job.kind, day)
    extra = ""
    if job.kind == "증시브리핑":
        extra = previous("장마감", day, n=1)
    elif job.kind == "장마감":
        extra = today_file("증시브리핑", day)
    prompt = (
        f"오늘은 {day.isoformat()} ({'월화수목금토일'[day.weekday()]}) {t.strftime('%H:%M')} KST 입니다.\n"
        f"'{job.title}'을 쓰세요. 첫 줄은 '{job.title} {day.month}/{day.day}'.\n\n"
        f"[담을 내용]\n{job.guide}\n\n"
        f"[자료: 네이버 증시 API]\n{market or '(없음)'}\n\n"
        f"[자료: 최신 뉴스 검색]\n{news or '(없음: 구글 검색으로 찾으세요)'}\n\n"
        + (f"[개인 자료: 일정·RSS]\n{personal}\n\n" if personal else "")
        + (f"[참고: 관련 브리핑]\n{extra}\n\n" if extra else "")
        + (f"[지난 브리핑 — 반복 금지, 개선점 반영, '확인 불가'였던 항목은 다시 찾기]\n{prev}\n" if prev else "")
    )
    text, model = await write(prompt, RULES, search=True)
    body, improve = split_improve(text)
    body = kakao_clean(body)
    first, _, rest = body.partition("\n")
    title = first.strip() if job.title.split()[-1] in first else f"{job.title} {day.month}/{day.day}"
    rest = rest.strip() if title == first.strip() else body
    path = ""
    try:
        path = _save(job.kind, day, title, rest, improve, model, f"{market}\n\n{news}\n\n{personal}")
    except Exception as e:  # noqa: BLE001
        log.warning("브리핑 NAS 저장 실패: %s", e)
    if send:
        await _deliver(title, rest + f"\n\n({model.split()[0]} 작성)")
    return f"보냄 · {model}" + (f" · 저장 {path}" if path else "")


async def run_flight(job: Job, send: bool = True) -> str:
    from . import extract

    page = await extract.read(FLIGHT["url"], use_browser=True, max_chars=15000)
    text = page.get("text", "")
    if len(text) < 200:
        return "항공권 페이지를 못 읽음"
    prompt = (
        "아래는 네이버 항공권 왕복 검색 결과 페이지 글입니다. 가는 편(김해→제주)과 오는 편(제주→김해) 각각의 "
        "가장 싼 표시 가격(원, 카드 할인 제외)과 항공사·출발시각을 찾아 JSON 한 줄로만 답하세요. "
        '형식: {"out": 숫자, "out_info": "항공사 시각", "back": 숫자, "back_info": "항공사 시각"} '
        "못 찾으면 숫자 대신 null.\n\n" + text
    )
    raw, model = await write(prompt, "JSON만 출력하세요.", search=False)
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except ValueError:
        d = {}
    out, back = d.get("out"), d.get("back")
    if not isinstance(out, int) or not isinstance(back, int):
        return f"가격을 못 찾음 ({model})"
    total = out + back
    msg = f"{total:,}원 (가는 편 {out:,} {d.get('out_info', '')} + 오는 편 {back:,} {d.get('back_info', '')})"
    if total <= FLIGHT["limit"] and send:
        await _deliver(f"✈️ 항공권 {FLIGHT['limit']:,}원 이하!", f"{FLIGHT['label']}\n왕복 최저 {msg}", FLIGHT["url"])
        return f"알림 보냄: {msg}"
    return f"기준 초과, 안 보냄: {msg}"


async def run(kind: str, send: bool = True, slot: str = "") -> str:
    job = JOBS[kind]
    try:
        res = await (run_flight(job, send) if kind == "항공권" else run_briefing(job, send))
    except Exception as e:  # noqa: BLE001
        res = f"실패: {type(e).__name__}: {e}"
        log.warning("브리핑 %s 실패: %s", kind, e)
        if send and kind != "항공권":
            try:
                from . import notify

                await notify.send(f"⚠️ {JOBS[kind].title} 실패", res[:300], user="owner", kakao=False)
            except Exception:  # noqa: BLE001
                pass
    import time as _t

    _upsert(kind, last_result=res, last_ts=_t.time(), **({"last_slot": slot} if slot else {}))
    return res


async def loop() -> None:
    """백그라운드: 30초마다 시각을 보고 돌릴 작업을 실행."""
    await asyncio.sleep(20)
    while True:
        try:
            for job, slot in due(now()):
                _upsert(job.kind, last_slot=slot)  # 먼저 표시해서 두 번 돌지 않게
                log.info("정기 브리핑 시작: %s (%s)", job.kind, slot)
                res = await run(job.kind, slot=slot)
                log.info("정기 브리핑 %s: %s", job.kind, res)
        except Exception as e:  # noqa: BLE001
            log.warning("브리핑 루프 오류: %s", e)
        await asyncio.sleep(30)
