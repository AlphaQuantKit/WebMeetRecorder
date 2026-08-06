import json
import sys
import tempfile
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from cookie_keepalive import (  # noqa: E402
    ZoomCookieKeepalive,
    next_refresh_timestamp,
)
from zoom_auth import load_zoom_cookies, save_zoom_cookies  # noqa: E402


def cookie(value: str, *, expires: float | None = None) -> dict:
    result = {
        "name": "session",
        "value": value,
        "domain": ".zoom.us",
        "path": "/",
    }
    if expires is not None:
        result["expires"] = expires
    return result


class KeepaliveScheduleTests(unittest.TestCase):
    def test_earliest_expiry_advances_normal_interval(self):
        now = 1_700_000_000.0
        target = next_refresh_timestamp(
            [cookie("secret", expires=now + 7200)],
            now=now,
            interval_seconds=21600,
            min_interval_seconds=900,
            expiry_margin_seconds=3600,
        )
        self.assertEqual(target, now + 3600)

    def test_minimum_interval_prevents_refresh_loop(self):
        now = 1_700_000_000.0
        target = next_refresh_timestamp(
            [cookie("secret", expires=now + 60)],
            now=now,
            interval_seconds=21600,
            min_interval_seconds=900,
            expiry_margin_seconds=3600,
        )
        self.assertEqual(target, now + 900)


class KeepaliveRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_atomically_saves_refreshed_cookies(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-cookies.json"
            save_zoom_cookies([cookie("old")], path)

            async def refresh(_cookies):
                return [cookie("renewed")]

            service = ZoomCookieKeepalive(
                path=path,
                refresher=refresh,
                interval_seconds=3600,
                min_interval_seconds=60,
                expiry_margin_seconds=0,
            )
            result = await service.refresh_once()

            self.assertEqual(result["cookie_count"], 1)
            self.assertEqual(load_zoom_cookies(path)[0]["value"], "renewed")
            state = service.status()
            self.assertEqual(state["refresh_count"], 1)
            self.assertIsNotNone(state["last_success_at"])
            self.assertIsNone(state["last_error"])
            self.assertIsNotNone(state["next_run_at"])

    async def test_failure_does_not_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-cookies.json"
            save_zoom_cookies([cookie("keep-me")], path)
            original = path.read_bytes()

            async def refresh(_cookies):
                raise RuntimeError("signed out")

            service = ZoomCookieKeepalive(
                path=path,
                refresher=refresh,
                retry_seconds=300,
            )
            with self.assertRaisesRegex(RuntimeError, "signed out"):
                await service.refresh_once()

            self.assertEqual(path.read_bytes(), original)
            state = service.status()
            self.assertEqual(state["refresh_count"], 0)
            self.assertEqual(state["last_error"], "signed out")
            self.assertIsNotNone(state["next_run_at"])

    async def test_non_zoom_refresh_cannot_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-cookies.json"
            save_zoom_cookies([cookie("keep-me")], path)
            original = path.read_bytes()

            async def refresh(_cookies):
                return [{
                    "name": "other",
                    "value": "not-zoom",
                    "domain": ".example.com",
                }]

            service = ZoomCookieKeepalive(path=path, refresher=refresh)
            with self.assertRaisesRegex(ValueError, "没有可用"):
                await service.refresh_once()

            self.assertEqual(path.read_bytes(), original)
            rendered = json.dumps(service.status())
            self.assertNotIn("keep-me", rendered)
            self.assertNotIn("not-zoom", rendered)

    async def test_concurrent_upload_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-cookies.json"
            save_zoom_cookies([cookie("old")], path)

            async def refresh(_cookies):
                save_zoom_cookies([cookie("new-upload")], path)
                return [cookie("stale-refresh")]

            service = ZoomCookieKeepalive(
                path=path,
                refresher=refresh,
                startup_delay_seconds=5,
            )
            with self.assertRaisesRegex(RuntimeError, "已被替换或删除"):
                await service.refresh_once()

            self.assertEqual(
                load_zoom_cookies(path)[0]["value"],
                "new-upload",
            )
            state = service.status()
            self.assertIsNone(state["last_error"])
            self.assertIsNotNone(state["next_run_at"])


if __name__ == "__main__":
    unittest.main()
