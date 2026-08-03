import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

try:
    import randomname  # noqa: F401
except ModuleNotFoundError:
    randomname_stub = types.ModuleType("randomname")
    randomname_stub.get_name = lambda: "test-recording"
    sys.modules["randomname"] = randomname_stub

try:
    from playwright import async_api as _playwright_async_api  # noqa: F401
except ModuleNotFoundError:
    playwright_stub = types.ModuleType("playwright")
    async_api_stub = types.ModuleType("playwright.async_api")
    async_api_stub.async_playwright = lambda: None
    async_api_stub.Page = object
    playwright_stub.async_api = async_api_stub
    sys.modules["playwright"] = playwright_stub
    sys.modules["playwright.async_api"] = async_api_stub

import recorder as recorder_module  # noqa: E402


class TextPage:
    def __init__(self, url, text):
        self.url = url
        self.text = text

    def is_closed(self):
        return False

    async def evaluate(self, _expression):
        return self.text


class FramedTextPage(TextPage):
    def __init__(self, url, text, frame_texts):
        super().__init__(url, text)
        self.frames = [TextPage(url, value) for value in frame_texts]


class NamedControl:
    def __init__(self, exists, events, label):
        self.exists = exists
        self.events = events
        self.label = label

    @property
    def first(self):
        return self

    async def count(self):
        return 1 if self.exists else 0

    async def is_visible(self):
        return self.exists

    async def click(self, timeout=None):
        self.events.append(("click", self.label, timeout))


class NamedControlPage:
    def __init__(self, existing_label):
        self.existing_label = existing_label
        self.events = []

    def get_by_role(self, role, name, exact):
        return NamedControl(
            role == "button" and name == self.existing_label and exact,
            self.events,
            name,
        )


class ScreenshotContext:
    def __init__(self):
        self.pages = []


class ScreenshotPage:
    def __init__(self, url, context):
        self.url = url
        self.context = context

    def is_closed(self):
        return False

    async def screenshot(self, path, full_page, timeout):
        Path(path).write_bytes(b"png")


class FakeContext:
    def __init__(self, events):
        self.events = events

    async def add_cookies(self, cookies):
        self.events.append(("add_cookies", cookies))

    async def new_page(self):
        self.events.append(("new_page",))
        return object()


class FakeBrowser:
    def __init__(self, events):
        self.events = events

    async def new_context(self, **kwargs):
        self.events.append(("new_context", kwargs))
        return FakeContext(self.events)

    async def close(self):
        self.events.append(("browser_close",))


class FakeChromium:
    def __init__(self, events):
        self.events = events

    async def launch(self, **kwargs):
        self.events.append(("launch", kwargs))
        return FakeBrowser(self.events)


class FakePlaywright:
    def __init__(self, events):
        self.chromium = FakeChromium(events)


class FakePlaywrightManager:
    def __init__(self, events):
        self.events = events

    async def __aenter__(self):
        return FakePlaywright(self.events)

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class RecorderZoomTests(unittest.IsolatedAsyncioTestCase):
    async def test_recording_format_validation(self):
        with self.assertRaisesRegex(ValueError, "mkv 或 mp4"):
            recorder_module.ZoomRecorder(
                recording_format="avi"
            )

    async def test_ffmpeg_muxer_matches_selected_format(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            for recording_format in ("mkv", "mp4"):
                with self.subTest(format=recording_format):
                    recorder = recorder_module.ZoomRecorder(
                        recording_format=recording_format
                    )
                    output = str(
                        Path(temp_dir)
                        / f"meeting.{recording_format}"
                    )
                    process = types.SimpleNamespace()
                    with patch.object(
                        recorder_module.subprocess,
                        "Popen",
                        return_value=process,
                    ) as popen:
                        returned = recorder._start_ffmpeg(output)
                    recorder._ffmpeg_log.close()
                    recorder._ffmpeg_log = None

                    command = popen.call_args.args[0]
                    self.assertIs(returned, process)
                    if recording_format == "mkv":
                        self.assertIn("matroska", command)
                        self.assertIn(
                            "-cluster_time_limit",
                            command,
                        )
                    else:
                        self.assertIn("mp4", command)
                        self.assertIn(
                            "+frag_keyframe+empty_moov+default_base_moof",
                            command,
                        )

    async def test_web_client_fallback_preserves_vanity_host_and_tokens(self):
        invitation = (
            "https://example.zoom.us/w/98765432100"
            "?tk=keep-this-token&pwd=keep-this-password#success"
        )
        self.assertEqual(
            recorder_module.build_zoom_web_client_url(invitation),
            (
                "https://example.zoom.us/wc/98765432100/join"
                "?tk=keep-this-token&pwd=keep-this-password"
            ),
        )

    async def test_login_page_returns_cookie_refresh_message(self):
        recorder = recorder_module.ZoomRecorder()
        message = await recorder._zoom_failure_message(
            TextPage(
                "https://zoom.us/signin?from=meeting",
                "Sign in to join",
            )
        )
        self.assertIn("重新导出并上传 Cookie", message)

    async def test_zoom_end_prompt_is_detected_inside_frame(self):
        recorder = recorder_module.ZoomRecorder()
        reason = await recorder._zoom_meeting_end_reason(
            FramedTextPage(
                "https://example.zoom.us/wc/123456789/join",
                "Zoom meeting",
                ("会议已由主持人结束",),
            )
        )
        self.assertEqual("会议已由主持人结束", reason)

    async def test_zoom_end_prompt_stops_when_auto_stop_is_enabled(self):
        recorder = recorder_module.ZoomRecorder(auto_stop_on_end=True)
        await recorder._watch_meeting(
            TextPage(
                "https://example.zoom.us/wc/123456789/join",
                "The host has ended the meeting",
            )
        )
        self.assertFalse(recorder._stop_event.is_set())
        self.assertFalse(recorder._meeting_end_detected)

    async def test_zoom_end_prompt_waits_for_manual_stop_when_disabled(self):
        reasons = []
        recorder = None

        async def on_meeting_ended(reason):
            reasons.append(reason)
            recorder._stop_event.set()

        recorder = recorder_module.ZoomRecorder(
            auto_stop_on_end=False,
            on_meeting_ended=on_meeting_ended,
        )
        await recorder._watch_meeting(
            TextPage(
                "https://example.zoom.us/wc/123456789/join",
                "主持人已结束会议",
            )
        )
        self.assertEqual(["主持人已结束会议"], reasons)
        self.assertTrue(recorder._meeting_end_detected)

    async def test_chinese_browser_join_button_is_clicked(self):
        recorder = recorder_module.ZoomRecorder()
        page = NamedControlPage("通过浏览器加入")
        label = await recorder._click_zoom_named_control(
            page,
            ("Join from Your Browser", "通过浏览器加入"),
        )
        self.assertEqual(label, "通过浏览器加入")
        self.assertEqual(page.events[0][0:2], ("click", "通过浏览器加入"))

    async def test_cookies_are_added_before_direct_web_client_navigation(self):
        events = []
        cookies = [{
            "name": "session",
            "value": "secret",
            "domain": ".zoom.us",
            "path": "/",
        }]
        invitation = (
            "https://example.zoom.us/w/98765432100"
            "?tk=keep-this-token&pwd=keep-this-password"
        )

        recorder = recorder_module.ZoomRecorder(
            recording_prefix="test"
        )

        async def fake_join(_page, url):
            events.append(("join", url))

        async def stop_during_audio_wait():
            recorder._session_errored = True

        recorder._join_meeting = fake_join
        recorder._wait_for_audio = stop_during_audio_wait

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(
                    recorder_module,
                    "RECORDINGS_DIR",
                    Path(temp_dir),
                ),
                patch.object(
                    recorder_module,
                    "load_zoom_cookies",
                    return_value=cookies,
                ),
                patch.object(
                    recorder_module,
                    "async_playwright",
                    side_effect=lambda: FakePlaywrightManager(events),
                ),
            ):
                await recorder.record(invitation)

        event_names = [event[0] for event in events]
        self.assertLess(
            event_names.index("add_cookies"),
            event_names.index("new_page"),
        )
        self.assertEqual(
            next(event[1] for event in events if event[0] == "join"),
            (
                "https://example.zoom.us/wc/98765432100/join"
                "?tk=keep-this-token&pwd=keep-this-password"
            ),
        )
        self.assertEqual(recorder.output_path.suffix, ".mkv")

    async def test_failure_screenshot_uses_latest_zoom_tab(self):
        recorder = recorder_module.ZoomRecorder()
        context = ScreenshotContext()
        original = ScreenshotPage(
            "https://example.zoom.us/j/123456789",
            context,
        )
        web_client = ScreenshotPage(
            "https://example.zoom.us/wc/123456789/join",
            context,
        )
        context.pages = [original, web_client]

        with tempfile.TemporaryDirectory() as temp_dir:
            recorder.output_path = Path(temp_dir) / "meeting.mp4"
            screenshot = await recorder._save_failure_screenshot(
                original
            )
            self.assertIsNotNone(screenshot)
            self.assertTrue(screenshot.is_file())
            self.assertTrue(screenshot.name.startswith("failure_"))
            self.assertIs(
                recorder._latest_zoom_page(original),
                web_client,
            )

    async def test_live_screenshot_returns_png_from_xvfb(self):
        recorder = recorder_module.ZoomRecorder(
            display=":123"
        )
        recorder.is_recording = True
        png = b"\x89PNG\r\n\x1a\nframe"
        result = types.SimpleNamespace(
            returncode=0,
            stdout=png,
            stderr=b"",
        )

        with patch.object(
            recorder_module.subprocess,
            "run",
            return_value=result,
        ) as run:
            captured = await recorder.capture_live_screenshot()

        self.assertEqual(captured, png)
        self.assertIn(":123", run.call_args.args[0])

    async def test_debug_screenshots_are_ordered_in_recording_folder(self):
        recorder = recorder_module.ZoomRecorder(debug=True)
        context = ScreenshotContext()
        page = ScreenshotPage(
            "https://example.zoom.us/j/123456789",
            context,
        )
        context.pages = [page]

        with tempfile.TemporaryDirectory() as temp_dir:
            recorder.output_path = Path(temp_dir) / "meeting.mp4"
            await recorder._screenshot(page, "after load")
            await recorder._screenshot(page, "before click")

            debug_dir = Path(temp_dir) / "debug"
            self.assertEqual(
                [path.name for path in sorted(debug_dir.glob("*.png"))],
                [
                    "001_after_load.png",
                    "002_before_click.png",
                ],
            )


if __name__ == "__main__":
    unittest.main()
