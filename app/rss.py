"""RSS/Atom 구독과 다이제스트: 사용자별 피드 목록을 저장하고 최신 항목을 모아 보여 준다.

피드 주소는 사용자가 넣는 임의 URL이라 urlguard.guarded_stream 으로만 가져온다
(사설망 차단, 리다이렉트 단계마다 재검사, 본문 크기 상한).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import inspect
import logging
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx

from . import db, urlguard
from .config import settings
from .text import strip_tags, truncate
from .users import me

log = logging.getLogger(__name__)

MAX_FEED_BYTES = 2 * 1024 * 1024  # 피드 XML 상한
MAX_FEEDS_PER_USER = 30
MAX_ITEMS = 100  # 한 피드에서 파싱해 돌려줄 항목 상한


class RssError(RuntimeError):
    pass


# ---- 저장소 -------------------------------------------------------------------


def _table() -> None:
    db.conn().execute(
        "CREATE TABLE IF NOT EXISTS rss_feeds ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " user TEXT NOT NULL,"
        " url TEXT NOT NULL,"
        " title TEXT NOT NULL DEFAULT '',"
        " created_at REAL NOT NULL,"
        " UNIQUE(user, url))"
    )
    db.conn().execute("CREATE INDEX IF NOT EXISTS rss_feeds_user ON rss_feeds(user)")


def _user(user: str | None) -> str:
    return user or me().name


def add_feed(user: str | None, url: str, title: str = "") -> dict:
    """피드 구독 추가. 같은 사용자+URL이면 기존 구독을 그대로 돌려준다(created=False)."""
    user = _user(user)
    url = (url or "").strip()
    try:
        urlguard.check_url(url)
    except urlguard.BlockedUrlError as e:
        raise RssError(str(e)) from e
    explicit_title = title.strip()
    title = explicit_title or (urlsplit(url).hostname or url)
    _table()
    with db.write_tx() as c:
        row = c.execute("SELECT * FROM rss_feeds WHERE user=? AND url=?", (user, url)).fetchone()
        if row:
            if explicit_title and row["title"] != explicit_title:
                c.execute("UPDATE rss_feeds SET title=? WHERE id=?", (title, row["id"]))
                row = c.execute("SELECT * FROM rss_feeds WHERE id=?", (row["id"],)).fetchone()
            return {**dict(row), "created": False}
        count = c.execute("SELECT COUNT(*) FROM rss_feeds WHERE user=?", (user,)).fetchone()[0]
        if count >= MAX_FEEDS_PER_USER:
            raise RssError(f"피드는 사용자당 {MAX_FEEDS_PER_USER}개까지 구독할 수 있어요. 안 보는 피드를 먼저 지워 주세요.")
        cur = c.execute(
            "INSERT INTO rss_feeds(user, url, title, created_at) VALUES (?,?,?,?)",
            (user, url, title, time.time()),
        )
        row = c.execute("SELECT * FROM rss_feeds WHERE id=?", (cur.lastrowid,)).fetchone()
        return {**dict(row), "created": True}


def list_feeds(user: str | None) -> list[dict]:
    """user='*' 이면 모든 사람 것."""
    _table()
    if user == "*":
        rows = db.conn().execute("SELECT * FROM rss_feeds ORDER BY user, id").fetchall()
    else:
        rows = db.conn().execute(
            "SELECT * FROM rss_feeds WHERE user=? ORDER BY id", (_user(user),)
        ).fetchall()
    return [dict(r) for r in rows]


def remove_feed(user: str | None, feed_id_or_url: int | str) -> bool:
    """번호(id)나 주소로 구독 해제. 다른 사람 피드는 지울 수 없다."""
    _table()
    user = _user(user)
    if isinstance(feed_id_or_url, int) or str(feed_id_or_url).strip().isdigit():
        cur = db.conn().execute(
            "DELETE FROM rss_feeds WHERE user=? AND id=?", (user, int(feed_id_or_url))
        )
    else:
        cur = db.conn().execute(
            "DELETE FROM rss_feeds WHERE user=? AND url=?", (user, str(feed_id_or_url).strip())
        )
    return cur.rowcount > 0


def fmt_feed(f: dict) -> str:
    return f"#{f['id']} {f['title'] or f['url']}\n   {f['url']}"


# ---- 파싱 ---------------------------------------------------------------------

_WS = re.compile(r"\s+")


def _clean(s: str | None, limit: int = 0) -> str:
    """HTML 태그·엔티티를 정리해 한 줄 텍스트로. 이중 인코딩된 태그도 걷어낸다."""
    text = html.unescape(s or "")
    text = strip_tags(text)
    text = _WS.sub(" ", html.unescape(text)).strip()
    return truncate(text, limit) if limit else text


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    for name in names:
        found = _children(el, name)
        if found:
            return found[0]
    return None


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def _fmt_date(raw: str) -> str:
    """RFC 822(RSS)·ISO 8601(Atom) 날짜를 'YYYY-MM-DD HH:MM'으로. 못 읽으면 원문 그대로."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    parsed = None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None:
        return raw[:40]
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.timezone(dt.timedelta(hours=9)))  # KST로 통일
    return parsed.strftime("%Y-%m-%d %H:%M")


def _item_link(el: ET.Element, base_url: str) -> str:
    # Atom: <link rel="alternate" href="..."> 우선, rel 없는 link 다음
    links = _children(el, "link")
    for want_rel in ("alternate", "", None):
        for link in links:
            href = (link.get("href") or "").strip()
            if href and (link.get("rel") or "") == (want_rel or ""):
                return urljoin(base_url, href)
    for link in links:  # RSS: <link>주소</link>
        if _text(link):
            return urljoin(base_url, _text(link))
    guid = _child(el, "guid", "id")
    if guid is not None and _text(guid).startswith(("http://", "https://")):
        if (guid.get("isPermaLink") or "true").lower() != "false":
            return _text(guid)
    return ""


def parse_feed(data: bytes | str, base_url: str = "") -> dict:
    """RSS 2.0 / RSS 1.0(RDF) / Atom XML → {"title": 피드 제목, "items": [항목...]}.

    항목: {"title", "link", "published", "summary"} (전부 문자열, 태그·엔티티 정리됨).
    """
    raw = data.encode("utf-8") if isinstance(data, str) else data
    if b"<!ENTITY" in raw.upper():
        # 내부 엔티티 확장(billion laughs) 차단. 일반 피드는 ENTITY 선언이 필요 없다.
        raise RssError("엔티티 선언이 있는 XML은 읽지 않아요.")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise RssError(f"피드 XML을 읽지 못했어요: {e}") from e

    if _local(root.tag) not in ("rss", "feed", "rdf"):
        raise RssError("RSS/Atom 피드 형식이 아니에요.")
    channel = _child(root, "channel")
    if channel is None:
        channel = root  # Atom/RDF는 루트 자체
    feed_title = _clean(_text(_child(channel, "title")))
    entries = _children(channel, "item") or _children(channel, "entry")
    if not entries and channel is not root:
        entries = _children(root, "item") or _children(root, "entry")

    items: list[dict] = []
    seen_links: set[str] = set()
    for el in entries:
        title = _clean(_text(_child(el, "title")), 200)
        link = _item_link(el, base_url)
        if not title and not link:
            continue
        if link and link in seen_links:
            continue
        seen_links.add(link)
        summary_el = _child(el, "description", "summary", "encoded", "content")
        items.append(
            {
                "title": title or "(제목 없음)",
                "link": link,
                "published": _fmt_date(
                    _text(_child(el, "pubdate", "published", "date", "updated"))
                ),
                "summary": _clean(_text(summary_el), 300),
            }
        )
        if len(items) >= MAX_ITEMS:
            break
    if not feed_title and not items:
        raise RssError("RSS/Atom 피드 형식이 아니에요.")
    return {"title": feed_title, "items": items}


# ---- 가져오기 -----------------------------------------------------------------


async def _fetch(url: str, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """{"title", "items"} 반환. 실패하면 RssError."""
    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        "Accept-Language": "ko-KR,ko;q=0.9",
    }
    try:
        async with httpx.AsyncClient(
            timeout=15, follow_redirects=False, transport=transport, headers=headers
        ) as c, urlguard.guarded_stream(c, url) as r:
            if r.status_code >= 400:
                raise RssError(f"피드를 못 가져왔어요 (HTTP {r.status_code}): {url}")
            data = await urlguard.read_capped(r, MAX_FEED_BYTES)
            final_url = str(r.url)
    except RssError:
        raise
    except (urlguard.BlockedUrlError, urlguard.ResponseTooLargeError) as e:
        raise RssError(str(e)) from e
    except httpx.HTTPError as e:
        raise RssError(f"피드에 연결하지 못했어요 ({type(e).__name__}): {url}") from e
    return parse_feed(data, base_url=final_url)


async def fetch_feed(url: str, transport: httpx.AsyncBaseTransport | None = None) -> list[dict]:
    """피드 주소 → 항목 목록 [{title, link, published, summary}]. 실패하면 RssError."""
    return (await _fetch(url, transport=transport))["items"]


# ---- 다이제스트 ---------------------------------------------------------------


def _md_link(title: str, link: str) -> str:
    title = title.replace("[", "\\[").replace("]", "\\]")
    if not link:
        return title
    target = f"<{link}>" if any(ch in link for ch in " ()") else link
    return f"[{title}]({target})"


async def digest(
    user: str | None,
    per_feed: int = 3,
    fetch_fn=None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """구독 피드별 최신 항목을 한국어 마크다운으로. 피드 하나가 실패해도 나머지는 보여 준다.

    fetch_fn: 테스트/주입용 async callable(url) → 항목 목록, 또는 {"title","items"}.
    """
    feeds = list_feeds(user)
    if not feeds:
        return "구독 중인 RSS 피드가 없어요. 피드 주소를 주면 구독해 드릴게요."
    per_feed = max(1, min(int(per_feed or 3), 20))
    sem = asyncio.Semaphore(5)

    async def one(feed: dict) -> tuple[dict, dict | None, Exception | None]:
        async with sem:
            try:
                if fetch_fn is not None:
                    got = fetch_fn(feed["url"])
                    if inspect.isawaitable(got):
                        got = await got
                    parsed = got if isinstance(got, dict) else {"title": "", "items": list(got)}
                else:
                    parsed = await _fetch(feed["url"], transport=transport)
                return feed, parsed, None
            except Exception as e:  # noqa: BLE001 - 피드 하나 실패가 전체를 막으면 안 됨
                log.warning("RSS 가져오기 실패 %s: %s", feed["url"], e)
                return feed, None, e

    results = await asyncio.gather(*(one(f) for f in feeds))
    out = ["# 📰 RSS 다이제스트", ""]
    for feed, parsed, err in results:
        # 사용자가 지은 제목이 있으면 그걸, 기본값(호스트명)뿐이면 피드 자체 제목을 쓴다
        custom = feed["title"] if feed["title"] != (urlsplit(feed["url"]).hostname or "") else ""
        heading = custom or (parsed or {}).get("title") or feed["title"] or feed["url"]
        out.append(f"## {heading}")
        if err is not None:
            out.append(f"- ⚠️ 가져오기 실패: {err}")
        elif not parsed["items"]:
            out.append("- 항목이 없어요.")
        else:
            for item in parsed["items"][:per_feed]:
                when = f" · {item['published']}" if item.get("published") else ""
                out.append(f"- {_md_link(item['title'], item.get('link', ''))}{when}")
                if item.get("summary"):
                    out.append(f"  {truncate(item['summary'], 160)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"
