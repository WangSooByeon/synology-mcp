"""네이버 블로그 댓글: 초안 미리보기 → 사용자 승인 → 한 건씩 게시.

대량·무인 자동 댓글은 네이버 운영정책상 스팸으로 계정이 제한될 수 있어 일부러 막아 두었다.
- 미리보기에서 받은 확인 코드가 있어야만 게시
- 하루 개수 제한, 최소 간격, 같은 글 중복 금지, 링크 금지
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from pathlib import Path

from . import statefile
from .browser import pool
from .config import settings
from .extract import naver_blog_mobile_url

log = logging.getLogger(__name__)

MAX_LEN = 300
PREVIEW_TTL = 15 * 60
_URL_RE = re.compile(r"(https?://|www\.|\.com\b|\.kr\b|\.net\b|open\.kakao)", re.I)

_previews: dict[str, dict] = {}


class CommentError(RuntimeError):
    pass


# ---- 상태 저장 (게시 기록) ----------------------------------------------------

def _state_path() -> Path:
    p = Path(settings.data_dir)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        p = Path("/tmp")
    return p / "comments.json"


# 저장 필드 화이트리스트 (모르는 필드는 로드 때 버림)
_FIELDS = ("ts", "blog_id", "log_no", "text")


def _load() -> list[dict]:
    """게시 기록 읽기. 파일 손상 시 StateCorruptError (덮어쓰기 방지)."""
    raw = statefile.load_json(_state_path(), list, expect=list, secret=True)
    out = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("ts"), (int, float)):
            continue
        out.append({
            "ts": float(item["ts"]),
            "blog_id": item.get("blog_id") if isinstance(item.get("blog_id"), str) else "",
            "log_no": item.get("log_no") if isinstance(item.get("log_no"), str) else "",
            "text": item.get("text") if isinstance(item.get("text"), str) else "",
        })
    return out


def _save(history: list[dict]) -> None:
    cutoff = time.time() - 30 * 86400
    rows = [{k: h.get(k) for k in _FIELDS} for h in history if h["ts"] > cutoff]
    statefile.save_json(_state_path(), rows, secret=True)


def post_key(url: str) -> tuple[str, str]:
    mob = naver_blog_mobile_url(url)
    if not mob:
        raise CommentError("네이버 블로그 글 주소(blog.naver.com/아이디/글번호)만 지원해요.")
    blog_id, log_no = mob.rstrip("/").split("/")[-2:]
    return blog_id, log_no


def check_text(text: str) -> str:
    t = text.strip()
    if not t:
        raise CommentError("댓글 내용이 비어 있어요.")
    if len(t) > MAX_LEN:
        raise CommentError(f"댓글은 {MAX_LEN}자 이하로 써 주세요 (지금 {len(t)}자).")
    if _URL_RE.search(t):
        raise CommentError("댓글에 링크나 연락처를 넣을 수 없어요 (스팸 방지).")
    return t


def check_limits(blog_id: str, log_no: str, now: float | None = None) -> None:
    now = now or time.time()
    hist = _load()
    today = [h for h in hist if now - h["ts"] < 86400]
    if len(today) >= settings.comment_daily_limit:
        raise CommentError(f"최근 24시간 동안 {len(today)}개를 달아서 하루 한도({settings.comment_daily_limit}개)에 걸렸어요.")
    if hist:
        gap = now - max(h["ts"] for h in hist)
        if gap < settings.comment_min_interval_sec:
            raise CommentError(f"너무 빨라요. {int(settings.comment_min_interval_sec - gap)}초 뒤에 다시 시도해 주세요.")
    if any(h["blog_id"] == blog_id and h["log_no"] == log_no for h in hist):
        raise CommentError("이 글에는 이미 댓글을 달았어요 (같은 글 중복 금지).")


def _require_enabled() -> None:
    if not settings.enable_comments:
        raise CommentError("댓글 기능이 꺼져 있어요. .env 에 ENABLE_COMMENTS=true 를 넣고 컨테이너를 다시 시작하세요.")
    if not settings.naver_cookies:
        raise CommentError("네이버 로그인 쿠키(NAVER_COOKIES)가 없어요. README의 '댓글 기능 켜기'를 참고하세요.")


# ---- 미리보기 / 게시 ----------------------------------------------------------

def preview(url: str, text: str) -> dict:
    _require_enabled()
    blog_id, log_no = post_key(url)
    t = check_text(text)
    check_limits(blog_id, log_no)
    code = secrets.token_hex(3)
    _previews[code] = {"blog_id": blog_id, "log_no": log_no, "text": t, "ts": time.time()}
    for k in [k for k, v in _previews.items() if time.time() - v["ts"] > PREVIEW_TTL]:
        _previews.pop(k, None)
    return {"code": code, "blog_id": blog_id, "log_no": log_no, "text": t}


def _cookies() -> list[dict]:
    from .extract import naver_cookies

    return naver_cookies()


def comment_page_url(blog_id: str, log_no: str) -> str:
    return f"https://m.blog.naver.com/CommentList.naver?blogId={blog_id}&logNo={log_no}"


# 네이버 댓글(cbox) 입력칸/등록 버튼. 화면 개편 대비 여러 후보를 둔다.
INPUT_SELECTORS = [
    "textarea.u_cbox_text",
    "div.u_cbox_text[contenteditable='true']",
    ".u_cbox_write_box textarea",
    ".u_cbox_write_box [contenteditable='true']",
]
SUBMIT_SELECTORS = ["button.u_cbox_btn_upload", ".u_cbox_write_box button[type='submit']", "button:has-text('등록')"]
LOGGED_OUT_SELECTORS = [".u_cbox_write_login", "a.u_cbox_btn_login", ".u_cbox_login"]


async def _first(page, selectors: list[str], timeout: int = 4000):
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            await loc.wait_for(state="visible", timeout=timeout)
            return loc
        except Exception:  # noqa: BLE001
            continue
    return None


async def login_status() -> dict:
    if not settings.naver_cookies:
        return {"logged_in": False, "reason": "NAVER_COOKIES 없음"}
    async with pool.page(cookies=_cookies()) as page:
        await page.goto("https://m.naver.com/", wait_until="domcontentloaded")
        html = await page.content()
        logged = "NID_AUT" in {c["name"] for c in await page.context.cookies()} and (
            "로그아웃" in html or "MM_LOGOUT" in html or "/nidlogin.logout" in html
        )
        return {"logged_in": logged}


async def post(code: str, url: str, text: str) -> dict:
    _require_enabled()
    pv = _previews.get(code)
    if not pv or time.time() - pv["ts"] > PREVIEW_TTL:
        raise CommentError("확인 코드가 없거나 만료됐어요. comment_preview 부터 다시 해 주세요.")
    blog_id, log_no = post_key(url)
    if (pv["blog_id"], pv["log_no"]) != (blog_id, log_no) or pv["text"] != text.strip():
        raise CommentError("미리보기 때와 글 주소나 댓글 내용이 달라요. 바뀐 내용으로 다시 미리보기 해 주세요.")
    check_limits(blog_id, log_no)

    async with pool.page(cookies=_cookies(), mobile=True) as page:
        await page.goto(comment_page_url(blog_id, log_no), wait_until="domcontentloaded")
        if await _first(page, LOGGED_OUT_SELECTORS, timeout=1500):
            raise CommentError("네이버 로그인이 풀렸어요. 쿠키(NAVER_COOKIES)를 새로 넣어 주세요.")
        box = await _first(page, INPUT_SELECTORS, timeout=8000)
        if not box:
            raise CommentError("댓글 입력칸을 못 찾았어요. 댓글이 막힌 글이거나 네이버 화면이 바뀌었을 수 있어요.")
        await box.click()
        await page.keyboard.type(pv["text"], delay=40)
        btn = await _first(page, SUBMIT_SELECTORS)
        if not btn:
            raise CommentError("등록 버튼을 못 찾았어요.")
        await btn.click()
        try:
            await page.get_by_text(pv["text"][:20]).first.wait_for(timeout=8000)
            ok = True
        except Exception:  # noqa: BLE001
            ok = False

    _previews.pop(code, None)
    if not ok:
        raise CommentError("등록 버튼은 눌렀지만 댓글이 목록에 보이지 않아요. 블로그에서 직접 확인해 주세요.")
    hist = _load()
    hist.append({"ts": time.time(), "blog_id": blog_id, "log_no": log_no, "text": pv["text"]})
    _save(hist)
    return {"ok": True, "url": f"https://blog.naver.com/{blog_id}/{log_no}"}


def history(days: int = 7) -> list[dict]:
    cutoff = time.time() - days * 86400
    return [h for h in _load() if h["ts"] > cutoff]
