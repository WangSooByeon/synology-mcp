"""캘린더 연동 (CalDAV): 시놀로지 Calendar, iCloud, Radicale 등에서 일정을 읽어 온다.

설정 (환경변수):
- CALDAV_URL: 캘린더 컬렉션 주소 (예: https://nas.example.com:5001/caldav/사용자/캘린더이름/)
- CALDAV_USER / CALDAV_PASSWORD: Basic 인증 계정

config.py에 caldav_url/caldav_user/caldav_password가 생기면 그 값(런타임 설정 포함)을
먼저 읽고, 없으면 환경변수를 직접 읽는다. 설정이 없으면 configured()가 False라
도구를 숨길 수 있다.

조회는 CalDAV REPORT calendar-query(time-range)로 하고, iCalendar 파싱은
표준 라이브러리만으로 한다. RRULE은 기본 반복(FREQ=DAILY/WEEKLY/MONTHLY/YEARLY,
INTERVAL, COUNT, UNTIL, BYDAY, BYMONTHDAY, BYMONTH, EXDATE)만 펼친다.
BYSETPOS·RDATE·RECURRENCE-ID 수정본 같은 고급 규칙은 지원하지 않는다.

CALDAV_URL은 사용자가 직접 설정한 주소라 사설망(NAS 내부 주소)일 수 있어
urlguard의 SSRF 검사를 강제하지 않는다. 대신 http/https scheme만 허용하고,
주소 안에 아이디·비밀번호를 넣는 것은 막는다. 리다이렉트는 같은 호스트로만 따라간다.
"""

from __future__ import annotations

import calendar as _calendar
import datetime as dt
import inspect
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

from .config import settings
from .urlguard import ResponseTooLargeError, read_capped

MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_OCCURRENCES = 366  # RRULE 펼침 상한 (끝없는 반복 방지)
_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_WEEKDAY_KO = "월화수목금토일"
# 윈도우 시간대 이름 등 ZoneInfo가 모르는 TZID 보정
_TZ_ALIASES = {
    "Korea Standard Time": "Asia/Seoul",
    "KST": "Asia/Seoul",
    "UTC": "UTC",
    "GMT": "UTC",
    "Customized Time Zone": "Asia/Seoul",
}


class CalendarError(RuntimeError):
    pass


def tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001
        return ZoneInfo("Asia/Seoul")


def _setting(attr: str, env: str) -> str:
    """settings 속성(런타임 설정 반영됨)이 있으면 그 값, 없으면 환경변수."""
    val = getattr(settings, attr, "") or ""
    if val:
        return val if attr == "caldav_password" else str(val).strip()
    raw = os.environ.get(env, "")
    return raw if attr == "caldav_password" else raw.strip()


def _config() -> tuple[str, str, str]:
    return (
        _setting("caldav_url", "CALDAV_URL").rstrip("/"),
        _setting("caldav_user", "CALDAV_USER"),
        _setting("caldav_password", "CALDAV_PASSWORD"),
    )


def configured() -> bool:
    """CalDAV 설정(URL·계정·비밀번호)이 다 있는지. 없으면 도구 숨김용."""
    url, user, password = _config()
    return bool(url and user and password)


def _validate_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise CalendarError("CALDAV_URL은 http:// 또는 https:// 주소여야 해요.")
    if parts.username or parts.password:
        raise CalendarError("CALDAV_URL에 아이디·비밀번호를 넣지 마세요. CALDAV_USER/CALDAV_PASSWORD로 따로 설정하세요.")
    if not parts.hostname:
        raise CalendarError("CALDAV_URL에 호스트가 없어요.")
    return url


# ---------- iCalendar 파싱 ----------

def _unescape(text: str) -> str:
    return re.sub(
        r"\\(.)",
        lambda m: {"n": "\n", "N": "\n"}.get(m.group(1), m.group(1)),
        text,
    )


def _split_prop(line: str) -> tuple[str, dict[str, str], str] | None:
    """'DTSTART;TZID=Asia/Seoul:20261220T100000' → (이름, 파라미터, 값)."""
    in_quotes = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            head, value = line[:i], line[i + 1:]
            break
    else:
        return None
    parts = head.split(";")
    params: dict[str, str] = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return parts[0].strip().upper(), params, value.strip()


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(_TZ_ALIASES.get(name, name))
    except Exception:  # noqa: BLE001 - 모르는 시간대는 현지 시간으로 본다
        return tz()


_DT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?)?(Z)?$")


def _parse_dt(value: str, params: dict[str, str]) -> tuple[dt.datetime, bool] | None:
    """iCal 날짜/시각 → (현지 시간대 aware datetime, 종일 여부)."""
    m = _DT_RE.match((value or "").strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, z = m.groups()
    try:
        if hh is None or params.get("VALUE", "").upper() == "DATE":
            return dt.datetime(int(y), int(mo), int(d), tzinfo=tz()), True
        naive = dt.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
    except ValueError:
        return None
    if z:
        return naive.replace(tzinfo=dt.timezone.utc).astimezone(tz()), False
    zone = _zone(params["TZID"]) if params.get("TZID") else tz()
    return naive.replace(tzinfo=zone).astimezone(tz()), False


_DURATION_RE = re.compile(
    r"^([+-])?P(?:(\d+)W|(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?)$"
)


def _parse_duration(value: str) -> dt.timedelta | None:
    m = _DURATION_RE.match((value or "").strip())
    if not m:
        return None
    sign, weeks, days, hours, minutes, seconds = m.groups()
    delta = dt.timedelta(
        weeks=int(weeks or 0), days=int(days or 0), hours=int(hours or 0),
        minutes=int(minutes or 0), seconds=int(seconds or 0),
    )
    return -delta if sign == "-" else delta


def _month_days(year: int, month: int, bymonthday: list[int], byday: list[str], default_day: int) -> list[int]:
    """한 달 안에서 반복이 걸리는 날짜들."""
    last = _calendar.monthrange(year, month)[1]
    days: set[int] = set()
    for d in bymonthday:
        day = d if d > 0 else last + d + 1
        if 1 <= day <= last:
            days.add(day)
    for token in byday:
        m = re.match(r"^([+-]?\d+)?([A-Z]{2})$", token)
        if not m or m.group(2) not in _WEEKDAYS:
            continue
        ordinal, weekday = m.group(1), _WEEKDAYS[m.group(2)]
        hits = [d for d in range(1, last + 1) if dt.date(year, month, d).weekday() == weekday]
        if ordinal is None:
            days.update(hits)
        else:
            n = int(ordinal)
            idx = n - 1 if n > 0 else len(hits) + n
            if 0 <= idx < len(hits):
                days.add(hits[idx])
    if not bymonthday and not byday and default_day <= last:
        days.add(default_day)
    return sorted(days)


def _expand_rrule(
    start: dt.datetime,
    rrule: str,
    exdates: set[dt.datetime],
    window_start: dt.datetime | None,
    window_end: dt.datetime | None,
) -> list[dt.datetime]:
    """RRULE 반복 시작 시각들을 펼친다 (기본 규칙만, 상한 있음)."""
    rule: dict[str, str] = {}
    for part in rrule.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            rule[k.strip().upper()] = v.strip()
    freq = rule.get("FREQ", "").upper()
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return [start]
    try:
        interval = max(1, int(rule.get("INTERVAL", "1")))
        count = int(rule["COUNT"]) if "COUNT" in rule else None
    except ValueError:
        return [start]
    until: dt.datetime | None = None
    until_date: dt.date | None = None
    if "UNTIL" in rule:
        parsed = _parse_dt(rule["UNTIL"], {})
        if parsed:
            until, is_date = parsed
            until_date = until.date() if is_date else None
    byday = [t.strip().upper() for t in rule.get("BYDAY", "").split(",") if t.strip()]
    bymonthday = [int(t) for t in rule.get("BYMONTHDAY", "").split(",") if t.strip().lstrip("+-").isdigit()]
    bymonth = [int(t) for t in rule.get("BYMONTH", "").split(",") if t.strip().isdigit() and 1 <= int(t) <= 12]
    plain_weekdays = {_WEEKDAYS[t] for t in byday if t in _WEEKDAYS}

    horizon = window_end or (start + dt.timedelta(days=366 * 10))
    out: list[dt.datetime] = []
    seen_count = 0

    def consider(cand: dt.datetime) -> bool:
        """후보 하나 반영. False면 더 볼 필요 없음(종료)."""
        nonlocal seen_count
        if cand < start:
            return True
        if until is not None and (cand.date() > until_date if until_date else cand > until):
            return False
        seen_count += 1
        if count is not None and seen_count > count:
            return False
        if cand not in exdates and (window_start is None or cand >= window_start - dt.timedelta(days=366)):
            # 창 시작보다 한참 앞의 반복은 버리되 COUNT 계산은 위에서 이미 했다.
            # (긴 일정이 창에 걸칠 수 있어 1년 여유를 둔다. 최종 겹침 검사는 호출 쪽에서.)
            if window_end is None or cand < window_end:
                out.append(cand)
        return len(out) < MAX_OCCURRENCES and cand < horizon

    def at(day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, start.timetz())

    done = False
    periods = 0
    if freq == "DAILY":
        day = start.date()
        while not done and periods < 20000:
            periods += 1
            if not plain_weekdays or day.weekday() in plain_weekdays:
                done = not consider(at(day))
            day += dt.timedelta(days=interval)
            if at(day) > horizon and (count is None or seen_count >= count):
                break
    elif freq == "WEEKLY":
        weekdays = sorted(plain_weekdays) if plain_weekdays else [start.weekday()]
        monday = start.date() - dt.timedelta(days=start.weekday())
        while not done and periods < 5000:
            periods += 1
            for wd in weekdays:
                if not consider(at(monday + dt.timedelta(days=wd))):
                    done = True
                    break
            monday += dt.timedelta(weeks=interval)
            if at(monday) > horizon and (count is None or seen_count >= count):
                break
    else:  # MONTHLY / YEARLY
        year, month = start.year, start.month
        months = bymonth if (freq == "YEARLY" and bymonth) else None
        while not done and periods < 5000:
            periods += 1
            for mo in (months or [month]):
                for d in _month_days(year, mo, bymonthday, byday, start.day):
                    if not consider(at(dt.date(year, mo, d))):
                        done = True
                        break
                if done:
                    break
            if freq == "YEARLY":
                year += interval
            else:
                month += interval
                year += (month - 1) // 12
                month = (month - 1) % 12 + 1
            if dt.datetime(year, 1 if months else month, 1, tzinfo=start.tzinfo) > horizon and (
                count is None or seen_count >= count
            ):
                break
    return out


def parse_ical(
    text: str,
    window_start: dt.datetime | None = None,
    window_end: dt.datetime | None = None,
) -> list[dict]:
    """iCalendar 텍스트의 VEVENT들을 [{title, start, end, location, all_day}]로.

    start/end는 현지 시간대 aware datetime. 종일 일정의 end는 iCal 규약대로
    종료일 다음 날 00:00(배타적)이다. window를 주면 그 구간과 겹치는 일정만,
    RRULE 반복은 구간 안의 회차로 펼쳐서 준다.
    """
    lines: list[str] = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:  # 접힌 줄(folding) 펼치기
            lines[-1] += raw[1:]
        elif raw.strip():
            lines.append(raw)

    events: list[dict] = []
    props: list[tuple[str, dict[str, str], str]] | None = None
    for line in lines:
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT":
            props = []
            continue
        if upper == "END:VEVENT":
            if props is not None:
                events.extend(_event_from_props(props, window_start, window_end))
            props = None
            continue
        if props is not None:
            parsed = _split_prop(line)
            if parsed:
                props.append(parsed)
    events.sort(key=lambda e: (e["start"], e["title"]))
    return events


def _event_from_props(
    props: list[tuple[str, dict[str, str], str]],
    window_start: dt.datetime | None,
    window_end: dt.datetime | None,
) -> list[dict]:
    first: dict[str, tuple[dict[str, str], str]] = {}
    exdates: set[dt.datetime] = set()
    for name, params, value in props:
        if name == "EXDATE":
            for v in value.split(","):
                parsed = _parse_dt(v, params)
                if parsed:
                    exdates.add(parsed[0])
        elif name not in first:
            first[name] = (params, value)
    if "DTSTART" not in first:
        return []
    parsed_start = _parse_dt(first["DTSTART"][1], first["DTSTART"][0])
    if not parsed_start:
        return []
    start, all_day = parsed_start
    if "DTEND" in first:
        parsed_end = _parse_dt(first["DTEND"][1], first["DTEND"][0])
        end = parsed_end[0] if parsed_end else start
    elif "DURATION" in first and (dur := _parse_duration(first["DURATION"][1])) is not None:
        end = start + dur
    elif all_day:
        end = start + dt.timedelta(days=1)
    else:
        end = start
    if end < start:
        end = start
    title = _unescape(first.get("SUMMARY", ({}, ""))[1]).strip() or "(제목 없음)"
    location = _unescape(first.get("LOCATION", ({}, ""))[1]).strip()
    duration = end - start

    if "RRULE" in first:
        starts = _expand_rrule(start, first["RRULE"][1], exdates, window_start, window_end)
    else:
        starts = [] if start in exdates else [start]

    out = []
    for s in starts:
        e = s + duration
        if window_start is not None and e <= window_start:
            continue
        if window_end is not None and s >= window_end:
            continue
        out.append({"title": title, "start": s, "end": e, "location": location, "all_day": all_day})
    return out


def extract_calendar_data(text: str) -> list[str]:
    """CalDAV REPORT 응답(XML)에서 calendar-data(iCal)들을 꺼낸다.

    서버가 iCal 텍스트를 그대로 돌려주면 그것도 받아 준다.
    """
    body = (text or "").strip()
    if not body:
        return []
    if not body.startswith("<"):
        return [body] if "BEGIN:VEVENT" in body else []
    try:
        root_el = ET.fromstring(body.encode("utf-8"))
    except ET.ParseError as e:
        raise CalendarError("CalDAV 응답을 해석하지 못했어요. CALDAV_URL이 캘린더 주소인지 확인하세요.") from e
    out = []
    for el in root_el.iter():
        if el.tag.rsplit("}", 1)[-1] == "calendar-data" and el.text and "BEGIN:VEVENT" in el.text:
            out.append(el.text)
    return out


# ---------- CalDAV 조회 ----------

def _utc_stamp(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


async def _fetch_report(start: dt.datetime, end: dt.datetime) -> str:
    url, user, password = _config()
    if not (url and user and password):
        raise CalendarError(
            "캘린더가 설정되지 않았어요. CALDAV_URL, CALDAV_USER, CALDAV_PASSWORD를 설정하세요."
        )
    _validate_url(url)
    s, e = _utc_stamp(start), _utc_stamp(end)
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
        f'<D:prop><D:getetag/><C:calendar-data><C:expand start="{s}" end="{e}"/></C:calendar-data></D:prop>'
        '<C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">'
        f'<C:time-range start="{s}" end="{e}"/>'
        "</C:comp-filter></C:comp-filter></C:filter></C:calendar-query>"
    )
    headers = {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"}
    current = url
    try:
        async with httpx.AsyncClient(timeout=30, auth=(user, password)) as client:
            for _hop in range(4):
                async with client.stream("REPORT", current, content=body, headers=headers) as r:
                    location = r.headers.get("location")
                    if r.status_code in (301, 302, 303, 307, 308) and location:
                        nxt = urljoin(current, location)
                        _validate_url(nxt)
                        if urlsplit(nxt).hostname != urlsplit(current).hostname:
                            raise CalendarError(
                                "CalDAV 서버가 다른 주소로 넘겨요. 최종 주소를 CALDAV_URL에 직접 넣으세요."
                            )
                        current = nxt
                        continue
                    if r.status_code in (401, 403):
                        raise CalendarError("CalDAV 로그인 실패 (CALDAV_USER/CALDAV_PASSWORD 확인).")
                    if r.status_code >= 400:
                        raise CalendarError(f"CalDAV 서버 오류 (HTTP {r.status_code}). CALDAV_URL을 확인하세요.")
                    try:
                        data = await read_capped(r, MAX_RESPONSE_BYTES)
                    except ResponseTooLargeError as exc:
                        raise CalendarError("CalDAV 응답이 너무 커요.") from exc
                    return data.decode("utf-8", "replace")
            raise CalendarError("CalDAV 리다이렉트가 너무 많아요.")
    except httpx.HTTPError as exc:
        raise CalendarError(f"CalDAV 서버에 연결하지 못했어요: {exc}") from exc


Fetch = Callable[[dt.datetime, dt.datetime], "str | Awaitable[str]"]


async def _events_between(start: dt.datetime, end: dt.datetime, fetch: Fetch | None) -> list[dict]:
    if fetch is not None:
        text = fetch(start, end)
        if inspect.isawaitable(text):
            text = await text
    else:
        text = await _fetch_report(start, end)
    events: list[dict] = []
    seen: set[tuple] = set()
    for payload in extract_calendar_data(text):
        for ev in parse_ical(payload, start, end):
            key = (ev["title"], ev["start"], ev["end"], ev["location"], ev["all_day"])
            if key not in seen:
                seen.add(key)
                events.append(ev)
    events.sort(key=lambda e: (e["start"], e["title"]))
    return events


def _day_start(now: dt.datetime | None) -> dt.datetime:
    base = now or dt.datetime.now(tz())
    if base.tzinfo is None:
        base = base.replace(tzinfo=tz())
    return base.astimezone(tz()).replace(hour=0, minute=0, second=0, microsecond=0)


async def upcoming(days: int = 7, *, fetch: Fetch | None = None, now: dt.datetime | None = None) -> list[dict]:
    """오늘 00:00부터 days일 동안의 일정 [{title, start, end, location, all_day}].

    fetch를 주면 네트워크 대신 그 함수(시작, 끝) -> CalDAV 응답 텍스트를 쓴다 (테스트용).
    """
    start = _day_start(now)
    return await _events_between(start, start + dt.timedelta(days=max(1, min(int(days), 366))), fetch)


async def today(*, fetch: Fetch | None = None, now: dt.datetime | None = None) -> list[dict]:
    """오늘 일정."""
    start = _day_start(now)
    return await _events_between(start, start + dt.timedelta(days=1), fetch)


def fmt(events: list[dict], title: str = "다가오는 일정") -> str:
    """일정 목록을 날짜별로 묶은 한국어 마크다운으로."""
    lines = [f"## {title}"]
    if not events:
        lines.append("일정이 없어요.")
        return "\n".join(lines)
    current_day: dt.date | None = None
    for ev in sorted(events, key=lambda e: (e["start"], e["title"])):
        start, end = ev["start"], ev["end"]
        if start.date() != current_day:
            current_day = start.date()
            lines.append(f"### {start.month}월 {start.day}일 ({_WEEKDAY_KO[start.weekday()]})")
        name = " ".join(str(ev["title"]).split())
        place = f" @ {ev['location']}" if ev.get("location") else ""
        if ev.get("all_day"):
            span = ""
            if end - start > dt.timedelta(days=1):
                last = end - dt.timedelta(days=1)
                span = f" (~{last.month}월 {last.day}일까지)"
            lines.append(f"- 종일 {name}{span}{place}")
        elif end <= start:
            lines.append(f"- {start:%H:%M} {name}{place}")
        elif end.date() == start.date():
            lines.append(f"- {start:%H:%M}–{end:%H:%M} {name}{place}")
        else:
            lines.append(f"- {start:%H:%M}–{end.month}/{end.day} {end:%H:%M} {name}{place}")
    return "\n".join(lines)
