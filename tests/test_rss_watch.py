"""RSS 다이제스트(rss.py)와 키워드 정기 리서치 워치(research_watch.py) 테스트. 네트워크 없음."""

import asyncio

import httpx
import pytest

from app import research_watch, rss, urlguard, users

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>예시 블로그</title><link>https://example.com/</link>
  <item>
    <title>첫 &amp; 글</title>
    <link>https://example.com/post/1</link>
    <pubDate>Fri, 19 Dec 2026 09:00:00 +0900</pubDate>
    <description><![CDATA[<p>요약 <b>본문</b>입니다 &amp; 더 있어요</p>]]></description>
  </item>
  <item>
    <title>둘째 글</title>
    <link>/post/2</link>
    <pubDate>Thu, 18 Dec 2026 12:30:00 +0900</pubDate>
    <description>&lt;p&gt;이중 인코딩된 요약&lt;/p&gt;</description>
  </item>
  <item><title>중복 링크</title><link>https://example.com/post/1</link></item>
</channel></rss>"""

ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom 피드</title>
  <entry>
    <title>Atom 글</title>
    <link rel="self" href="https://example.com/feed.atom"/>
    <link rel="alternate" href="https://example.com/entry/1"/>
    <published>2026-12-19T09:00:00+09:00</published>
    <summary type="html">&lt;p&gt;Atom &amp;amp; 요약&lt;/p&gt;</summary>
  </entry>
  <entry>
    <title>링크 없는 글</title>
    <id>urn:example:2</id>
    <updated>2026-12-18T00:00:00Z</updated>
  </entry>
</feed>"""


@pytest.fixture
def public_example(monkeypatch):
    """example.com 계열만 공인으로 치고 나머지는 실제 검사 (테스트에서 DNS를 안 타게)."""
    real = urlguard.host_blocked
    monkeypatch.setattr(
        urlguard, "host_blocked", lambda h: False if h.endswith("example.com") else real(h)
    )


# ---- 파싱 ---------------------------------------------------------------------


def test_parse_rss():
    parsed = rss.parse_feed(RSS_XML, base_url="https://example.com/feed.xml")
    assert parsed["title"] == "예시 블로그"
    items = parsed["items"]
    assert len(items) == 2  # 중복 링크 제거
    assert items[0] == {
        "title": "첫 & 글",
        "link": "https://example.com/post/1",
        "published": "2026-12-19 09:00",
        "summary": "요약 본문입니다 & 더 있어요",
    }
    assert items[1]["link"] == "https://example.com/post/2"  # 상대 주소 해결
    assert items[1]["summary"] == "이중 인코딩된 요약"


def test_parse_atom():
    parsed = rss.parse_feed(ATOM_XML)
    assert parsed["title"] == "Atom 피드"
    assert parsed["items"][0]["link"] == "https://example.com/entry/1"  # alternate 우선
    assert parsed["items"][0]["published"] == "2026-12-19 09:00"
    assert parsed["items"][0]["summary"] == "Atom & 요약"
    assert parsed["items"][1]["published"] == "2026-12-18 09:00"  # Z → KST


def test_parse_rejects_garbage_and_entities():
    with pytest.raises(rss.RssError):
        rss.parse_feed("<html><body>피드 아님</body></html>")
    with pytest.raises(rss.RssError):
        rss.parse_feed('<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]><rss/>')


# ---- 가져오기 (MockTransport) --------------------------------------------------


def test_fetch_feed_via_mock_transport(public_example):
    def handler(req):
        assert str(req.url) == "https://example.com/feed.xml"
        return httpx.Response(200, text=RSS_XML, headers={"content-type": "application/rss+xml"})

    items = asyncio.run(
        rss.fetch_feed("https://example.com/feed.xml", transport=httpx.MockTransport(handler))
    )
    assert [i["title"] for i in items] == ["첫 & 글", "둘째 글"]


def test_fetch_feed_private_blocked_without_request():
    called = []

    def handler(req):
        called.append(str(req.url))
        return httpx.Response(200, text=RSS_XML)

    with pytest.raises(rss.RssError):
        asyncio.run(rss.fetch_feed("http://127.0.0.1:5000/feed", transport=httpx.MockTransport(handler)))
    assert called == []


def test_fetch_feed_http_error_and_too_large(public_example, monkeypatch):
    def handler(req):
        if req.url.path == "/big":
            return httpx.Response(200, content=b"x" * 100)
        return httpx.Response(500, text="err")

    transport = httpx.MockTransport(handler)
    with pytest.raises(rss.RssError, match="HTTP 500"):
        asyncio.run(rss.fetch_feed("https://example.com/feed.xml", transport=transport))
    monkeypatch.setattr(rss, "MAX_FEED_BYTES", 10)
    with pytest.raises(rss.RssError):
        asyncio.run(rss.fetch_feed("https://example.com/big", transport=transport))


# ---- 구독 CRUD + 사용자 격리 ----------------------------------------------------


def test_feed_crud_and_isolation(data_dir, public_example):
    a = rss.add_feed("owner", "https://example.com/feed.xml")
    assert a["created"] and a["title"] == "example.com"
    again = rss.add_feed("owner", "https://example.com/feed.xml", title="내 피드")
    assert again["id"] == a["id"] and not again["created"] and again["title"] == "내 피드"
    assert rss.add_feed("owner", "https://example.com/feed.xml")["title"] == "내 피드"  # 제목 없이 재구독해도 유지
    other = rss.add_feed("mom", "https://example.com/feed.xml")  # 같은 주소, 다른 사용자
    assert other["id"] != a["id"]
    assert [f["id"] for f in rss.list_feeds("owner")] == [a["id"]]
    assert [f["id"] for f in rss.list_feeds("mom")] == [other["id"]]

    assert not rss.remove_feed("mom", a["id"])  # 남의 피드는 못 지움
    assert rss.remove_feed("owner", "https://example.com/feed.xml")  # 주소로 삭제
    assert rss.list_feeds("owner") == []
    assert rss.remove_feed("mom", other["id"])  # 번호로 삭제
    assert not rss.remove_feed("mom", other["id"])


def test_add_feed_rejects_private_url(data_dir):
    with pytest.raises(rss.RssError):
        rss.add_feed("owner", "http://192.168.0.20:5000/feed")
    with pytest.raises(rss.RssError):
        rss.add_feed("owner", "file:///etc/passwd")


# ---- 다이제스트 -----------------------------------------------------------------


def test_digest_partial_failure(data_dir, public_example):
    rss.add_feed("owner", "https://example.com/ok.xml", title="좋은 피드")
    rss.add_feed("owner", "https://example.com/bad.xml", title="깨진 피드")

    async def fake_fetch(url):
        if url.endswith("bad.xml"):
            raise rss.RssError("연결 실패")
        return [{"title": "새 글 [속보]", "link": "https://example.com/1",
                 "published": "2026-12-19 09:00", "summary": "요약 줄"}]

    out = asyncio.run(rss.digest("owner", per_feed=3, fetch_fn=fake_fetch))
    assert "# 📰 RSS 다이제스트" in out
    assert "## 좋은 피드" in out and "[새 글 \\[속보\\]](https://example.com/1)" in out
    assert "요약 줄" in out
    assert "## 깨진 피드" in out and "가져오기 실패" in out  # 실패해도 나머지는 표시


def test_digest_empty_and_via_transport(data_dir, public_example):
    assert "구독 중인 RSS 피드가 없어요" in asyncio.run(rss.digest("owner"))
    rss.add_feed("owner", "https://example.com/feed.xml")

    def handler(req):
        return httpx.Response(200, text=RSS_XML)

    out = asyncio.run(rss.digest("owner", per_feed=1, transport=httpx.MockTransport(handler)))
    assert "## 예시 블로그" in out  # 저장 제목이 호스트명뿐이면 피드 제목 사용
    assert "첫 & 글" in out and "둘째 글" not in out  # per_feed=1


# ---- 워치 CRUD ------------------------------------------------------------------


def test_watch_crud_isolation_and_cap(data_dir):
    w = research_watch.add_watch("owner", "무선 이어폰 후기")
    assert w["created"] and w["mode"] == "general" and w["seen_urls"] == []
    dup = research_watch.add_watch("owner", "무선 이어폰 후기")
    assert dup["id"] == w["id"] and not dup["created"]
    other_mode = research_watch.add_watch("owner", "무선 이어폰 후기", mode="product")
    assert other_mode["id"] != w["id"]
    research_watch.add_watch("mom", "무선 이어폰 후기")
    assert len(research_watch.list_watches("owner")) == 2
    assert len(research_watch.list_watches("mom")) == 1

    assert not research_watch.remove_watch("mom", w["id"])
    assert research_watch.remove_watch("owner", w["id"])
    with pytest.raises(research_watch.WatchError):
        research_watch.add_watch("owner", "  ")
    with pytest.raises(research_watch.WatchError):
        research_watch.add_watch("owner", "검색어", mode="엉뚱")

    for i in range(research_watch.MAX_WATCHES_PER_USER - 1):  # owner는 이미 1개
        research_watch.add_watch("owner", f"검색어{i}")
    with pytest.raises(research_watch.WatchError):
        research_watch.add_watch("owner", "상한 초과")


# ---- 워치 확인: 새 글/중복/협찬/알림 --------------------------------------------


def _doc(url, title="글", sponsored=False):
    return {"title": title, "url": url, "source": "blog", "date": "", "author": "",
            "sponsored": sponsored, "signals": [], "genuine_signals": [], "text": "본문"}


def test_check_watch_new_sponsored_and_notify(data_dir):
    w = research_watch.add_watch("mom", "제주 맛집")
    sent = []

    async def fake_notify(title, body, url="", user="owner"):
        sent.append((title, body, url, user))
        return True

    docs = [_doc("https://example.com/a", "새 글 A"),
            _doc("https://example.com/ad", "협찬 글", sponsored=True),
            _doc("https://example.com/b", "새 글 B")]

    async def fake_gather(query, mode):
        assert (query, mode) == ("제주 맛집", "general")
        return {"documents": docs, "sponsored_filtered": ["https://example.com/ad"]}

    new = asyncio.run(research_watch.check_watch(w, gather_fn=fake_gather, notify_fn=fake_notify))
    assert [d["url"] for d in new] == ["https://example.com/a", "https://example.com/b"]
    assert len(sent) == 1
    title, body, url, user = sent[0]
    assert "새 글 2건: 제주 맛집" in title and user == "mom" and url == "https://example.com/a"
    assert "협찬 글" not in body

    saved = research_watch.list_watches("mom")[0]
    assert saved["seen_urls"] == ["https://example.com/a", "https://example.com/b"]
    assert saved["last_checked"] is not None

    # 같은 결과 다시 확인: 새 글 없음, 알림 없음 (후행 슬래시/프래그먼트 차이도 같은 글로)
    docs2 = [_doc("https://example.com/a/#댓글"), _doc("https://example.com/b/")]

    async def fake_gather2(query, mode):
        return {"documents": docs2}

    assert asyncio.run(
        research_watch.check_watch(saved, gather_fn=fake_gather2, notify_fn=fake_notify)
    ) == []
    assert len(sent) == 1


def test_check_watch_notify_failure_still_returns(data_dir):
    w = research_watch.add_watch("owner", "검색어")

    async def bad_notify(*a, **k):
        raise RuntimeError("알림 채널 다운")

    async def fake_gather(query, mode):
        return {"documents": [_doc("https://example.com/x")]}

    new = asyncio.run(research_watch.check_watch(w, gather_fn=fake_gather, notify_fn=bad_notify))
    assert len(new) == 1


def test_check_watch_gather_failure_does_not_mark_checked(data_dir):
    w = research_watch.add_watch("owner", "검색어")

    async def bad_gather(query, mode):
        raise RuntimeError("쿼터 초과")

    with pytest.raises(RuntimeError):
        asyncio.run(research_watch.check_watch(w, gather_fn=bad_gather))
    assert research_watch.list_watches("owner")[0]["last_checked"] is None


def test_check_watch_default_gather_uses_watch_owner_context(data_dir, monkeypatch):
    """실제 gather 호출 시 research 쿼터가 워치 주인 기준으로 세어지도록 컨텍스트 세팅."""
    w = research_watch.add_watch("mom", "검색어")
    seen_user = []

    async def fake_research_gather(query, mode="general"):
        seen_user.append(users.current.get().name if users.current.get() else None)
        return {"documents": []}

    monkeypatch.setattr(research_watch.research, "gather", fake_research_gather)
    assert asyncio.run(research_watch.check_watch(w)) == []
    assert seen_user == ["mom"]
    assert users.current.get() is None  # 컨텍스트 복원


def test_check_all_counts_and_errors(data_dir):
    research_watch.add_watch("owner", "좋은 검색어")
    research_watch.add_watch("mom", "깨지는 검색어")
    sent = []

    async def fake_notify(title, body, url="", user="owner"):
        sent.append(user)

    async def fake_gather(query, mode):
        if query == "깨지는 검색어":
            raise RuntimeError("검색 실패")
        return {"documents": [_doc("https://example.com/1"), _doc("https://example.com/2")]}

    res = asyncio.run(
        research_watch.check_all(gather_fn=fake_gather, notify_fn=fake_notify, delay=0)
    )
    assert res["watches"] == 2 and res["new"] == 2
    assert len(res["errors"]) == 1 and "검색 실패" in res["errors"][0]["error"]
    assert sent == ["owner"]
