"""헤드리스 Chromium 관리 (Playwright). 필요할 때 한 번만 띄우고 탭 수를 제한한다."""

from __future__ import annotations

import asyncio
import logging

from playwright.async_api import Browser, Playwright, async_playwright

from .config import settings

log = logging.getLogger(__name__)

_BLOCKED = {"image", "media", "font"}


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

    async def get_html(self, url: str, wait_selector: str | None = None) -> tuple[str, str]:
        """URL을 열어 (최종 URL, HTML)을 돌려준다."""
        browser = await self._ensure()
        async with self._sem:
            ctx = await browser.new_context(
                user_agent=settings.user_agent,
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                viewport={"width": 1280, "height": 900},
            )
            try:
                await ctx.route(
                    "**/*",
                    lambda route: route.abort()
                    if route.request.resource_type in _BLOCKED
                    else route.continue_(),
                )
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=settings.page_timeout_ms)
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
            finally:
                await ctx.close()

    async def close(self) -> None:
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._browser = None
        self._pw = None


pool = BrowserPool()
