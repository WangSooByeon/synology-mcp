"""헤드리스 Chromium 관리 (Playwright). 필요할 때 한 번만 띄우고 탭 수를 제한한다."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from playwright.async_api import Browser, Playwright, async_playwright

from .config import settings

log = logging.getLogger(__name__)

_BLOCKED = {"image", "media", "font"}
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-S921N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)


class BrowserPool:
    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(settings.max_pages)

    async def _ensure(self) -> Browser:
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                if self._pw is None:
                    self._pw = await async_playwright().start()
                log.info("Chromium 시작")
                self._browser = await self._pw.chromium.launch(
                    headless=True,
                    executable_path=settings.browser_path or None,
                    args=["--disable-dev-shm-usage", "--no-sandbox"],
                )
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
                if block_assets:
                    await ctx.route(
                        "**/*",
                        lambda route: route.abort()
                        if route.request.resource_type in _BLOCKED
                        else route.continue_(),
                    )
                pg = await ctx.new_page()
                pg.set_default_timeout(settings.page_timeout_ms)
                yield pg
            finally:
                await ctx.close()

    async def get_html(self, url: str, wait_selector: str | None = None, cookies: list[dict] | None = None,
                       settle_ms: int = 0) -> tuple[str, str]:
        """URL을 열어 (최종 URL, HTML)을 돌려준다. cookies 를 주면 그 로그인 상태로 연다."""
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
            return page.url, await page.content()

    async def close(self) -> None:
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._browser = None
        self._pw = None


pool = BrowserPool()
