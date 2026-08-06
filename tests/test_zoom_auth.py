import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from zoom_auth import (  # noqa: E402
    cookie_expiration_summary,
    delete_zoom_credentials,
    delete_zoom_cookies,
    load_zoom_credentials,
    normalize_cookie_export,
    save_zoom_credentials,
    save_zoom_cookies,
    validate_zoom_join_url,
    zoom_credential_status,
    zoom_cookie_status,
)


class ZoomUrlTests(unittest.TestCase):
    def test_webinar_url_is_preserved(self):
        url = (
            "https://example.zoom.us/w/98765432100"
            "?tk=registrant-token&pwd=meeting-password"
        )
        self.assertEqual(validate_zoom_join_url(url), url)

    def test_regular_meeting_url_is_accepted(self):
        url = "https://zoom.us/j/12345678901?pwd=abc"
        self.assertEqual(validate_zoom_join_url(url), url)

    def test_non_zoom_and_http_urls_are_rejected(self):
        invalid = (
            "http://zoom.us/j/123456789",
            "https://evilzoom.us/j/123456789",
            "https://zoom.us.example.com/w/123456789",
            "https://zoom.us/profile",
            "https://zoom.us:8443/j/123456789",
        )
        for url in invalid:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_zoom_join_url(url)

class CookieNormalizationTests(unittest.TestCase):
    def test_expiration_summary_is_aggregate_only(self):
        now = 1_700_000_000
        cookies = [
            {
                "name": "sensitive-session-name",
                "value": "sensitive-session-value",
                "domain": ".zoom.us",
            },
            {
                "name": "sensitive-persistent-name",
                "value": "sensitive-persistent-value",
                "domain": ".zoom.us",
                "expires": now + 3600,
            },
        ]

        summary = cookie_expiration_summary(cookies, now=now)
        rendered = json.dumps(summary)

        self.assertEqual(summary["session_cookie_count"], 1)
        self.assertEqual(summary["persistent_cookie_count"], 1)
        self.assertIsNotNone(summary["earliest_expiration"])
        self.assertEqual(
            summary["earliest_expiration"],
            summary["latest_expiration"],
        )
        self.assertNotIn("sensitive-session-name", rendered)
        self.assertNotIn("sensitive-session-value", rendered)

    def test_cookie_editor_fields_are_normalized(self):
        future = time.time() + 3600
        cookies, counts = normalize_cookie_export([
            {
                "name": "session",
                "value": "secret",
                "domain": ".zoom.us",
                "path": "/",
                "expirationDate": future,
                "httpOnly": True,
                "secure": True,
                "sameSite": "no_restriction",
                "hostOnly": False,
            },
            {
                "name": "vanity",
                "value": "secret-2",
                "domain": "example.zoom.us",
                "session": True,
                "sameSite": "lax",
            },
            {
                "name": "unrelated",
                "value": "must-not-persist",
                "domain": ".example.com",
            },
        ])

        self.assertEqual(counts, {"accepted": 2, "ignored": 1, "expired": 0})
        self.assertEqual(cookies[0]["sameSite"], "None")
        self.assertEqual(cookies[1]["sameSite"], "Lax")
        self.assertNotIn("hostOnly", cookies[0])
        self.assertNotIn("session", cookies[1])
        self.assertNotIn("example.com", json.dumps(cookies))

    def test_all_expired_cookies_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "全部过期"):
            normalize_cookie_export([
                {
                    "name": "session",
                    "value": "old",
                    "domain": ".zoom.us",
                    "expirationDate": 1,
                }
            ])

    def test_invalid_upload_does_not_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-cookies.json"
            save_zoom_cookies([
                {
                    "name": "session",
                    "value": "keep-me",
                    "domain": ".zoom.us",
                }
            ], path)
            original = path.read_bytes()

            with self.assertRaises(ValueError):
                save_zoom_cookies([
                    {
                        "name": "other",
                        "value": "reject-me",
                        "domain": ".example.com",
                    }
                ], path)

            self.assertEqual(path.read_bytes(), original)

    def test_status_never_returns_cookie_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-cookies.json"
            save_zoom_cookies([
                {
                    "name": "session-cookie-name",
                    "value": "super-secret-cookie-value",
                    "domain": ".zoom.us",
                }
            ], path)

            status = zoom_cookie_status(path)
            rendered = json.dumps(status)
            self.assertTrue(status["configured"])
            self.assertTrue(status["valid"])
            self.assertEqual(status["cookie_count"], 1)
            self.assertNotIn("session-cookie-name", rendered)
            self.assertNotIn("super-secret-cookie-value", rendered)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            self.assertTrue(delete_zoom_cookies(path))
            self.assertFalse(zoom_cookie_status(path)["configured"])


class CredentialStorageTests(unittest.TestCase):
    def test_credentials_are_persisted_but_never_returned_by_status(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-credentials.json"
            secret_account = "demo@example.invalid"
            secret_password = "test-password-not-a-real-secret"

            returned = save_zoom_credentials(
                {"account": secret_account, "password": secret_password},
                path,
            )
            loaded = load_zoom_credentials(path)
            status = zoom_credential_status(path)
            rendered = json.dumps({"returned": returned, "status": status})

            self.assertEqual(loaded["account"], secret_account)
            self.assertEqual(loaded["password"], secret_password)
            self.assertTrue(status["configured"])
            self.assertTrue(status["valid"])
            self.assertNotIn(secret_account, rendered)
            self.assertNotIn(secret_password, rendered)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            self.assertTrue(delete_zoom_credentials(path))
            self.assertFalse(zoom_credential_status(path)["configured"])

    def test_invalid_credentials_do_not_replace_existing_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "zoom-credentials.json"
            save_zoom_credentials(
                {"account": "demo@example.invalid", "password": "keep-me"},
                path,
            )
            original = path.read_bytes()

            with self.assertRaisesRegex(ValueError, "请输入 Zoom 密码"):
                save_zoom_credentials(
                    {"account": "replacement@example.invalid", "password": ""},
                    path,
                )

            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
