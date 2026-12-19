"""웹 페이지 본문 추출. 가벼운 HTTP 요청을 먼저 시도하고, 부족하면 헤드리스 브라우저로 연다."""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import parse_qs, urlparse

import httpx
import trafilatura
from bs4 import BeautifulSoup

from . import urlguard
from .browser import pool
from .config import settings
from .text import clean_text, sponsorship

log = logging.getLogger(__name__)

MIN_TEXT = 300  # 이보다 짧으면 브라우저로 다시 시도
MAX_HTML_BYTES = 5 * 1024 * 1024  # HTTP로 읽는 HTML 상한 (스트리밍으로 중단)

_BLOG_PATH = re.compile(r"^/([A-Za-z0-9_\-]+)/(\d{6,})")
# 네이버 블로그 본문 컨테이너 (스마트에디터 ONE / 2.0 / 구버전)
_NAVER_BLOG_SELECTORS = [".se-main-container", "#postViewArea", ".post_ct", "#viewTypeSelector"]


def naver_blog_mobile_url(url: str) -> str | None:
    """blog.naver.com 주소를 iframe 없는 모바일 주소로 바꾼다."""
    p = urlparse(url)
    if not p.netloc.endswith("blog.naver.com"):
        return None
    m = _BLOG_PATH.match(p.path)
    if m:
        return f"https://m.blog.naver.com/{m.group(1)}/{m.group(2)}"
    q = parse_qs(p.query)
    if "blogId" in q and "logNo" in q:
        return f"https://m.blog.naver.com/{q['blogId'][0]}/{q['logNo'][0]}"
    return None


def _naver_blog_text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "lxml")
    title = ""
    for sel in (".se-title-text", ".tit_h3", "h3.se_textarea", "title"):
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            title = el.get_text(" ", strip=True)
            break
    for sel in _NAVER_BLOG_SELECTORS:
        el = soup.select_one(sel)
        if el:
            for bad in el.select("script, style, .se-oglink-info, .se-map-info"):
                bad.decompose()
            paras = [p.get_text(" ", strip=True) for p in el.select("p, .se-text-paragraph, li")]
            text = "\n".join(t for t in paras if t) or el.get_text("\n", strip=True)
            return title, clean_text(text)
    return title, ""


def _generic_text(html: str, url: str) -> tuple[str, str, str]:
    raw = trafilatura.extract(
        html,
        url=url,
        output_format="json",
        with_metadata=True,
        include_comments=False,
        include_tables=True,
        favor_recall=True,
    )
    if not raw:
        return "", "", ""
    d = json.loads(raw)
    return d.get("title") or "", d.get("date") or "", clean_text(d.get("text") or "")


def _extract(url: str, html: str) -> dict:
    if "blog.naver.com" in urlparse(url).netloc:
        title, text = _naver_blog_text(html)
        if text:
            return {"title": title, "date": "", "text": text}
    title, date, text = _generic_text(html, url)
    return {"title": title, "date": date, "text": text}


async def _http_get(url: str, transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, str] | None:
    """공인 주소만, 리다이렉트 단계마다 재검사하며, MAX_HTML_BYTES까지만 읽는다.

    사설망 주소·상한 초과·실패면 None (호출한 쪽이 브라우저로 넘어가며 거기서 다시 막힌다).
    """
    try:
        async with httpx.AsyncClient(
            timeout=10,
            follow_redirects=False,  # 리다이렉트는 urlguard가 단계마다 검사하며 따라간다
            transport=transport,
            headers={"User-Agent": settings.user_agent, "Accept-Language": "ko-KR,ko;q=0.9"},
        ) as c, urlguard.guarded_stream(c, url) as r:
            if r.status_code >= 400 or "html" not in r.headers.get("content-type", "html"):
                return None
            data = await urlguard.read_capped(r, MAX_HTML_BYTES)
            return str(r.url), data.decode(r.encoding or "utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        log.debug("http get 실패 %s: %s", url, e)
        return None


def naver_cookies() -> list[dict]:
    """.env 의 NAVER_COOKIES ("NID_AUT=...; NID_SES=...") → 브라우저 쿠키."""
    out = []
    for part in settings.naver_cookies.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            out.append({"name": k.strip(), "value": v.strip(), "domain": ".naver.com", "path": "/"})
    return out


def _is_naver(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host == "naver.com" or host.endswith(".naver.com")


async def read(url: str, use_browser: bool | None = None, max_chars: int = 8000, naver_login: bool = False) -> dict:
    """페이지를 읽어 {url, title, date, text, sponsored, ...}를 돌려준다.
    naver_login=True 면 주인 네이버 로그인 상태(쿠키)로 브라우저에서 연다 (네이버 주소만)."""
    target = naver_blog_mobile_url(url) or url
    result: dict | None = None
    via = "http"

    if naver_login:
        if not settings.naver_cookies:
            raise RuntimeError("네이버 로그인 정보(NAVER_COOKIES)가 NAS에 저장돼 있지 않아요.")
        if not _is_naver(url):
            raise RuntimeError("로그인 읽기는 네이버 주소(*.naver.com)에서만 쓸 수 있어요.")
        final, html = await pool.get_html(url, cookies=naver_cookies(), settle_ms=2500)
        result, via = _extract(final, html), "browser+naver_login"
        if "nid.naver.com" in final:
            raise RuntimeError("네이버 로그인이 풀렸어요. NAVER_COOKIES 를 새로 넣어 주세요.")
        text = result["text"]
        return {
            "url": url, "title": result["title"], "date": result["date"], "text": text[:max_chars],
            "truncated": len(text) > max_chars, "length": len(text), "via": via, **sponsorship(text),
        }

    if use_browser is not True:
        got = await _http_get(target)
        if got:
            final, html = got
            result = _extract(final, html)

    if result is None or (use_browser is None and len(result["text"]) < MIN_TEXT):
        wait = ".se-main-container" if "blog.naver.com" in target else None
        try:
            final, html = await pool.get_html(target, wait_selector=wait)
            browsed = _extract(final, html)
            if result is None or len(browsed["text"]) > len(result["text"]):
                result, via = browsed, "browser"
        except Exception:
            if result is None:
                raise
            log.info("브라우저 열기 실패, HTTP 결과 사용: %s", url)

    text = result["text"]
    info = sponsorship(text)
    if "cafe.naver.com" in url and len(text) < MIN_TEXT:
        text += "\n\n(네이버 카페 글은 로그인/가입이 필요한 경우가 많아 본문을 못 읽었을 수 있어요.)"
    return {
        "url": url,
        "title": result["title"],
        "date": result["date"],
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
        "length": len(text),
        "via": via,
        **info,
    }
