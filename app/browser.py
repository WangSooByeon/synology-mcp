"""헤드리스 Chromium 관리 (Playwright). 필요할 때 한 번만 띄우고 탭 수를 제한한다."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from playwright.async_api import Browser, Playwright, async_playwright

from . import urlguard
from .config import settings

log = logging.getLogger(__name__)

_BLOCKED = {"image", "media", "font"}
MAX_HTML_CHARS = 5_000_000  # get_html이 돌려주는 HTML 상한 (메모리 보호)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 16; SM-S921N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
)

# DS918+ (mem_limit 3g)에서 Chromium이 메모리를 과하게 쓰지 않도록 하는 실행 인자
_LAUNCH_ARGS = [
    "--disable-dev-shm-usage",   # /dev/shm이 작아도 넘어짐 방지 (compose shm_size와 함께)
    "--no-sandbox",              # NAS 공유 폴더 권한 때문에 root로 실행
    "--disable-gpu",             # GPU 없는 NAS
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-default-apps",
    "--disable-translate",
    "--mute-audio",
    "--no-first-run",
    "--renderer-process-limit=4",  # 탭이 많아도 렌더러 프로세스는 4개까지만
]


def _make_route(block_assets: bool):
    """요청 가로채기: (선택) 무거운 자원 차단 + 집 안 네트워크(사설망) 요청은 항상 차단.

    쿠키를 쓰는 네이버 로그인 경로에서도 사설망 차단은 그대로 적용된다.
    네이버 주소(*.naver.com)만 여는 검사는 호출한 쪽(extract.read)이 따로 한다.
    """

    async def _route(route) -> None:
        req = route.request
        if block_assets and req.resource_type in _BLOCKED:
            await route.abort()
            return
        parts = urlsplit(req.url)
        if parts.scheme in ("http", "https", "ws", "wss"):
            try:
                blocked = await asyncio.to_thread(urlguard.host_blocked, parts.hostname or "")
            except Exception:  # noqa: BLE001 - 검사 자체가 실패하면 막는 쪽으로
                blocked = True
            if blocked:
                await route.abort("blockedbyclient")
                return
        await route.continue_()

    return _route


class BrowserPool:
    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(max(1, settings.max_pages))

    @property
    def running(self) -> bool:
        """브라우저가 살아 있는지. (브라우저가 죽으면 webcontrol 세션도 함께 정리한다)"""
        return bool(self._browser is not None and self._browser.is_connected())

    async def _launch(self) -> Browser:
        assert self._pw is not None
        return await self._pw.chromium.launch(
            headless=True,
            executable_path=settings.browser_path or None,
            args=_LAUNCH_ARGS,
        )

    async def _ensure(self) -> Browser:
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                if self._browser is not None:
                    log.warning("Chromium 연결이 끊어져 다시 시작합니다")
                    self._browser = None
                if self._pw is None:
                    self._pw = await async_playwright().start()
                log.info("Chromium 시작")
                try:
                    self._browser = await self._launch()
                except Exception:
                    # Playwright 프로세스가 반쯤 죽은 경우 한 번 새로 띄워 본다
                    log.warning("Chromium 시작 실패, Playwright를 다시 시작해 봅니다", exc_info=True)
                    try:
                        await self._pw.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    self._pw = await async_playwright().start()
                    self._browser = await self._launch()
            return self._browser

    async def new_context(self, mobile: bool = False, **extra):
        """오래 쓰는 브라우저 조작 세션용 컨텍스트 (탭 수 제한 밖, 호출한 쪽에서 닫아야 함)."""
        browser = await self._ensure()
        return await browser.new_context(**self._opts(mobile), **extra)

    @staticmethod
    def _opts(mobile: bool) -> dict:
        opts: dict = dict(locale="ko-KR", timezone_id="Asia/Seoul")
        if mobile:
            opts.update(user_agent=MOBILE_UA, viewport={"width": 412, "height": 900}, is_mobile=True, has_touch=True)
        else:
            opts.update(user_agent=settings.user_agent, viewport={"width": 1280, "height": 900})
        return opts

    @asynccontextmanager
    async def page(self, cookies: list[dict] | None = None, mobile: bool = False, block_assets: bool = True):
        """새 브라우저 컨텍스트의 탭 하나를 빌려준다 (끝나면 자동으로 닫음)."""
        browser = await self._ensure()
        async with self._sem:
            ctx = await browser.new_context(**self._opts(mobile))
            try:
                if cookies:
                    await ctx.add_cookies(cookies)
                # 사설망 차단은 쿠키 유무와 상관없이 항상, 자원 차단은 block_assets일 때만
                await ctx.route("**/*", _make_route(block_assets))
                pg = await ctx.new_page()
                pg.set_default_timeout(settings.page_timeout_ms)
                yield pg
            finally:
                try:
                    await ctx.close()
                except Exception as e:  # noqa: BLE001 - 이미 닫혔거나 브라우저가 죽은 경우
                    log.debug("브라우저 컨텍스트 닫기 실패: %s", e)

    async def get_html(self, url: str, wait_selector: str | None = None, cookies: list[dict] | None = None,
                       settle_ms: int = 0) -> tuple[str, str]:
        """URL을 열어 (최종 URL, HTML)을 돌려준다. cookies 를 주면 그 로그인 상태로 연다.

        열기 전에 공인 주소인지 검사하고(urlguard), 페이지 안의 하위 요청·리다이렉트도
        route에서 사설망이면 차단한다. HTML은 MAX_HTML_CHARS까지만 돌려준다.
        """
        await urlguard.check_url_async(url)
        async with self.page(cookies=cookies, block_assets=not cookies) as page:
            await page.goto(url, wait_until="domcontentloaded", timeout=settings.page_timeout_ms)
            if settle_ms:
                await page.wait_for_timeout(settle_ms)
            if wait_selector:
                try:
                    await page.wait_for_selector(wait_selector, timeout=5000)
                except Exception:  # noqa: BLE001 - 없으면 그냥 진행
                    pass
            else:
                try:
                    await page.wait_for_load_state("networkidle", timeout=4000)
                except Exception:  # noqa: BLE001
                    pass
            final = page.url
            if urlsplit(final).scheme in ("http", "https"):
                await urlguard.check_url_async(final)  # 리다이렉트로 사설망에 닿았으면 여기서도 차단
            html = await page.content()
            return final, html[:MAX_HTML_CHARS]

    async def close(self) -> None:
        browser, pw = self._browser, self._pw
        self._browser, self._pw = None, None
        if browser:
            try:
                await browser.close()
            except Exception as e:  # noqa: BLE001
                log.debug("Chromium 닫기 실패: %s", e)
        if pw:
            try:
                await pw.stop()
            except Exception as e:  # noqa: BLE001
                log.debug("Playwright 정지 실패: %s", e)


pool = BrowserPool()
