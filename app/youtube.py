"""유튜브: 영상 검색, 자막(스크립트) 가져오기."""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import parse_qs, urlparse

import httpx

from .config import settings

_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


class YoutubeError(RuntimeError):
    pass


def video_id(url_or_id: str) -> str:
    s = url_or_id.strip()
    if _ID.match(s):
        return s
    u = urlparse(s)
    host = u.netloc.lower().removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        vid = u.path.strip("/").split("/")[0]
    elif host.endswith("youtube.com"):
        if u.path == "/watch":
            vid = (parse_qs(u.query).get("v") or [""])[0]
        else:
            parts = u.path.strip("/").split("/")
            vid = parts[1] if len(parts) > 1 and parts[0] in ("shorts", "embed", "live", "v") else ""
    else:
        vid = ""
    if not _ID.match(vid):
        raise YoutubeError("유튜브 영상 주소를 이해하지 못했어요.")
    return vid


def _walk(obj, key: str):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            else:
                yield from _walk(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)


def _text(x) -> str:
    if not x:
        return ""
    if "simpleText" in x:
        return x["simpleText"]
    return "".join(r.get("text", "") for r in x.get("runs", []))


def parse_search(html: str, limit: int) -> list[dict]:
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});\s*</script>", html, re.S)
    if not m:
        return []
    data = json.loads(m.group(1))
    out = []
    for v in _walk(data, "videoRenderer"):
        vid = v.get("videoId")
        if not vid:
            continue
        out.append(
            {
                "id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": _text(v.get("title")),
                "channel": _text(v.get("ownerText")),
                "length": _text(v.get("lengthText")),
                "views": _text(v.get("viewCountText")),
                "published": _text(v.get("publishedTimeText")),
            }
        )
        if len(out) >= limit:
            break
    return out


async def search(query: str, limit: int = 8) -> list[dict]:
    async with httpx.AsyncClient(
        timeout=15,
        headers={"User-Agent": settings.user_agent, "Accept-Language": "ko-KR,ko;q=0.9"},
        cookies={"CONSENT": "YES+1"},
    ) as c:
        r = await c.get("https://www.youtube.com/results", params={"search_query": query, "hl": "ko", "gl": "KR"})
        r.raise_for_status()
        return parse_search(r.text, limit)


async def title_of(vid: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                "https://www.youtube.com/oembed",
                params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"},
            )
            if r.is_success:
                d = r.json()
                return {"title": d.get("title", ""), "channel": d.get("author_name", "")}
    except Exception:  # noqa: BLE001
        pass
    return {"title": "", "channel": ""}


def _fetch_transcript(vid: str) -> tuple[str, list[dict]]:
    from youtube_transcript_api import YouTubeTranscriptApi

    api = YouTubeTranscriptApi()
    try:
        t = api.fetch(vid, languages=["ko", "en"])
        return t.language_code, [{"start": s.start, "text": s.text} for s in t]
    except Exception as first:  # noqa: BLE001
        try:
            tl = api.list(vid)
            for tr in tl:
                if tr.is_translatable:
                    t = tr.translate("ko").fetch()
                    return "ko(번역)", [{"start": s.start, "text": s.text} for s in t]
            tr = next(iter(tl))
            t = tr.fetch()
            return tr.language_code, [{"start": s.start, "text": s.text} for s in t]
        except Exception:  # noqa: BLE001
            raise YoutubeError(f"자막을 가져올 수 없어요 (자막이 없거나 막힌 영상): {type(first).__name__}") from first


def _ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


async def transcript(url_or_id: str, max_chars: int = 20000) -> dict:
    vid = video_id(url_or_id)
    meta, (lang, segs) = await asyncio.gather(title_of(vid), asyncio.to_thread(_fetch_transcript, vid))
    # 30초 단위로 묶어서 타임스탬프와 함께
    chunks, cur, start = [], [], None
    for s in segs:
        if start is None:
            start = s["start"]
        cur.append(s["text"].replace("\n", " "))
        if s["start"] - start >= 30:
            chunks.append(f"[{_ts(start)}] " + " ".join(cur))
            cur, start = [], None
    if cur:
        chunks.append(f"[{_ts(start or 0)}] " + " ".join(cur))
    text = "\n".join(chunks)
    return {
        "id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "lang": lang,
        **meta,
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
        "length": len(text),
    }
