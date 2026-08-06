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


class LoginLocator:
    def __init__(self, page, kind, exists):
        self.page = page
        self.kind = kind
        self.exists = exists

    @property
    def first(self):
        return self

    async def count(self):
        return 1 if self.exists else 0

    def nth(self, _index):
        return self

    async def is_visible(self):
        return self.exists

    async def fill(self, value):
        self.page.events.append(("fill", self.kind, value))

    async def click(self, timeout=None):
        self.page.events.append(("click", self.kind, timeout))
        if self.kind == "login-launch":
            self.page.state = "account"
            self.page.url = "https://app.zoom.us/signin?from=pwa#/login"
        elif self.kind == "next":
            self.page.state = "password"
        elif self.kind == "submit":
            if self.page.mfa:
                self.page.state = "mfa"
            else:
                self.page.state = "signed-in"
                self.page.url = "https://app.zoom.us/wc/home"


class LoginPage:
    def __init__(self, *, signed_in=False, mfa=False):
        self.state = "signed-in" if signed_in else "landing"
        self.url = "https://app.zoom.us/wc/home" if signed_in else "https://app.zoom.us/wc"
        self.mfa = mfa
        self.events = []

    async def goto(self, url, wait_until, timeout):
        self.events.append(("goto", url, wait_until, timeout))

    def locator(self, selector):
        if "account-ipt" in selector or "input#email" in selector or "name=\"account\"" in selector:
            return LoginLocator(self, "account", self.state == "account")
        if "password-ipt" in selector or "input#password" in selector or "name=\"password\"" in selector:
            return LoginLocator(self, "password", self.state == "password")
        if "account-next-btn" in selector or "signin_btn_next" in selector:
            return LoginLocator(self, "next", self.state == "account")
        if "signin-btn" in selector or "js_btn_login" in selector:
            return LoginLocator(self, "submit", self.state == "password")
        return LoginLocator(self, "missing", False)

    def get_by_role(self, role, name, exact):
        exists = (
            self.state == "landing"
            and role == "button"
            and name == "登录"
            and exact
        )
        return LoginLocator(self, "login-launch", exists)

    async def evaluate(self, _expression):
        return "请输入验证码" if self.state == "mfa" else ""


class RecaptchaFooterLoginPage(LoginPage):
    async def evaluate(self, _expression):
        return (
            "Zoom is protected by reCAPTCHA and the Google Privacy Policy "
            "and Terms of Service apply."
        )


class RecorderZoomTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_meeting_context_saves_refreshed_cookies(self):
        class Context:
            async def cookies(self):
                return [{
                    "name": "session",
                    "value": "renewed",
                    "domain": ".zoom.us",
                }]

        recorder = recorder_module.ZoomRecorder()
        with patch.object(
            recorder_module,
            "save_zoom_cookies_if_unchanged",
            return_value=({"cookie_count": 1}, "new-revision"),
        ) as save:
            saved = await recorder._persist_zoom_context_cookies(
                Context(),
                "test",
            )

        self.assertTrue(saved)
        self.assertEqual(save.call_count, 1)
        self.assertEqual(save.call_args.args[0][0]["domain"], ".zoom.us")

    async def test_zoom_auth_strategy_matrix(self):
        credentials = {
            "account": "demo@example.invalid",
            "password": "test-password",
        }
        cases = (
            ([], None, "anonymous", False),
            ([{"name": "session"}], None, "cookies", False),
            ([], credentials, "credentials", True),
            (
                [{"name": "session"}],
                credentials,
                "cookies_then_credentials",
                True,
            ),
        )

        for cookies, saved_credentials, expected, expects_preflight in cases:
            with self.subTest(strategy=expected):
                recorder = recorder_module.ZoomRecorder()
                preflight_calls = []

                async def preflight(
                    page,
                    supplied_credentials,
                    **options,
                ):
                    preflight_calls.append(
                        (page, supplied_credentials, options)
                    )

                recorder._ensure_zoom_signed_in = preflight
                page = object()
                strategy = await recorder._prepare_zoom_auth(
                    page,
                    cookies,
                    saved_credentials,
                )

                self.assertEqual(expected, strategy)
                self.assertEqual(expects_preflight, bool(preflight_calls))
                if expected == "credentials":
                    self.assertFalse(
                        preflight_calls[0][2]["allow_existing_session"]
                    )
                elif expected == "cookies_then_credentials":
                    self.assertTrue(
                        preflight_calls[0][2]["allow_existing_session"]
                    )

    async def test_existing_cookie_session_skips_credential_fill(self):
        recorder = recorder_module.ZoomRecorder()
        page = LoginPage(signed_in=True)
        with patch.object(recorder_module.asyncio, "sleep", return_value=None):
            await recorder._ensure_zoom_signed_in(
                page,
                {"account": "demo@example.invalid", "password": "test-password"},
            )

        self.assertEqual(page.events[0][0], "goto")
        self.assertFalse(any(event[0] == "fill" for event in page.events))

    async def test_direct_login_runs_only_after_logged_out_page_is_detected(self):
        recorder = recorder_module.ZoomRecorder()
        page = LoginPage()
        credentials = {
            "account": "demo@example.invalid",
            "password": "test-password",
        }
        with patch.object(recorder_module.asyncio, "sleep", return_value=None):
            await recorder._ensure_zoom_signed_in(page, credentials)

        fills = [event for event in page.events if event[0] == "fill"]
        self.assertEqual(
            fills,
            [
                ("fill", "account", credentials["account"]),
                ("fill", "password", credentials["password"]),
            ],
        )
        self.assertEqual(page.state, "signed-in")
        self.assertFalse(recorder._sensitive_login_page)

    async def test_credentials_only_never_assume_an_existing_session(self):
        recorder = recorder_module.ZoomRecorder()
        page = LoginPage(signed_in=True)
        with (
            patch.object(recorder_module, "ZOOM_LOGIN_TIMEOUT", 0),
            patch.object(recorder_module.asyncio, "sleep", return_value=None),
            patch.object(
                recorder,
                "_save_failure_screenshot",
                return_value=None,
            ) as capture,
        ):
            with self.assertRaisesRegex(RuntimeError, "不会在未确认登录时继续入会"):
                await recorder._ensure_zoom_signed_in(
                    page,
                    {
                        "account": "demo@example.invalid",
                        "password": "test-password",
                    },
                    allow_existing_session=False,
                )
        capture.assert_awaited_once_with(page)

    async def test_signin_form_gets_fresh_timeout_after_slow_wc_load(self):
        recorder = recorder_module.ZoomRecorder()
        page = LoginPage()
        clock = [0.0]
        original_goto = page.goto

        async def slow_goto(*args, **kwargs):
            await original_goto(*args, **kwargs)
            clock[0] = 100.0

        page.goto = slow_goto
        with (
            patch.object(recorder_module, "ZOOM_LOGIN_TIMEOUT", 15),
            patch.object(
                recorder_module.time,
                "monotonic",
                side_effect=lambda: clock[0],
            ),
            patch.object(recorder_module.asyncio, "sleep", return_value=None),
        ):
            await recorder._ensure_zoom_signed_in(
                page,
                {
                    "account": "demo@example.invalid",
                    "password": "test-password",
                },
                allow_existing_session=False,
            )

        self.assertEqual("signed-in", page.state)

    async def test_account_login_finishes_before_ffmpeg_starts(self):
        events = []
        recorder = recorder_module.ZoomRecorder(
            recording_prefix="auth-order",
            debug=False,
        )

        async def signed_in(
            _page,
            _credentials,
            *,
            allow_existing_session,
        ):
            self.assertFalse(allow_existing_session)
            events.append(("account-login-complete",))

        async def joined(page, _url):
            events.append(("meeting-joined",))
            return page

        async def audio_ready():
            events.append(("audio-ready",))

        def ffmpeg_started(output, _chrome_height):
            Path(output).write_bytes(b"recording")
            events.append(("ffmpeg-started",))
            return object()

        async def watched(_page):
            events.append(("meeting-watched",))

        recorder._ensure_zoom_signed_in = signed_in
        recorder._join_meeting = joined
        recorder._wait_for_audio = audio_ready
        recorder._start_ffmpeg = ffmpeg_started
        recorder._watch_meeting = watched
        recorder._stop_ffmpeg = lambda: events.append(("ffmpeg-stopped",))

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(
                    recorder_module,
                    "RECORDINGS_DIR",
                    Path(temp_dir),
                ),
                patch.object(
                    recorder_module,
                    "load_zoom_cookies_snapshot",
                    return_value=([], None),
                ),
                patch.object(
                    recorder_module,
                    "load_zoom_credentials",
                    return_value={
                        "account": "demo@example.invalid",
                        "password": "test-password",
                    },
                ),
                patch.object(
                    recorder_module,
                    "async_playwright",
                    side_effect=lambda: FakePlaywrightManager(events),
                ),
            ):
                await recorder.record(
                    "https://example.zoom.us/j/12345678901"
                )

        event_names = [event[0] for event in events]
        self.assertLess(
            event_names.index("account-login-complete"),
            event_names.index("meeting-joined"),
        )
        self.assertLess(
            event_names.index("meeting-joined"),
            event_names.index("ffmpeg-started"),
        )
        self.assertLess(
            event_names.index("audio-ready"),
            event_names.index("ffmpeg-started"),
        )

    async def test_mfa_page_stops_after_one_login_attempt(self):
        recorder = recorder_module.ZoomRecorder()
        page = LoginPage(mfa=True)
        with (
            patch.object(recorder_module.asyncio, "sleep", return_value=None),
            patch.object(
                recorder,
                "_save_failure_screenshot",
                return_value=None,
            ) as capture,
        ):
            with self.assertRaisesRegex(RuntimeError, "验证码、MFA"):
                await recorder._ensure_zoom_signed_in(
                    page,
                    {"account": "demo@example.invalid", "password": "test-password"},
                )

        submits = [event for event in page.events if event[:2] == ("click", "submit")]
        self.assertEqual(len(submits), 1)
        self.assertTrue(recorder._sensitive_login_page)
        capture.assert_awaited_once_with(page)

    async def test_static_recaptcha_footer_does_not_trigger_mfa_error(self):
        recorder = recorder_module.ZoomRecorder()
        page = RecaptchaFooterLoginPage()
        with patch.object(recorder_module.asyncio, "sleep", return_value=None):
            await recorder._ensure_zoom_signed_in(
                page,
                {
                    "account": "demo@example.invalid",
                    "password": "test-password",
                },
                allow_existing_session=False,
            )

        self.assertEqual("signed-in", page.state)
        self.assertFalse(recorder._sensitive_login_page)

    async def test_recording_format_validation(self):
        with self.assertRaisesRegex(ValueError, "mkv 或 mp4"):
            recorder_module.ZoomRecorder(
                recording_format="avi"
            )

    async def test_attendance_only_joins_without_starting_ffmpeg(self):
        events = []

        async def on_started(filename):
            events.append(("started", filename))

        async def on_stopped(filename, duration, size, auto_ended):
            events.append(("stopped", filename, auto_ended))

        recorder = recorder_module.ZoomRecorder(
            recording_prefix="attendance",
            recording_enabled=False,
            debug=False,
            on_started=on_started,
            on_stopped=on_stopped,
        )

        async def fake_join(page, url):
            events.append(("join", url))
            return page

        async def fake_watch(_page):
            events.append(("watch",))

        recorder._join_meeting = fake_join
        recorder._watch_meeting = fake_watch

        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.object(
                    recorder_module,
                    "RECORDINGS_DIR",
                    Path(temp_dir),
                ),
                patch.object(
                    recorder_module,
                    "load_zoom_cookies_snapshot",
                    return_value=([], None),
                ),
                patch.object(
                    recorder_module,
                    "load_zoom_credentials",
                    return_value=None,
                ),
                patch.object(
                    recorder_module,
                    "async_playwright",
                    side_effect=lambda: FakePlaywrightManager(events),
                ),
                patch.object(
                    recorder,
                    "_start_ffmpeg",
                ) as start_ffmpeg,
            ):
                await recorder.record(
                    "https://example.zoom.us/j/12345678901"
                )

        start_ffmpeg.assert_not_called()
        self.assertIsNone(recorder.output_path)
        self.assertIn(("started", None), events)
        self.assertTrue(any(event[0] == "watch" for event in events))
        self.assertTrue(any(event[:2] == ("stopped", None) for event in events))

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

    async def test_zoom_webinar_end_modal_is_detected_inside_pwa_frame(self):
        recorder = recorder_module.ZoomRecorder()
        reason = await recorder._zoom_meeting_end_reason(
            FramedTextPage(
                "https://app.zoom.us/wc",
                "Zoom PWA shell",
                ("此网络研讨会已由主持人结束。\n确认",),
            )
        )
        self.assertEqual("此网络研讨会已由主持人结束", reason)

    async def test_zoom_end_dialog_aria_label_is_detected(self):
        recorder = recorder_module.ZoomRecorder()
        reason = await recorder._zoom_meeting_end_reason(
            TextPage(
                "https://app.zoom.us/wc",
                "Meeting is end now",
            )
        )
        self.assertEqual("meeting is end now", reason)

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
        self.assertTrue(recorder._auto_ended)

    async def test_zoom_end_handler_marks_auto_end_before_audio_starts(self):
        recorder = recorder_module.ZoomRecorder(auto_stop_on_end=True)
        should_stop = await recorder._handle_zoom_end_state(
            FramedTextPage(
                "https://app.zoom.us/wc",
                "Zoom PWA shell",
                ("此网络研讨会已由主持人结束。",),
            )
        )
        self.assertTrue(should_stop)
        self.assertTrue(recorder._auto_ended)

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
                    "load_zoom_cookies_snapshot",
                    return_value=(cookies, "cookie-revision"),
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
