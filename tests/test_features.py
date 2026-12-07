import time

import pytest

from app import comments, db, dsm, memory, nasfiles, pricewatch, youtube


# ---- 메모리 ----
def test_memory_save_search(data_dir):
    memory.save("우리 집은 2인 가구이고 고양이를 키움", "preference")
    memory.save("로봇청소기는 로보락 S8 후기가 가장 좋았음", "finding", "가전,로봇청소기")
    memory.log_search("research", "로봇청소기 추천")
    memory.log_search("research", "로봇청소기 추천")  # 1시간 내 중복은 무시
    assert len(memory.recent(10, ("search",))) == 1
    hits = memory.search("로봇청소기")
    assert {h["kind"] for h in hits} == {"finding", "search"}
    assert memory.search("고양이")[0]["kind"] == "preference"  # 2글자도 LIKE로 찾음
    ctx = memory.context_for("로봇청소기 물걸레")
    assert "2인 가구" in ctx and "로보락" in ctx
    mid = hits[0]["id"]
    assert memory.delete(mid) and not memory.delete(mid)


def test_memory_trigram_available(data_dir):
    db.conn()
    assert db.HAS_TRIGRAM


# ---- 최저가 ----
def test_price_match_and_alert():
    items = [
        {"title": "로보락 S8 MaxV Ultra", "price": 1500000, "product_id": "1"},
        {"title": "로보락 S8 MaxV Ultra 정품", "price": 1400000, "product_id": "2"},
        {"title": "로보락 S8 소모품 필터", "price": 20000, "product_id": "3"},
    ]
    assert pricewatch._match(items, "", "로보락 MaxV")["product_id"] == "2"
    assert pricewatch._match(items, "1", "x")["product_id"] == "1"
    w = {"target_price": 1300000, "last_price": 1400000, "lowest_price": 1400000}
    assert pricewatch.should_alert(w, 1450000) is None
    assert "최저가" in pricewatch.should_alert(w, 1350000)
    assert "목표가" in pricewatch.should_alert(w, 1290000)


def test_price_watch_flow(data_dir, setting, monkeypatch):
    setting(naver_client_id="x", naver_client_secret="y")
    prices = iter([1000, 900])

    async def fake_api(kind, q, n, sort):
        return [{"title": "테스트 상품", "price": next(prices), "product_id": "p1", "url": "https://s/1", "mall": "몰"}]

    sent = []

    async def fake_send(title, body, url="", **kw):
        sent.append(body)
        return True

    from app import naver, notify

    monkeypatch.setattr(naver, "search_api", fake_api)
    monkeypatch.setattr(notify, "send", fake_send)
    import asyncio

    r = asyncio.run(pricewatch.add("테스트 상품"))
    res = asyncio.run(pricewatch.check_all())
    assert res[0]["price"] == 900 and sent
    w = pricewatch.list_watches()[0]
    assert w["lowest_price"] == 900 and len(pricewatch.history(r["id"])) == 2
    assert pricewatch.remove(r["id"]) and pricewatch.list_watches() == []


# ---- NAS 파일 ----
def test_nasfiles(tmp_path, setting):
    root = tmp_path / "nas"
    (root / "photo" / "@eaDir").mkdir(parents=True)
    (root / "photo" / "제주 여행.jpg").write_bytes(b"x")
    (root / "photo" / "@eaDir" / "제주 여행.jpg").write_bytes(b"x")
    (root / "docs").mkdir()
    (root / "docs" / "가계부.csv").write_text("a,b", encoding="cp949")
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    r = nasfiles.search("제주")
    assert [x["path"] for x in r["results"]] == ["/photo/제주 여행.jpg"]
    assert nasfiles.search("", ext="csv")["results"][0]["path"] == "/docs/가계부.csv"
    assert nasfiles.read_text("/docs/가계부.csv") == "a,b"
    with pytest.raises(nasfiles.NasError):
        nasfiles.read_text("../../etc/passwd")
    p1 = nasfiles.save("비교", "# 내용")
    p2 = nasfiles.save("비교", "# 내용2")
    assert p1 == "/MCP/비교.md" and p2 == "/MCP/비교 (2).md"
    with pytest.raises(nasfiles.NasError):
        nasfiles.save("x", "y", subfolder="../../escape")


# ---- 유튜브 ----
def test_youtube_ids():
    assert youtube.video_id("https://youtu.be/dQw4w9WgXcQ?t=3") == "dQw4w9WgXcQ"
    assert youtube.video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=x") == "dQw4w9WgXcQ"
    assert youtube.video_id("https://m.youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    with pytest.raises(youtube.YoutubeError):
        youtube.video_id("https://example.com")


def test_youtube_parse_search():
    data = {
        "contents": [
            {"videoRenderer": {"videoId": "abcdefghijk", "title": {"runs": [{"text": "리뷰"}]},
                               "ownerText": {"runs": [{"text": "채널"}]}, "lengthText": {"simpleText": "10:00"}}}
        ]
    }
    import json

    html = f"<script>var ytInitialData = {json.dumps(data)};</script>"
    r = youtube.parse_search(html, 5)
    assert r[0]["title"] == "리뷰" and r[0]["channel"] == "채널" and r[0]["length"] == "10:00"


# ---- DSM ----
def test_dsm_fmt():
    out = dsm.fmt({
        "system": {"model": "DS918+", "firmware_ver": "DSM 7.2", "sys_temp": 45, "up_time": "10:00:00"},
        "util": {"cpu": {"user_load": 5, "system_load": 3}, "memory": {"real_usage": 40}},
        "storage": {
            "volumes": [{"display_name": "볼륨 1", "size": {"total": str(4 * 1024**4), "used": str(1024**4)}, "status": "normal"}],
            "disks": [{"longName": "드라이브 1", "model": "WD40EFRX ", "temp": 38, "status": "normal", "smart_status": "normal"}],
        },
        "errors": [],
    })
    assert "DS918+" in out and "CPU 8%" in out and "(25%)" in out and "38°C" in out


# ---- 댓글 ----
def test_comment_rules(data_dir, setting):
    setting(enable_comments=True, naver_cookies="NID_AUT=a; NID_SES=b", comment_daily_limit=2, comment_min_interval_sec=60)
    with pytest.raises(comments.CommentError):
        comments.check_text("좋은 글 https://spam.com")
    with pytest.raises(comments.CommentError):
        comments.check_text("가" * 301)
    pv = comments.preview("https://blog.naver.com/abc/223456789012", "  사진 속 카페 분위기가 좋네요  ")
    assert pv["text"] == "사진 속 카페 분위기가 좋네요" and pv["code"]
    with pytest.raises(comments.CommentError):
        comments.preview("https://example.com/1", "안녕하세요")
    now = time.time()
    comments._save([{"ts": now - 30, "blog_id": "abc", "log_no": "1", "text": "x"}])
    with pytest.raises(comments.CommentError, match="너무 빨라요"):
        comments.check_limits("zzz", "2", now)
    with pytest.raises(comments.CommentError, match="이미"):
        comments.check_limits("abc", "1", now + 120)
    comments._save([{"ts": now - 300, "blog_id": "a", "log_no": "1", "text": "x"},
                    {"ts": now - 200, "blog_id": "b", "log_no": "2", "text": "y"}])
    with pytest.raises(comments.CommentError, match="한도"):
        comments.check_limits("c", "3", now)


def test_comment_post_requires_preview(data_dir, setting):
    import asyncio

    setting(enable_comments=True, naver_cookies="NID_AUT=a")
    with pytest.raises(comments.CommentError, match="확인 코드"):
        asyncio.run(comments.post("nope", "https://blog.naver.com/abc/223456789012", "hi"))
    pv = comments.preview("https://blog.naver.com/abc/223456789012", "원래 내용")
    with pytest.raises(comments.CommentError, match="달라요"):
        asyncio.run(comments.post(pv["code"], "https://blog.naver.com/abc/223456789012", "바뀐 내용"))


def test_price_watch_per_user(data_dir, setting, monkeypatch):
    import asyncio

    from app import naver

    setting(naver_client_id="x", naver_client_secret="y")

    async def fake_api(kind, q, n, sort):
        return [{"title": q, "price": 1000, "product_id": q, "url": "https://s/1", "mall": "몰"}]

    monkeypatch.setattr(naver, "search_api", fake_api)
    a = asyncio.run(pricewatch.add("상품A", user="owner"))
    asyncio.run(pricewatch.add("상품B", user="엄마"))
    assert [w["title"] for w in pricewatch.list_watches("owner")] == ["상품A"]
    assert [w["title"] for w in pricewatch.list_watches("엄마")] == ["상품B"]
    assert len(pricewatch.list_watches(pricewatch.ALL)) == 2
    assert not pricewatch.remove(a["id"], user="엄마")  # 남의 것은 못 지움
    assert pricewatch.history(a["id"], user="엄마") == []
