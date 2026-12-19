"""NAS 문서 검색(docsearch)과 CalDAV 캘린더(calendar_sync) 테스트. 네트워크 없음."""

import asyncio
import datetime as dt
import os

import pytest

from app import calendar_sync, docsearch, nasfiles
from app.config import settings


@pytest.fixture
def nas(tmp_path, setting, data_dir):
    root = tmp_path / "nas"
    (root / "docs").mkdir(parents=True)
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    return root


# ---- 문서 색인/검색 ----

def test_index_and_search_with_source(nas):
    (nas / "docs" / "여행계획.md").write_text("# 제주여행계획\n한라산 등반과 쿠션 쇼핑", encoding="utf-8")
    (nas / "docs" / "가계부.csv").write_text("항목,금액\n제주여행 항공권,120000", encoding="cp949")
    (nas / "메모.txt").write_text("아무 관련 없는 메모", encoding="utf-8")
    (nas / "사진.jpg").write_bytes(b"\xff\xd8")  # OCR 대상이지만 깨진 이미지라 건너뜀

    r = docsearch.index_documents()
    assert r["indexed"] == 3 and r["deleted"] == 0 and r["skipped"] == 1 and not r["truncated"]

    hits = docsearch.search("제주여행")  # trigram 부분일치
    paths = {h["path"] for h in hits}
    assert paths == {"/docs/여행계획.md", "/docs/가계부.csv"}
    assert all("제주여행" in h["snippet"] for h in hits)
    assert all(isinstance(h["chunk"], int) and h["text"] for h in hits)

    out = docsearch.fmt(hits)
    assert "/docs/여행계획.md" in out and "제주여행" in out  # 출처 경로 인용

    # 두 글자 단어는 LIKE 보충으로 찾는다
    hits2 = docsearch.search("쿠션")
    assert [h["path"] for h in hits2] == ["/docs/여행계획.md"]

    # 그대로면 재색인하지 않는다
    r2 = docsearch.index_documents()
    assert r2["indexed"] == 0 and r2["updated"] == 0 and r2["unchanged"] == 3


def test_index_update_and_delete(nas):
    f = nas / "docs" / "노트.md"
    f.write_text("사과 바나나", encoding="utf-8")
    docsearch.index_documents()
    assert docsearch.search("바나나")

    f.write_text("포도 수박으로 교체", encoding="utf-8")
    os.utime(f, (f.stat().st_atime, f.stat().st_mtime + 10))
    r = docsearch.index_documents()
    assert r["updated"] == 1
    assert docsearch.search("수박")
    assert not docsearch.search("바나나")  # 옛 내용은 사라짐

    f.unlink()
    r = docsearch.index_documents()
    assert r["deleted"] == 1
    assert not docsearch.search("수박")
    assert docsearch.stats() == {"files": 0, "chunks": 0}


def test_index_folder_scope_and_escape(nas, tmp_path):
    (nas / "docs" / "a.md").write_text("범위안 문서", encoding="utf-8")
    (nas / "b.md").write_text("범위밖 문서", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("비밀문서", encoding="utf-8")

    r = docsearch.index_documents("docs")
    assert r["indexed"] == 1
    assert [h["path"] for h in docsearch.search("문서")] == ["/docs/a.md"]

    with pytest.raises(nasfiles.NasError):
        docsearch.index_documents("../")
    with pytest.raises(nasfiles.NasError):
        docsearch.index_documents("../../etc")

    # NAS 안의 링크가 밖을 가리키면 색인하지 않는다
    try:
        (nas / "docs" / "링크.md").symlink_to(outside)
    except OSError:
        pytest.skip("심볼릭 링크를 만들 수 없는 환경")
    r = docsearch.index_documents("docs")
    assert r["skipped"] == 1
    assert not docsearch.search("비밀문서")


def test_index_skips_oversize_and_bad_pdf(nas, monkeypatch):
    (nas / "docs" / "큰파일.log").write_text("x" * 5000, encoding="utf-8")
    (nas / "docs" / "깨진.pdf").write_bytes(b"not a pdf at all")
    monkeypatch.setattr(docsearch, "MAX_FILE_BYTES", 1000)
    r = docsearch.index_documents()
    # 큰 파일은 크기 초과, PDF는 pypdf 없음/읽기 실패 어느 쪽이든 건너뛴다
    assert r["skipped"] == 2 and r["indexed"] == 0
    assert {s["path"] for s in r["skipped_files"]} == {"/docs/큰파일.log", "/docs/깨진.pdf"}
    assert "건너뜀 2개" in docsearch.fmt_index(r)


def test_long_document_chunks(nas):
    body = ("앞부분 내용입니다. " * 200) + "\n핵심단어등장\n" + ("뒷부분 내용입니다. " * 200)
    (nas / "docs" / "긴문서.txt").write_text(body, encoding="utf-8")
    docsearch.index_documents()
    hits = docsearch.search("핵심단어")
    assert hits and hits[0]["path"] == "/docs/긴문서.txt"
    assert docsearch.stats()["chunks"] >= 3  # 1500자 청크로 나뉨


def test_search_query_escape(nas):
    (nas / "docs" / "a.md").write_text("일반 문서 내용", encoding="utf-8")
    docsearch.index_documents()
    for q in ['" OR *', '문서" OR "x', "NEAR(", "%_"]:
        assert isinstance(docsearch.search(q), list)  # 예외 없이 결과만
    assert docsearch.search("") == []
    assert docsearch.search("없는단어xyz") == []


# ---- iCalendar 파싱 ----

ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:1
DTSTART;TZID=Asia/Seoul:20261220T100000
DTEND;TZID=Asia/Seoul:20261220T110000
SUMMARY:팀 회의\\, 주간
LOCATION:회의실 A
END:VEVENT
BEGIN:VEVENT
UID:2
DTSTART:20261220T020000Z
DTEND:20261220T030000Z
SUMMARY:UTC 일정
END:VEVENT
BEGIN:VEVENT
UID:3
DTSTART;VALUE=DATE:20261225
DTEND;VALUE=DATE:20261226
SUMMARY:크리스마스
END:VEVENT
BEGIN:VEVENT
UID:4
DTSTART:20261221T090000
SUMMARY:떠다니는 시간 일정
END:VEVENT
END:VCALENDAR
"""


def test_parse_ical_timezones_and_all_day():
    events = calendar_sync.parse_ical(ICS)
    by_title = {e["title"]: e for e in events}
    assert set(by_title) == {"팀 회의, 주간", "UTC 일정", "크리스마스", "떠다니는 시간 일정"}

    meeting = by_title["팀 회의, 주간"]
    assert meeting["start"].hour == 10 and meeting["end"].hour == 11
    assert meeting["location"] == "회의실 A" and not meeting["all_day"]

    utc_event = by_title["UTC 일정"]  # 02:00Z = 11:00 KST
    assert utc_event["start"].hour == 11

    xmas = by_title["크리스마스"]
    assert xmas["all_day"] and xmas["start"].date() == dt.date(2026, 12, 25)
    assert xmas["end"].date() == dt.date(2026, 12, 26)  # 종일 종료는 배타적

    floating = by_title["떠다니는 시간 일정"]  # 시간대 없으면 현지 시간
    assert floating["start"].hour == 9 and floating["end"] == floating["start"]


def test_parse_ical_rrule_and_exdate():
    ics = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART;TZID=Asia/Seoul:20261221T090000
DTEND;TZID=Asia/Seoul:20261221T100000
RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4
EXDATE;TZID=Asia/Seoul:20261223T090000
SUMMARY:운동
END:VEVENT
END:VCALENDAR
"""
    events = calendar_sync.parse_ical(ics)
    # 12/21(월), 12/23(수, 제외), 12/28(월), 12/30(수) — COUNT=4 중 하나 제외
    assert [e["start"].day for e in events] == [21, 28, 30]
    assert all(e["end"].hour == 10 for e in events)


def test_parse_ical_folded_lines():
    ics = "BEGIN:VEVENT\nDTSTART:20261220T100000Z\nSUMMARY:아주 긴 제목이 접혀서\n 이어지는 일정\nEND:VEVENT\n"
    events = calendar_sync.parse_ical(ics)
    assert events[0]["title"] == "아주 긴 제목이 접혀서이어지는 일정"


# ---- CalDAV 설정/조회 (fetch 주입) ----

@pytest.fixture
def no_caldav(monkeypatch, setting):
    for name in ("CALDAV_URL", "CALDAV_USER", "CALDAV_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    if hasattr(settings, "caldav_url"):  # config에 필드가 생긴 뒤에도 env만으로 판단하게
        setting(caldav_url="", caldav_user="", caldav_password="")


def test_configured_false(no_caldav):
    assert calendar_sync.configured() is False
    with pytest.raises(calendar_sync.CalendarError):
        asyncio.run(calendar_sync.upcoming())


def test_configured_true_and_bad_scheme(no_caldav, monkeypatch):
    monkeypatch.setenv("CALDAV_URL", "ftp://example.com/cal")
    monkeypatch.setenv("CALDAV_USER", "user")
    monkeypatch.setenv("CALDAV_PASSWORD", "secret")
    assert calendar_sync.configured() is True
    with pytest.raises(calendar_sync.CalendarError, match="http"):
        asyncio.run(calendar_sync.upcoming())


CALDAV_XML = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<D:response><D:href>/cal/1.ics</D:href><D:propstat><D:prop>
<C:calendar-data>BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART;TZID=Asia/Seoul:20261220T140000
DTEND;TZID=Asia/Seoul:20261220T150000
SUMMARY:치과 예약
LOCATION:행복치과
END:VEVENT
BEGIN:VEVENT
DTSTART;VALUE=DATE:20261220
SUMMARY:종일 행사
END:VEVENT
BEGIN:VEVENT
DTSTART;TZID=Asia/Seoul:20261227T100000
SUMMARY:다음 주 일정
END:VEVENT
END:VCALENDAR</C:calendar-data>
</D:prop></D:propstat></D:response>
</D:multistatus>
"""


def test_upcoming_and_today_with_injected_fetch():
    now = dt.datetime(2026, 12, 20, 8, 0, tzinfo=calendar_sync.tz())

    async def fake_fetch(start, end):
        assert start.date() == dt.date(2026, 12, 20)
        return CALDAV_XML

    week = asyncio.run(calendar_sync.upcoming(7, fetch=fake_fetch, now=now))
    assert [e["title"] for e in week] == ["종일 행사", "치과 예약"]  # 12/27은 7일 범위 밖

    today = asyncio.run(calendar_sync.today(fetch=lambda s, e: CALDAV_XML, now=now))
    assert [e["title"] for e in today] == ["종일 행사", "치과 예약"]

    out = calendar_sync.fmt(today, "오늘 일정")
    assert "## 오늘 일정" in out
    assert "종일 종일 행사" in out
    assert "14:00–15:00 치과 예약 @ 행복치과" in out
    assert "일정이 없어요" in calendar_sync.fmt([], "오늘 일정")
