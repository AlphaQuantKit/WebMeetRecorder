import asyncio
import json
import logging
import os
import re
import struct
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse, urlunparse

import randomname

from playwright.async_api import async_playwright, Page

from zoom_auth import (
    load_zoom_cookies,
)

logger = logging.getLogger(__name__)

RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", "/recordings"))
GUEST_NAME = os.environ.get("GUEST_NAME", "WebMeet Recorder")
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
DEFAULT_RECORDING_FORMAT = os.environ.get(
    "RECORDING_FORMAT",
    "mkv",
).strip().lower()
if DEFAULT_RECORDING_FORMAT not in {"mkv", "mp4"}:
    DEFAULT_RECORDING_FORMAT = "mkv"

ZOOM_MEETING_END_PHRASES = (
    "been ended by host",
    "been ended by the host",
    "the host has ended the meeting",
    "host has ended the meeting",
    "meeting has ended",
    "meeting is ended",
    "this meeting has ended",
    "removed from this meeting",
    "主持人已结束会议",
    "会议已由主持人结束",
    "此会议已结束",
    "会议已结束",
    "已被移出会议",
)

# ── Audio-wait settings ───────────────────────────────────────────────────────
# How long (seconds) to wait for audio before starting the recording anyway.
# Set to 0 to disable the feature and start FFmpeg immediately on join.
AUDIO_WAIT_TIMEOUT = int(os.environ.get("AUDIO_WAIT_TIMEOUT", "300"))
# Minimum RMS level (out of 32 767) considered "audio present".
AUDIO_RMS_THRESHOLD = int(os.environ.get("AUDIO_RMS_THRESHOLD", "100"))
_AUDIO_SAMPLE_RATE = 16_000   # Hz — enough for level detection, low CPU
_AUDIO_CHUNK_SECS = 0.25      # read window per iteration

Callback = Callable[..., Awaitable[None]]


def _is_google_meet_url(url: str) -> bool:
    try:
        return "meet.google.com" in urlparse(url).netloc.lower()
    except Exception:
        return False


def build_zoom_web_client_url(url: str) -> str:
    """Build a /wc URL while preserving vanity host and every query value."""
    parsed = urlparse(url)
    if re.fullmatch(
        r"/wc/\d+/join/?",
        parsed.path,
        re.IGNORECASE,
    ):
        return urlunparse(parsed._replace(fragment=""))
    match = re.fullmatch(r"/(?:j|w)/(\d+)/?", parsed.path, re.IGNORECASE)
    if not match:
        raise ValueError("Zoom URL does not contain a meeting/webinar ID")
    return urlunparse(
        parsed._replace(
            path=f"/wc/{match.group(1)}/join",
            fragment="",
        )
    )


# ── Display pool ──────────────────────────────────────────────────────────────

class DisplayPool:
    def __init__(self, base: int = 99, max_slots: int = 5):
        self._base = base
        self._max = max_slots
        self._lock = asyncio.Lock()
        self._procs: dict[int, subprocess.Popen] = {}  # display_num → Xvfb proc

    async def _ensure_pulseaudio(self) -> None:
        """Restart PulseAudio if it's not responding."""
        check = subprocess.run(["pactl", "info"], capture_output=True)
        if check.returncode != 0:
            logger.warning("PulseAudio not responding — restarting...")
            subprocess.run(
                ["pulseaudio", "--start", "--exit-idle-time=-1", "--log-level=error"],
                capture_output=True,
            )
            await asyncio.sleep(2)
            logger.info("PulseAudio restarted")

    async def acquire(self) -> tuple[int, str, str]:
        """Allocate a display slot. Returns (display_num, ':N', 'virtual_N.monitor')."""
        async with self._lock:
            await self._ensure_pulseaudio()
            for n in range(self._base, self._base + self._max):
                if n not in self._procs:
                    lock_file = f"/tmp/.X{n}-lock"
                    if os.path.exists(lock_file):
                        os.remove(lock_file)
                    proc = subprocess.Popen(
                        [
                            "Xvfb", f":{n}",
                            "-screen", "0", "1920x1200x24",
                            "-ac", "+extension", "GLX", "+render", "-noreset",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    await asyncio.sleep(1)
                    sink = f"virtual_{n}"
                    try:
                        subprocess.run(
                            [
                                "pactl", "load-module", "module-null-sink",
                                f"sink_name={sink}",
                                f"sink_properties=device.description={sink}",
                            ],
                            check=True,
                            capture_output=True,
                        )
                    except subprocess.CalledProcessError as e:
                        proc.terminate()
                        raise RuntimeError(f"Failed to create audio sink: {e.stderr.decode().strip()}") from e
                    self._procs[n] = proc
                    logger.info("DisplayPool: allocated :%d / %s", n, sink)
                    return n, f":{n}", f"{sink}.monitor"
            raise RuntimeError(f"No available display slots (max {self._max})")

    async def release(self, display_num: int) -> None:
        """Free a display slot and clean up Xvfb + PulseAudio sink."""
        async with self._lock:
            proc = self._procs.pop(display_num, None)
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            sink = f"virtual_{display_num}"
            try:
                result = subprocess.run(
                    ["pactl", "list", "short", "modules"],
                    capture_output=True, text=True,
                )
                for line in result.stdout.splitlines():
                    if sink in line:
                        subprocess.run(["pactl", "unload-module", line.split()[0]])
                        break
            except Exception as e:
                logger.warning("Could not unload sink %s: %s", sink, e)
            logger.info("DisplayPool: released :%d", display_num)


_display_pool = DisplayPool()


# ── ZoomRecorder ──────────────────────────────────────────────────────────────

class ZoomRecorder:
    def __init__(
        self,
        display: str = ":99",
        sink: str = "virtual.monitor",
        guest_name: str = GUEST_NAME,
        recording_prefix: Optional[str] = None,
        meeting_password: Optional[str] = None,
        debug: Optional[bool] = None,
        recording_format: str = DEFAULT_RECORDING_FORMAT,
        auto_stop_on_end: bool = True,
        on_started: Optional[Callback] = None,
        on_stopped: Optional[Callback] = None,
        on_error: Optional[Callback] = None,
        on_dialog: Optional[Callback] = None,
        on_waiting: Optional[Callback] = None,
        on_meeting_ended: Optional[Callback] = None,
    ):
        self.display = display
        self.sink = sink
        self.guest_name = guest_name
        self.recording_prefix = recording_prefix
        self.meeting_password = meeting_password
        self.debug = DEBUG if debug is None else bool(debug)
        self.recording_format = recording_format.strip().lower()
        if self.recording_format not in {"mkv", "mp4"}:
            raise ValueError("录制格式只支持 mkv 或 mp4")
        self.auto_stop_on_end = bool(auto_stop_on_end)
        self.on_started = on_started
        self.on_stopped = on_stopped
        self.on_error = on_error
        self.on_dialog = on_dialog
        self.on_waiting = on_waiting
        self.on_meeting_ended = on_meeting_ended
        self.is_recording = False
        self.current_url: Optional[str] = None
        self.output_path: Optional[Path] = None
        self._start_time: Optional[float] = None
        self._started_at: Optional[datetime] = None
        self._auto_ended = False
        self._meeting_end_detected = False
        self._ffmpeg: Optional[subprocess.Popen] = None
        self._ffmpeg_log = None
        self._stop_event = asyncio.Event()
        self._dialog_pending: bool = False
        self._session_errored: bool = False
        self.failure_screenshot_path: Optional[Path] = None
        self._debug_screenshot_index = 0

    def elapsed_str(self) -> str:
        if self._start_time is None:
            return "0m00s"
        elapsed = int(time.monotonic() - self._start_time)
        m, s = divmod(elapsed, 60)
        return f"{m}m{s:02d}s"

    def file_size_str(self) -> str:
        try:
            if self.output_path and self.output_path.exists():
                size = self.output_path.stat().st_size
                if size >= 1_073_741_824:
                    return f"{size / 1_073_741_824:.1f} GB"
                if size >= 1_048_576:
                    return f"{size / 1_048_576:.1f} MB"
                return f"{size / 1024:.1f} KB"
        except Exception:
            pass
        return "—"

    async def record(self, url: str) -> None:
        self.is_recording = True
        self._stop_event.clear()
        self._session_errored = False
        self._auto_ended = False
        self._meeting_end_detected = False
        self.failure_screenshot_path = None
        self._debug_screenshot_index = 0
        self._start_time = time.monotonic()
        self._started_at = datetime.now()

        is_google_meet = _is_google_meet_url(url)
        self.current_url = url

        page: Optional[Page] = None

        try:
            # Open Zoom's web client directly. Loading /j or /w first makes
            # Chromium prompt for the zoommtg:// desktop-app protocol via
            # xdg-open. Preserve the vanity host and every invitation query
            # parameter, including webinar registrant tokens.
            web_url = (
                url
                if is_google_meet
                else build_zoom_web_client_url(url)
            )

            if not self.recording_prefix:
                self.recording_prefix = randomname.get_name()
            datestamp = datetime.now().strftime("%Y%m%d")
            folder_stem = f"{self.recording_prefix}_{datestamp}"
            recording_dir = RECORDINGS_DIR / folder_stem
            recording_dir.mkdir(parents=True, exist_ok=True)
            self.output_path = recording_dir / (
                f"{self.recording_prefix}.{self.recording_format}"
            )

            logger.info(
                "Joining %s (display=%s)",
                web_url,
                self.display,
            )
            logger.info("Output: %s", self.output_path)

            async with async_playwright() as pw:
                browser = await pw.chromium.launch(
                    headless=False,
                    env={**os.environ, "DISPLAY": self.display},
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--use-fake-ui-for-media-stream",
                        "--use-fake-device-for-media-stream",
                        "--autoplay-policy=no-user-gesture-required",
                        "--disable-blink-features=AutomationControlled",
                        "--start-maximized",
                        "--window-size=1920,1200",
                    ],
                )
                ctx = await browser.new_context(
                    no_viewport=True,
                    permissions=["microphone", "camera"],
                )

                if not is_google_meet:
                    try:
                        zoom_cookies = load_zoom_cookies()
                    except RuntimeError as exc:
                        # A stale optional auth file must not break public
                        # meetings. Auth-only meetings will surface a clear
                        # failure after the first navigation.
                        zoom_cookies = []
                        logger.warning("%s; continuing without saved cookies", exc)
                    if zoom_cookies:
                        await ctx.add_cookies(zoom_cookies)
                        logger.info(
                            "Loaded %d saved Zoom cookies before navigation",
                            len(zoom_cookies),
                        )
                page = await ctx.new_page()

                if is_google_meet:
                    await self._join_google_meet(page, web_url)
                    chrome_height = 0  # no crop for Google Meet
                else:
                    page = await self._join_meeting(page, web_url)
                    # Measure browser chrome height for cropping
                    try:
                        chrome_height = await page.evaluate(
                            "window.outerHeight - window.innerHeight"
                        )
                        chrome_height = max(0, int(chrome_height))
                    except Exception:
                        chrome_height = 0
                    logger.info("Browser chrome height: %dpx", chrome_height)

                if is_google_meet:
                    async def _gmeet_guard():
                        _cant_join = ("you can't join this video call", "cannot join this video call")
                        while not self._stop_event.is_set():
                            await asyncio.sleep(3)
                            try:
                                if page.is_closed():
                                    return
                                current_url = page.url
                                if "meet.google.com" not in current_url:
                                    msg = f"Google Meet: browser redirected to {current_url!r}."
                                elif any(p in (await page.evaluate("document.body.innerText")).lower() for p in _cant_join):
                                    msg = "Google Meet: unable to join this video call. Meeting may require a signed-in Google account."
                                else:
                                    continue
                                self._session_errored = True
                                self._stop_event.set()
                                logger.warning("GMeet guard: %s", msg)
                                if self.on_error:
                                    await self.on_error(msg)
                                return
                            except Exception:
                                pass
                    guard = asyncio.create_task(_gmeet_guard())
                    try:
                        await self._wait_for_audio()
                    finally:
                        guard.cancel()
                        try:
                            await guard
                        except (asyncio.CancelledError, Exception):
                            pass
                else:
                    async def _zoom_guard():
                        while not self._stop_event.is_set():
                            await asyncio.sleep(3)
                            try:
                                failure = await self._zoom_failure_message(page)
                                if not failure:
                                    continue
                                self._session_errored = True
                                self._stop_event.set()
                                logger.warning("Zoom guard: %s", failure)
                                if self.on_error:
                                    await self.on_error(failure)
                                return
                            except Exception:
                                pass

                    guard = asyncio.create_task(_zoom_guard())
                    try:
                        await self._wait_for_audio()
                    finally:
                        guard.cancel()
                        try:
                            await guard
                        except (asyncio.CancelledError, Exception):
                            pass

                if self._session_errored:
                    return

                self._ffmpeg = self._start_ffmpeg(str(self.output_path), chrome_height)
                logger.info("FFmpeg started → %s", self.output_path)

                if self.on_started:
                    await self.on_started(str(self.output_path))

                if is_google_meet:
                    await self._watch_google_meet(page)
                else:
                    await self._watch_meeting(page)

                self._auto_ended = not self._stop_event.is_set()
                await browser.close()

        except Exception as exc:
            self._session_errored = True
            safe_message = str(exc)
            failure_screenshot = await self._save_failure_screenshot(page)
            if failure_screenshot:
                try:
                    display_path = failure_screenshot.relative_to(
                        RECORDINGS_DIR
                    )
                except ValueError:
                    display_path = failure_screenshot
                safe_message += f"；失败截图：{display_path}"
            logger.error("Recorder failed: %s", safe_message)
            if self.on_error:
                await self.on_error(safe_message)
        finally:
            elapsed = int(time.monotonic() - self._start_time)
            self._stop_ffmpeg()
            self.is_recording = False
            self.current_url = None

            if self.output_path and not self._session_errored:
                metadata = {
                    "recording_name": self.recording_prefix,
                    "url": url,
                    "duration_seconds": elapsed,
                    "started_at": self._started_at.isoformat() if self._started_at else None,
                    "format": self.recording_format,
                    "auto_stop_on_end": self.auto_stop_on_end,
                }
                try:
                    meta_path = self.output_path.parent / ".metadata.json"
                    meta_path.write_text(
                        json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
                    )
                except Exception as e:
                    logger.warning("Could not write metadata: %s", e)

            if self.output_path and not self._session_errored and self.on_stopped:
                m, s = divmod(elapsed, 60)
                duration_str = f"{m}m{s:02d}s"
                size_str = self.file_size_str()
                reason = "host ended" if self._auto_ended else "manual stop"
                logger.info(
                    "Recording done — %s | duration=%s | size=%s | reason=%s",
                    self.output_path.parent.name, duration_str, size_str, reason,
                )
                await self.on_stopped(
                    str(self.output_path), duration_str, size_str, self._auto_ended,
                )

    async def stop(self) -> None:
        self._stop_event.set()

    async def capture_live_screenshot(self) -> bytes:
        """Capture the current Xvfb display and return one PNG frame."""
        if not self.is_recording:
            raise RuntimeError("当前没有可截屏的录制任务")

        def capture() -> bytes:
            try:
                result = subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "x11grab",
                        "-i",
                        self.display,
                        "-frames:v",
                        "1",
                        "-f",
                        "image2pipe",
                        "-vcodec",
                        "png",
                        "pipe:1",
                    ],
                    capture_output=True,
                    timeout=10,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("实时截屏超时") from exc

            if result.returncode != 0 or not result.stdout.startswith(
                b"\x89PNG\r\n\x1a\n"
            ):
                detail = result.stderr.decode(
                    errors="replace"
                )[-300:]
                raise RuntimeError(
                    f"实时截屏失败：{detail or 'FFmpeg 未返回 PNG'}"
                )
            return result.stdout

        return await asyncio.to_thread(capture)

    # ------------------------------------------------------------------

    async def _screenshot(self, page: Page, label: str) -> None:
        if not self.debug:
            return
        try:
            self._debug_screenshot_index += 1
            safe_label = re.sub(
                r"[^a-zA-Z0-9_-]+",
                "_",
                label,
            ).strip("_") or "step"
            target_dir = (
                self.output_path.parent / "debug"
                if self.output_path
                else RECORDINGS_DIR / "debug"
            )
            target_dir.mkdir(parents=True, exist_ok=True)
            path = target_dir / (
                f"{self._debug_screenshot_index:03d}_{safe_label}.png"
            )
            await page.screenshot(
                path=str(path),
                full_page=False,
                timeout=10_000,
            )
            logger.info("Debug screenshot: %s", path)
        except Exception as e:
            logger.warning("Debug screenshot failed (%s): %s", label, e)

    async def _save_failure_screenshot(
        self,
        page: Optional[Page],
    ) -> Optional[Path]:
        """Always capture the current page after a recorder failure."""
        if self.failure_screenshot_path:
            return self.failure_screenshot_path
        if page is None:
            return None
        try:
            page = self._latest_zoom_page(page)
            if page.is_closed():
                return None
            target_dir = (
                self.output_path.parent
                if self.output_path
                else RECORDINGS_DIR
            )
            target_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = target_dir / f"failure_{timestamp}.png"
            await page.screenshot(
                path=str(path),
                full_page=False,
                timeout=10_000,
            )
            self.failure_screenshot_path = path
            logger.error("Failure screenshot saved: %s", path)
            return path
        except Exception as exc:
            logger.warning(
                "Could not save failure screenshot: %s",
                exc,
            )
            return None

    async def _debug_after_operation(
        self,
        page: Page,
        label: str,
    ) -> None:
        if not self.debug:
            return
        try:
            await page.wait_for_load_state(
                "domcontentloaded",
                timeout=5_000,
            )
        except Exception:
            pass
        await asyncio.sleep(0.5)
        await self._screenshot(page, label)

    def _latest_zoom_page(self, page: Page) -> Page:
        """Follow Zoom when its browser-join action opens a new tab."""
        try:
            pages = page.context.pages
            for candidate in reversed(pages):
                if candidate.is_closed():
                    continue
                candidate_host = (
                    urlparse(candidate.url).hostname or ""
                ).lower()
                if (
                    candidate is page
                    or candidate_host == "zoom.us"
                    or candidate_host.endswith(".zoom.us")
                    or candidate_host == "zoom.com"
                    or candidate_host.endswith(".zoom.com")
                ):
                    return candidate
        except Exception:
            pass
        return page

    async def _dismiss_notifications(self, page: Page) -> None:
        try:
            await page.evaluate("""
                document.querySelectorAll(
                    '[class*="notification"] button, [class*="banner"] button, [class*="alert"] button'
                ).forEach(btn => {
                    const txt = (btn.textContent || btn.getAttribute('aria-label') || '');
                    if (txt.includes('×') || txt.includes('✕') || txt.toLowerCase().includes('close') || txt === 'x') {
                        btn.click();
                    }
                });
            """)
        except Exception:
            pass
        try:
            close_btns = page.locator(
                '[class*="notification"] button, [class*="banner"] button'
            )
            count = await close_btns.count()
            for i in range(count):
                try:
                    btn = close_btns.nth(i)
                    if await btn.is_visible():
                        await btn.click(timeout=1_000)
                except Exception:
                    pass
        except Exception:
            pass

    async def _dismiss_blocking_dialogs(self, page: Page) -> None:
        """Detect any blocking modal with an OK-type button, notify, and dismiss it."""
        if self._dialog_pending:
            return
        JS = """
            (() => {
                const OK_LABELS = ['ok', 'got it', 'i understand', 'accept', 'dismiss', 'continue', 'close'];

                // Zoom uses both <button> and [role="button"] divs/spans
                function clickables(root) {
                    return [...root.querySelectorAll('button, [role="button"]')];
                }

                // Pass 1: modal/dialog containers (including Zoom-specific classes)
                const containers = document.querySelectorAll(
                    '[role="dialog"], [role="alertdialog"], '
                    + '[class*="modal"], [class*="dialog"], [class*="overlay"], [class*="popup"], '
                    + '[class*="zm-modal"], [class*="consent"], [class*="recording-notice"], '
                    + '[class*="notify"], [class*="notice"]'
                );
                for (const el of containers) {
                    if (el.offsetParent === null) continue;
                    for (const btn of clickables(el)) {
                        const txt = (btn.textContent || btn.getAttribute('aria-label') || '')
                                    .trim().toLowerCase();
                        if (OK_LABELS.includes(txt) && btn.offsetParent !== null) {
                            const text = el.innerText.trim();
                            btn.click();
                            return text;
                        }
                    }
                }

                // Pass 2: <button> elements only — must be exactly "ok" to avoid over-matching
                for (const btn of document.querySelectorAll('button')) {
                    const txt = (btn.textContent || btn.getAttribute('aria-label') || '')
                                .trim().toLowerCase();
                    if (txt === 'ok' && btn.offsetParent !== null) {
                        const container = btn.closest('[class]');
                        const text = (container?.innerText || btn.parentElement?.innerText || '').trim();
                        if (!text) continue;
                        btn.click();
                        return text;
                    }
                }

                return null;
            })()
        """
        try:
            self._dialog_pending = True
            dialog_text = await page.evaluate(JS)
            if dialog_text:
                logger.info("Dismissed blocking dialog: %s", dialog_text[:80])
                if self.on_dialog:
                    try:
                        await self.on_dialog(dialog_text)
                    except Exception:
                        logger.exception("on_dialog callback failed")
        except Exception as e:
            logger.warning("_dismiss_blocking_dialogs failed: %s", e)
        finally:
            self._dialog_pending = False

    async def _wait_for_audio(self) -> None:
        """Hold until audio is detected on the virtual sink, then return.

        Uses *parec* (PulseAudio record) to sample the virtual monitor source
        in 250 ms chunks.  Computes RMS of each chunk and returns as soon as
        the level exceeds AUDIO_RMS_THRESHOLD.

        Falls back to immediate return on:
          • AUDIO_WAIT_TIMEOUT == 0 (feature disabled)
          • parec binary not found
          • parec exits early (e.g. sink not ready)
          • _stop_event set (the web task was stopped before recording began)
        """
        if AUDIO_WAIT_TIMEOUT <= 0:
            return

        chunk_bytes = int(_AUDIO_SAMPLE_RATE * 2 * _AUDIO_CHUNK_SECS)  # 1 ch, s16le

        try:
            proc = await asyncio.create_subprocess_exec(
                "parec",
                f"--device={self.sink}",
                "--format=s16le",
                f"--rate={_AUDIO_SAMPLE_RATE}",
                "--channels=1",
                "--latency-msec=100",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            logger.warning("parec not found — starting FFmpeg immediately (no audio wait)")
            return

        # Only notify "waiting" if silence persists beyond this many seconds.
        # Active meetings typically have audio within 3–5 s of joining.
        _NOTIFY_GRACE_SECS = 5.0

        start = time.monotonic()
        notified_waiting = False
        logger.info(
            "Waiting for audio on %s (threshold=%d RMS, no timeout)",
            self.sink, AUDIO_RMS_THRESHOLD,
        )

        try:
            while not self._stop_event.is_set():
                # parec exited early (e.g. sink not ready yet)
                if proc.returncode is not None:
                    logger.warning(
                        "parec exited (code %d) — starting FFmpeg immediately", proc.returncode
                    )
                    return

                try:
                    data = await asyncio.wait_for(
                        proc.stdout.read(chunk_bytes), timeout=1.0
                    )
                except asyncio.TimeoutError:
                    pass
                else:
                    if not data:
                        logger.warning("parec EOF — starting FFmpeg immediately")
                        return

                    n = len(data) // 2
                    if n > 0:
                        samples = struct.unpack(f"{n}h", data[: n * 2])
                        rms = (sum(s * s for s in samples) / n) ** 0.5

                        if rms > AUDIO_RMS_THRESHOLD:
                            elapsed = time.monotonic() - start
                            logger.info(
                                "Audio detected — RMS=%.1f > threshold=%d at %.1fs elapsed",
                                rms, AUDIO_RMS_THRESHOLD, elapsed,
                            )
                            if notified_waiting and self.on_waiting:
                                await self.on_waiting("▶️ Audio detected — starting recording now!")
                            return

                # Send "waiting" notification only after grace period expires
                if not notified_waiting and (time.monotonic() - start) >= _NOTIFY_GRACE_SECS:
                    notified_waiting = True
                    if self.on_waiting:
                        await self.on_waiting(
                            "已进入会议，正在等待检测到会议音频；可在网页端停止任务"
                        )

        finally:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except (asyncio.TimeoutError, Exception):
                pass

    async def _join_google_meet(self, page: Page, url: str) -> None:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(3)
        await self._screenshot(page, "01_gmeet_initial")

        # Dismiss "Do you want people to see and hear you?" dialog
        for _ in range(8):
            try:
                if await page.locator('input[placeholder="Your name"]').is_visible():
                    break
            except Exception:
                pass
            try:
                btn = page.get_by_text("Continue without microphone and camera", exact=True)
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click()
                    logger.info("GMeet: dismissed camera/mic dialog")
                    await asyncio.sleep(2)
                    break
            except Exception:
                pass
            await asyncio.sleep(2)

        await self._screenshot(page, "02_gmeet_name")

        # Fill name
        name_filled = False
        for sel in ['input[placeholder="Your name"]', 'input[type="text"]']:
            try:
                el = page.locator(sel).first
                if await el.count() > 0 and await el.is_visible():
                    await el.clear()
                    await el.fill(self.guest_name)
                    name_filled = True
                    logger.info("GMeet: name filled via %s", sel)
                    break
            except Exception:
                continue
        if not name_filled:
            logger.warning("GMeet: name field not found")

        # Click "Ask to join" or "Join now"
        join_clicked = False
        for label in ("Ask to join", "Join now"):
            try:
                btn = page.get_by_text(label, exact=True)
                if await btn.count() > 0 and await btn.first.is_visible():
                    await btn.first.click(timeout=5_000)
                    join_clicked = True
                    logger.info("GMeet: clicked '%s'", label)
                    break
            except Exception:
                continue
        if not join_clicked:
            logger.warning("GMeet: join button not found")

        await asyncio.sleep(3)
        await self._screenshot(page, "03_gmeet_joining")

        page_text = (await page.evaluate("document.body.innerText")).lower()
        if "you can't join this video call" in page_text or "cannot join this video call" in page_text:
            raise RuntimeError(
                "Google Meet: unable to join this video call. "
                "The meeting may require a signed-in Google account."
            )
        if "meet.google.com" not in page.url:
            raise RuntimeError(
                f"Google Meet: join redirected to unexpected page ({page.url!r}). "
                "Meeting may be invalid, not started, or require a signed-in Google account."
            )

    async def _watch_google_meet(self, page: Page) -> None:
        ended_phrases = [
            "you left the meeting",
            "this call has ended",
            "host ended the meeting",
            "you've been removed",
            "you were removed",
            "meeting has ended",
            "call ended",
        ]
        while not self._stop_event.is_set():
            try:
                if self._ffmpeg and self._ffmpeg.poll() is not None:
                    logger.error("FFmpeg exited unexpectedly (code %d)", self._ffmpeg.returncode)
                    if self.on_error:
                        await self.on_error(f"FFmpeg stopped unexpectedly (code {self._ffmpeg.returncode})")
                    return
                if page.is_closed():
                    return
                text = (await page.evaluate("document.body.innerText")).lower()
                for phrase in ended_phrases:
                    if phrase in text:
                        logger.info("GMeet: ended — '%s'", phrase)
                        return
                if "meet.google.com" not in page.url:
                    logger.info("GMeet: left URL: %s", page.url)
                    return
            except Exception as e:
                logger.debug("GMeet watch error: %s", e)
            await self._dismiss_blocking_dialogs(page)
            await asyncio.sleep(3)

    async def _zoom_failure_message(self, page: Page) -> Optional[str]:
        if page.is_closed():
            return None

        current_url = page.url
        path = urlparse(current_url).path.lower()
        try:
            page_text = (await page.evaluate("document.body.innerText")).lower()
        except Exception:
            page_text = ""

        auth_paths = ("/signin", "/login", "/sso/")
        auth_phrases = (
            "sign in to join",
            "sign in to continue",
            "please sign in to join",
            "you must sign in to join",
            "only authenticated users can join",
            "this meeting is for authorized attendees only",
            "登录以加入",
            "请登录后加入",
            "需要登录才能加入",
            "仅限经过身份验证的用户",
            "只有授权的参会者",
        )
        if any(part in path for part in auth_paths) or any(
            phrase in page_text for phrase in auth_phrases
        ):
            return "Zoom 登录态无效或已过期，请重新导出并上传 Cookie"

        error_phrases = (
            "this meeting link is invalid",
            "meeting link is invalid",
            "invalid meeting",
            "meeting has ended",
            "meeting is expired",
            "unable to join this meeting",
            "此会议链接无效",
            "会议已结束",
            "会议已过期",
            "无法加入此会议",
        )
        for phrase in error_phrases:
            if phrase in page_text:
                return f"Zoom 入会失败：{phrase}"
        return None

    async def _click_zoom_named_control(
        self,
        page: Page,
        labels: tuple[str, ...],
        *,
        roles: tuple[str, ...] = ("button", "link"),
    ) -> Optional[str]:
        for role in roles:
            for label in labels:
                try:
                    control = page.get_by_role(role, name=label, exact=True)
                    count = await control.count()
                    if count > 0 and await control.first.is_visible():
                        await control.first.click(timeout=5_000)
                        return label
                except Exception:
                    continue
        return None

    async def _zoom_ready(self, page: Page, page_text: str) -> bool:
        ready_phrases = (
            "join audio by computer",
            "please wait for the host to start",
            "waiting for the host to start",
            "the webinar will begin soon",
            "the host will let you in soon",
            "加入计算机音频",
            "使用计算机音频",
            "请等待主持人开始",
            "正在等待主持人",
            "网络研讨会即将开始",
            "主持人很快会允许您加入",
        )
        if any(phrase in page_text for phrase in ready_phrases):
            return True

        ready_selectors = (
            "#wc-container-left",
            "#wc-footer",
            "#meeting-app",
            ".meeting-app",
            '[class*="meeting-client"]',
            '[class*="waiting-room"]',
        )
        for selector in ready_selectors:
            try:
                element = page.locator(selector).first
                if await element.count() > 0 and await element.is_visible():
                    return True
            except Exception:
                continue
        return False

    async def _join_meeting(self, page: Page, web_url: str) -> Page:
        try:
            await page.goto(web_url, wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            await self._save_failure_screenshot(page)
            raise
        await asyncio.sleep(2)
        await self._screenshot(page, "after_initial_page_load")

        deadline = time.monotonic() + 60
        launch_clicked = (
            "/wc/" in urlparse(page.url).path.lower()
        )
        form_submitted = False

        passcode_selectors = (
            'input[placeholder="Meeting Passcode"]',
            'input[placeholder="Passcode"]',
            'input[placeholder="passcode" i]',
            'input[type="password"]',
        )
        name_selectors = (
            'input[placeholder="Your Name"]',
            'input[placeholder="your name"]',
            'input[placeholder="您的姓名"]',
            "input#inputname",
            'input[data-testid*="name"]',
        )

        while time.monotonic() < deadline and not self._stop_event.is_set():
            latest_page = self._latest_zoom_page(page)
            if latest_page is not page:
                page = latest_page
                logger.info(
                    "Switched to new Zoom browser tab: %s",
                    page.url,
                )
                try:
                    await page.wait_for_load_state(
                        "domcontentloaded",
                        timeout=10_000,
                    )
                except Exception:
                    pass
                await self._screenshot(
                    page,
                    "after_new_zoom_tab_load",
                )

            failure = await self._zoom_failure_message(page)
            if failure:
                await self._save_failure_screenshot(page)
                raise RuntimeError(failure)

            try:
                page_text = (await page.evaluate("document.body.innerText")).lower()
            except Exception:
                page_text = ""

            if not launch_clicked:
                await self._screenshot(
                    page,
                    "before_browser_join_click",
                )
                label = await self._click_zoom_named_control(
                    page,
                    ("Join from Your Browser", "通过浏览器加入"),
                )
                if label:
                    launch_clicked = True
                    logger.info("Zoom browser launch control clicked: %s", label)
                    await asyncio.sleep(3)
                    latest_page = self._latest_zoom_page(page)
                    if latest_page is not page:
                        page = latest_page
                        logger.info(
                            "Browser join opened a new Zoom tab: %s",
                            page.url,
                        )
                    await self._debug_after_operation(
                        page,
                        "after_browser_join_click",
                    )
                    if "/wc/" not in urlparse(page.url).path.lower():
                        fallback_url = build_zoom_web_client_url(web_url)
                        logger.info(
                            "Browser join stayed on launch page; opening Web Client directly: %s",
                            fallback_url,
                        )
                        await self._screenshot(
                            page,
                            "before_direct_web_client_navigation",
                        )
                        await page.goto(
                            fallback_url,
                            wait_until="domcontentloaded",
                            timeout=30_000,
                        )
                        await self._debug_after_operation(
                            page,
                            "after_direct_web_client_load",
                        )
                    continue

            prejoin_visible = False
            if not form_submitted:
                if self.meeting_password:
                    for selector in passcode_selectors:
                        try:
                            field = page.locator(selector).first
                            if await field.count() > 0 and await field.is_visible():
                                await self._screenshot(
                                    page,
                                    "before_passcode_fill",
                                )
                                await field.fill(self.meeting_password)
                                await self._debug_after_operation(
                                    page,
                                    "after_passcode_fill",
                                )
                                prejoin_visible = True
                                logger.info("Zoom passcode field filled")
                                break
                        except Exception:
                            continue

                for selector in name_selectors:
                    try:
                        field = page.locator(selector).first
                        if await field.count() > 0 and await field.is_visible():
                            await self._screenshot(
                                page,
                                "before_display_name_fill",
                            )
                            await field.fill(self.guest_name)
                            await self._debug_after_operation(
                                page,
                                "after_display_name_fill",
                            )
                            prejoin_visible = True
                            logger.info("Zoom display-name field filled")
                            break
                    except Exception:
                        continue

                if prejoin_visible:
                    for label in ("Mute", "Stop Video"):
                        try:
                            control = page.get_by_text(label, exact=True)
                            if await control.count() > 0 and await control.first.is_visible():
                                await self._screenshot(
                                    page,
                                    f"before_{label.lower().replace(' ', '_')}_click",
                                )
                                await control.first.click(timeout=2_000)
                                await self._debug_after_operation(
                                    page,
                                    f"after_{label.lower().replace(' ', '_')}_click",
                                )
                        except Exception:
                            pass

                    await self._screenshot(
                        page,
                        "before_prejoin_submit",
                    )
                    join_label = await self._click_zoom_named_control(
                        page,
                        ("Join", "Join Meeting", "加入", "加入会议"),
                        roles=("button",),
                    )
                    if not join_label:
                        for selector in (
                            "button.preview-join-button",
                            'button[data-testid*="join"]',
                            'button[type="submit"]',
                            'input[type="submit"]',
                        ):
                            try:
                                control = page.locator(selector).first
                                if await control.count() > 0 and await control.is_visible():
                                    await control.click(timeout=5_000)
                                    join_label = selector
                                    break
                            except Exception:
                                continue
                    if join_label:
                        form_submitted = True
                        logger.info("Zoom pre-join submitted: %s", join_label)
                        await asyncio.sleep(2)
                        await self._debug_after_operation(
                            page,
                            "after_prejoin_submit_load",
                        )
                        continue

            if await self._zoom_ready(page, page_text):
                logger.info("Zoom web client ready: %s", page.url)
                break

            # Authenticated registrants can enter the SPA directly without a
            # name form. Once the /wc client is stable and no join form remains,
            # let the audio/meeting guard perform the next-stage verification.
            if (
                "/wc/" in urlparse(page.url).path.lower()
                and not prejoin_visible
                and (deadline - time.monotonic()) < 52
            ):
                logger.info("Zoom web client loaded: %s", page.url)
                break

            await asyncio.sleep(1)
        else:
            if self._stop_event.is_set():
                return page
            page = self._latest_zoom_page(page)
            try:
                title = (await page.title()).strip()
            except Exception:
                title = "未知页面"
            await self._save_failure_screenshot(page)
            raise RuntimeError(
                "Zoom 网页客户端在 60 秒内未能进入会议"
                f"（页面：{title or '无标题'}；URL：{page.url}）"
            )

        try:
            await self._screenshot(
                page,
                "before_computer_audio_click",
            )
            audio_label = await self._click_zoom_named_control(
                page,
                ("Join Audio by Computer", "使用计算机音频加入", "加入计算机音频"),
                roles=("button",),
            )
            if audio_label:
                logger.info("Zoom computer audio joined")
                await self._debug_after_operation(
                    page,
                    "after_computer_audio_click",
                )
        except Exception:
            pass

        await asyncio.sleep(2)
        await self._screenshot(
            page,
            "before_notification_cleanup",
        )
        await self._dismiss_notifications(page)
        await asyncio.sleep(1)
        await self._dismiss_notifications(page)
        await self._debug_after_operation(
            page,
            "after_notification_cleanup",
        )
        await self._screenshot(page, "meeting_ready")
        return page

    async def _zoom_meeting_end_reason(self, page: Page) -> Optional[str]:
        """Return a visible Zoom end-state phrase from the page or its frames."""
        frames = list(getattr(page, "frames", ()) or ())
        sources = frames or [page]
        for source in sources:
            try:
                text = await source.evaluate(
                    "document.body ? document.body.innerText : ''"
                )
            except Exception:
                continue
            normalized = str(text or "").casefold()
            for phrase in ZOOM_MEETING_END_PHRASES:
                if phrase.casefold() in normalized:
                    return phrase
        return None

    async def _notify_manual_end(self, reason: str) -> None:
        if self._meeting_end_detected:
            return
        self._meeting_end_detected = True
        logger.info(
            "Meeting end detected but automatic stop is disabled: '%s'",
            reason,
        )
        if self.on_meeting_ended:
            try:
                await self.on_meeting_ended(reason)
            except Exception:
                logger.exception("on_meeting_ended callback failed")

    async def _watch_meeting(self, page: Page) -> None:
        while not self._stop_event.is_set():
            try:
                # FFmpeg health check — if process exited, encoding stopped
                if self._ffmpeg and self._ffmpeg.poll() is not None:
                    logger.error("FFmpeg exited unexpectedly (code %d)", self._ffmpeg.returncode)
                    try:
                        if self.on_error:
                            await self.on_error(f"FFmpeg stopped unexpectedly (code {self._ffmpeg.returncode})")
                    except Exception:
                        logger.exception("on_error callback failed after FFmpeg exit")
                    return

                if page.is_closed():
                    logger.info("Page closed — stopping")
                    return
                end_reason = await self._zoom_meeting_end_reason(page)
                if end_reason:
                    if self.auto_stop_on_end:
                        logger.info("Meeting ended detected: '%s'", end_reason)
                        return
                    await self._notify_manual_end(end_reason)

                if not self._meeting_end_detected:
                    failure = await self._zoom_failure_message(page)
                    if failure:
                        self._session_errored = True
                        logger.warning("Zoom meeting failed after join: %s", failure)
                        if self.on_error:
                            await self.on_error(failure)
                        return
                if "zoom.us/wc" not in page.url:
                    if self.auto_stop_on_end:
                        logger.info("Left meeting URL: %s", page.url)
                        return
                    await self._notify_manual_end(
                        "页面已离开 Zoom Web Client"
                    )
            except Exception as e:
                logger.debug("Watch loop iteration error (will retry): %s", e)
            if not self._meeting_end_detected:
                await self._dismiss_blocking_dialogs(page)
            if self._stop_event.is_set():
                break
            await asyncio.sleep(3)

    def _build_vf(self, chrome_height: int) -> Optional[str]:
        """Build -vf filter string.

        Display is 1920×1200. Browser chrome sits at the top (chrome_height px).
        Crop away the chrome rows; output width stays 1920, height is whatever
        remains (rounded down to even for H.264 — typically ~1080–1200px).
        """
        crop_y = max(0, chrome_height)
        out_h = 1200 - crop_y
        out_h -= out_h % 2  # H.264 requires even dimensions
        if out_h <= 0:
            crop_y = 0
            out_h = 1200
        logger.info("Crop filter: 1920x%d at y=%d (chrome=%dpx)", out_h, crop_y, chrome_height)
        return f"crop=1920:{out_h}:0:{crop_y}" if crop_y > 0 else None

    def _start_ffmpeg(self, output: str, chrome_height: int = 0) -> subprocess.Popen:
        cmd = [
            "ffmpeg", "-y",
            "-loglevel", "warning", "-nostats",
            "-f", "x11grab", "-r", "24", "-s", "1920x1200", "-i", self.display,
            "-f", "pulse", "-i", self.sink,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-g", "48",
            "-pix_fmt", "yuv420p",
        ]
        vf = self._build_vf(chrome_height)
        if vf:
            cmd += ["-vf", vf]
        cmd += ["-c:a", "aac", "-b:a", "128k"]
        if self.recording_format == "mkv":
            cmd += [
                "-f", "matroska",
                "-cluster_time_limit", "2000",
                "-flush_packets", "1",
            ]
        else:
            cmd += [
                "-f", "mp4",
                "-movflags",
                "+frag_keyframe+empty_moov+default_base_moof",
            ]
        cmd.append(output)
        log_path = Path(output).parent / ".ffmpeg.log"
        self._ffmpeg_log = open(log_path, "w", encoding="utf-8")
        logger.info("FFmpeg log → %s", log_path)
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=self._ffmpeg_log,
            stderr=self._ffmpeg_log,
        )

    def _stop_ffmpeg(self) -> None:
        if not self._ffmpeg:
            return
        if self._ffmpeg.poll() is None:
            try:
                self._ffmpeg.stdin.write(b"q")
                self._ffmpeg.stdin.flush()
                self._ffmpeg.wait(timeout=15)
            except (subprocess.TimeoutExpired, BrokenPipeError, OSError):
                self._ffmpeg.kill()
        self._ffmpeg = None
        if self._ffmpeg_log:
            try:
                self._ffmpeg_log.close()
            except Exception:
                pass
            self._ffmpeg_log = None
        logger.info("FFmpeg stopped")
