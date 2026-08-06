"""Background refresh of a persisted Zoom browser session.

This module never logs or exposes cookie names or values. A failed or clearly
signed-out refresh leaves the last saved cookie file untouched.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from zoom_auth import (
    ZOOM_COOKIE_PATH,
    ZoomCookieChangedError,
    load_zoom_cookies,
    load_zoom_cookies_snapshot,
    save_zoom_cookies_if_unchanged,
)


logger = logging.getLogger(__name__)

KEEPALIVE_URL = "https://app.zoom.us/wc"
KEEPALIVE_ENABLED = os.environ.get(
    "ZOOM_COOKIE_KEEPALIVE",
    "true",
).lower() == "true"
KEEPALIVE_INTERVAL_SECONDS = max(
    15 * 60,
    int(os.environ.get("ZOOM_COOKIE_KEEPALIVE_INTERVAL_MINUTES", "360")) * 60,
)
KEEPALIVE_MIN_INTERVAL_SECONDS = max(
    5 * 60,
    int(os.environ.get("ZOOM_COOKIE_KEEPALIVE_MIN_INTERVAL_MINUTES", "15")) * 60,
)
KEEPALIVE_EXPIRY_MARGIN_SECONDS = max(
    0,
    int(os.environ.get("ZOOM_COOKIE_REFRESH_MARGIN_MINUTES", "60")) * 60,
)
KEEPALIVE_RETRY_SECONDS = max(
    5 * 60,
    int(os.environ.get("ZOOM_COOKIE_KEEPALIVE_RETRY_MINUTES", "30")) * 60,
)
KEEPALIVE_BUSY_RETRY_SECONDS = max(
    60,
    int(os.environ.get("ZOOM_COOKIE_KEEPALIVE_BUSY_RETRY_MINUTES", "5")) * 60,
)
KEEPALIVE_STARTUP_DELAY_SECONDS = max(
    5,
    int(os.environ.get("ZOOM_COOKIE_KEEPALIVE_STARTUP_DELAY_SECONDS", "30")),
)

RefreshFunction = Callable[
    [list[dict[str, Any]]],
    Awaitable[list[dict[str, Any]]],
]


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(
        timestamp,
        tz=timezone.utc,
    ).isoformat(timespec="seconds")


def next_refresh_timestamp(
    cookies: list[dict[str, Any]],
    *,
    now: float | None = None,
    interval_seconds: int = KEEPALIVE_INTERVAL_SECONDS,
    min_interval_seconds: int = KEEPALIVE_MIN_INTERVAL_SECONDS,
    expiry_margin_seconds: int = KEEPALIVE_EXPIRY_MARGIN_SECONDS,
) -> float:
    """Schedule against both a normal interval and the earliest expiry."""
    now = time.time() if now is None else now
    target = now + interval_seconds
    expirations = [
        float(cookie["expires"])
        for cookie in cookies
        if isinstance(cookie.get("expires"), (int, float))
        and not isinstance(cookie.get("expires"), bool)
        and float(cookie["expires"]) > now
    ]
    if expirations:
        target = min(target, min(expirations) - expiry_margin_seconds)
    return max(now + min_interval_seconds, target)


async def _visible(page, selector: str) -> bool:
    try:
        locator = page.locator(selector)
        for index in range(await locator.count()):
            if await locator.nth(index).is_visible():
                return True
    except Exception:
        pass
    return False


async def _login_button_visible(page) -> bool:
    for label in ("登录", "Sign In", "Log In"):
        try:
            locator = page.get_by_role("button", name=label, exact=True)
            for index in range(await locator.count()):
                if await locator.nth(index).is_visible():
                    return True
        except Exception:
            continue
    return False


async def refresh_zoom_session(
    cookies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Visit Zoom PWA and return refreshed cookies after sign-in validation."""
    # Keep the module importable in lightweight management/test environments;
    # the recorder image provides Playwright when an actual refresh is run.
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        try:
            context = await browser.new_context()
            await context.add_cookies(cookies)
            page = await context.new_page()
            await page.goto(
                KEEPALIVE_URL,
                wait_until="domcontentloaded",
                timeout=30_000,
            )
            try:
                await page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass
            await asyncio.sleep(3)

            path = urlparse(page.url).path.lower()
            signed_out = (
                "/signin" in path
                or "/login" in path
                or await _visible(page, '[data-testid="account-ipt"] input')
                or await _visible(page, "input#email")
                or await _login_button_visible(page)
            )
            if signed_out:
                raise RuntimeError("Zoom Cookie 已失效，保活未覆盖原文件")
            if not path.startswith("/wc"):
                raise RuntimeError("Zoom 保活页面状态不明确，未覆盖原文件")

            refreshed = await context.cookies()
            if not refreshed:
                raise RuntimeError("Zoom 保活未取得 Cookie，未覆盖原文件")
            return refreshed
        finally:
            await browser.close()


class ZoomCookieKeepalive:
    def __init__(
        self,
        *,
        path: Path = ZOOM_COOKIE_PATH,
        enabled: bool = KEEPALIVE_ENABLED,
        refresher: RefreshFunction = refresh_zoom_session,
        interval_seconds: int = KEEPALIVE_INTERVAL_SECONDS,
        min_interval_seconds: int = KEEPALIVE_MIN_INTERVAL_SECONDS,
        expiry_margin_seconds: int = KEEPALIVE_EXPIRY_MARGIN_SECONDS,
        retry_seconds: int = KEEPALIVE_RETRY_SECONDS,
        busy_retry_seconds: int = KEEPALIVE_BUSY_RETRY_SECONDS,
        startup_delay_seconds: int = KEEPALIVE_STARTUP_DELAY_SECONDS,
    ):
        self.path = Path(path)
        self.enabled = bool(enabled)
        self.refresher = refresher
        self.interval_seconds = interval_seconds
        self.min_interval_seconds = min_interval_seconds
        self.expiry_margin_seconds = expiry_margin_seconds
        self.retry_seconds = retry_seconds
        self.busy_retry_seconds = busy_retry_seconds
        self.startup_delay_seconds = startup_delay_seconds
        self._lock = threading.Lock()
        self._wake_event: asyncio.Event | None = None
        self._state: dict[str, Any] = {
            "enabled": self.enabled,
            "running": False,
            "last_attempt_at": None,
            "last_success_at": None,
            "last_error": None,
            "next_run_at": None,
            "refresh_count": 0,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _set(self, **values: Any) -> None:
        with self._lock:
            self._state.update(values)

    def notify_cookie_changed(self, loop: asyncio.AbstractEventLoop) -> None:
        """Request a near-immediate refresh from an HTTP handler thread."""
        if not self.enabled:
            return

        def wake() -> None:
            self._set(next_run_at=_iso(time.time() + 2))
            if self._wake_event is not None:
                self._wake_event.set()

        loop.call_soon_threadsafe(wake)

    def notify_cookie_deleted(self, loop: asyncio.AbstractEventLoop) -> None:
        def wake() -> None:
            self._set(
                running=False,
                last_error=None,
                next_run_at=None,
            )
            if self._wake_event is not None:
                self._wake_event.set()

        loop.call_soon_threadsafe(wake)

    async def refresh_once(self) -> dict[str, Any]:
        cookies, revision = load_zoom_cookies_snapshot(self.path)
        if not cookies:
            raise RuntimeError("未配置 Zoom Cookie")

        attempt = time.time()
        self._set(
            running=True,
            last_attempt_at=_iso(attempt),
            last_error=None,
        )
        try:
            refreshed = await self.refresher(cookies)
            saved, _revision = await asyncio.to_thread(
                save_zoom_cookies_if_unchanged,
                refreshed,
                revision,
                self.path,
            )
            saved_cookies = load_zoom_cookies(self.path)
            completed = time.time()
            next_run = next_refresh_timestamp(
                saved_cookies,
                now=completed,
                interval_seconds=self.interval_seconds,
                min_interval_seconds=self.min_interval_seconds,
                expiry_margin_seconds=self.expiry_margin_seconds,
            )
            state = self.status()
            self._set(
                running=False,
                last_success_at=_iso(completed),
                last_error=None,
                next_run_at=_iso(next_run),
                refresh_count=int(state["refresh_count"]) + 1,
            )
            logger.info(
                "Zoom Cookie keepalive succeeded: saved %d cookies; next refresh at %s",
                saved["cookie_count"],
                _iso(next_run),
            )
            return saved
        except Exception as exc:
            changed = isinstance(exc, ZoomCookieChangedError)
            retry_at = time.time() + (
                self.startup_delay_seconds if changed else self.retry_seconds
            )
            self._set(
                running=False,
                last_error=None if changed else str(exc),
                next_run_at=_iso(retry_at),
            )
            if changed:
                logger.info("Zoom Cookie keepalive discarded after file changed")
            else:
                logger.warning("Zoom Cookie keepalive failed: %s", exc)
            raise

    async def run(self, is_busy: Callable[[], bool]) -> None:
        self._wake_event = asyncio.Event()
        logger.info(
            "Zoom Cookie keepalive %s",
            "started" if self.enabled else "disabled",
        )
        if not self.enabled:
            return

        if self.path.is_file():
            self._set(
                next_run_at=_iso(time.time() + self.startup_delay_seconds)
            )

        while True:
            status = self.status()
            next_run_at = status.get("next_run_at")
            configured = self.path.is_file()
            if not configured:
                self._set(next_run_at=None, running=False)
                delay = 60.0
            elif next_run_at is None:
                self._set(
                    next_run_at=_iso(time.time() + self.startup_delay_seconds)
                )
                delay = float(self.startup_delay_seconds)
            else:
                due = datetime.fromisoformat(next_run_at).timestamp()
                delay = max(0.0, due - time.time())

            if configured and delay <= 0:
                if is_busy():
                    retry_at = time.time() + self.busy_retry_seconds
                    self._set(next_run_at=_iso(retry_at))
                    logger.info(
                        "Zoom Cookie keepalive deferred while a meeting task is active"
                    )
                else:
                    try:
                        await self.refresh_once()
                    except Exception:
                        pass
                continue

            self._wake_event.clear()
            try:
                await asyncio.wait_for(
                    self._wake_event.wait(),
                    timeout=min(max(delay, 0.1), 5.0),
                )
            except asyncio.TimeoutError:
                pass
