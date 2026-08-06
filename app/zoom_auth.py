"""Zoom authentication-state and direct-credential helpers.

Persisted cookies and direct credentials must be treated like passwords. Only
non-secret aggregate information is ever returned by the status helpers.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


ZOOM_COOKIE_PATH = Path(
    os.environ.get("ZOOM_COOKIE_PATH", "/auth/zoom-cookies.json")
)
ZOOM_CREDENTIAL_PATH = Path(
    os.environ.get("ZOOM_CREDENTIAL_PATH", "/auth/zoom-credentials.json")
)
MAX_COOKIE_UPLOAD_BYTES = int(
    os.environ.get("ZOOM_COOKIE_MAX_BYTES", str(512 * 1024))
)
MAX_CREDENTIAL_UPLOAD_BYTES = int(
    os.environ.get("ZOOM_CREDENTIAL_MAX_BYTES", str(16 * 1024))
)

_COOKIE_LOCK = threading.RLock()
_CREDENTIAL_LOCK = threading.RLock()
_ZOOM_JOIN_PATH = re.compile(r"/(?:j|w)/(\d+)/?", re.IGNORECASE)


class ZoomCookieChangedError(RuntimeError):
    """The persisted cookie file changed while a refresh was in flight."""


def is_zoom_host(host: str) -> bool:
    normalized = host.strip().lower().lstrip(".")
    return (
        normalized in {"zoom.us", "zoom.com"}
        or normalized.endswith(".zoom.us")
        or normalized.endswith(".zoom.com")
    )


def validate_zoom_join_url(value: str) -> str:
    """Validate a public Zoom meeting/webinar URL without rewriting it."""
    value = value.strip()
    parsed = urlparse(value)

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Zoom 链接端口无效") from exc

    if (
        parsed.scheme.lower() != "https"
        or not is_zoom_host(parsed.hostname or "")
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or not _ZOOM_JOIN_PATH.fullmatch(parsed.path)
    ):
        raise ValueError(
            "请输入 Zoom HTTPS 会议链接（/j/会议号 或 /w/Webinar号）"
        )

    return value


def _normalize_same_site(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower().replace("_", "").replace("-", "")
    mapping = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "norestriction": "None",
    }
    return mapping.get(normalized)


def normalize_cookie_export(
    payload: Any,
    *,
    now: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Convert Cookie Editor/Chrome JSON cookies to Playwright cookies."""
    if isinstance(payload, dict):
        payload = payload.get("cookies")
    if not isinstance(payload, list):
        raise ValueError("请上传 Cookie Editor 导出的 JSON Cookie 数组")

    now = time.time() if now is None else now
    accepted: dict[tuple[str, str, str], dict[str, Any]] = {}
    ignored = 0
    expired = 0

    for raw in payload:
        if not isinstance(raw, dict):
            ignored += 1
            continue

        name = raw.get("name")
        value = raw.get("value")
        domain = raw.get("domain")
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(value, str)
            or not isinstance(domain, str)
            or not is_zoom_host(domain)
        ):
            ignored += 1
            continue

        if len(name) > 256 or len(value) > 16 * 1024 or len(domain) > 255:
            ignored += 1
            continue

        expires_value = raw.get("expires", raw.get("expirationDate"))
        expires: float | None = None
        if isinstance(expires_value, (int, float)) and not isinstance(
            expires_value,
            bool,
        ):
            if expires_value > 0:
                expires = float(expires_value)
                if expires <= now:
                    expired += 1
                    continue

        path = raw.get("path", "/")
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or len(path) > 2048
        ):
            path = "/"

        cookie: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain.strip().lower(),
            "path": path,
            "httpOnly": bool(raw.get("httpOnly", False)),
            "secure": bool(raw.get("secure", True)),
        }
        if expires is not None:
            cookie["expires"] = expires

        same_site = _normalize_same_site(raw.get("sameSite"))
        if same_site is not None:
            cookie["sameSite"] = same_site

        accepted[(cookie["name"], cookie["domain"], cookie["path"])] = cookie

    cookies = list(accepted.values())
    if not cookies:
        if expired:
            raise ValueError("上传文件中的 Zoom Cookie 已全部过期")
        raise ValueError("上传文件中没有可用的 zoom.us/zoom.com Cookie")

    return cookies, {
        "accepted": len(cookies),
        "ignored": ignored,
        "expired": expired,
    }


def save_zoom_cookies(
    payload: Any,
    path: Path = ZOOM_COOKIE_PATH,
) -> dict[str, Any]:
    cookies, counts = normalize_cookie_export(payload)
    path = Path(path)

    with _COOKIE_LOCK:
        _write_zoom_cookies(cookies, path)

    return _cookie_save_result(cookies, counts)


def _cookie_save_result(
    cookies: list[dict[str, Any]],
    counts: dict[str, int],
) -> dict[str, Any]:
    return {
        "configured": True,
        "valid": True,
        "cookie_count": counts["accepted"],
        "ignored_count": counts["ignored"],
        "expired_count": counts["expired"],
        "domains": sorted({cookie["domain"] for cookie in cookies}),
    }


def _write_zoom_cookies(
    cookies: list[dict[str, Any]],
    path: Path,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_name = temp_file.name
            os.chmod(temp_name, 0o600)
            json.dump(
                cookies,
                temp_file,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            temp_file.flush()
            os.fsync(temp_file.fileno())

        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    finally:
        if temp_name and os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _cookie_revision(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_zoom_cookies_snapshot(
    path: Path = ZOOM_COOKIE_PATH,
) -> tuple[list[dict[str, Any]], str | None]:
    """Load cookies and an opaque revision under the same process lock."""
    path = Path(path)
    with _COOKIE_LOCK:
        if not path.is_file():
            return [], None
        try:
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8"))
            cookies, _ = normalize_cookie_export(payload)
            return cookies, _cookie_revision(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError(
                "Zoom 登录态无效或已过期，请重新导出并上传 Cookie"
            ) from exc


def load_zoom_cookies(path: Path = ZOOM_COOKIE_PATH) -> list[dict[str, Any]]:
    return load_zoom_cookies_snapshot(path)[0]


def save_zoom_cookies_if_unchanged(
    payload: Any,
    expected_revision: str | None,
    path: Path = ZOOM_COOKIE_PATH,
) -> tuple[dict[str, Any], str]:
    """Atomically save only if no upload/delete occurred during refresh."""
    cookies, counts = normalize_cookie_export(payload)
    path = Path(path)

    with _COOKIE_LOCK:
        try:
            current_revision = (
                _cookie_revision(path.read_bytes())
                if path.is_file()
                else None
            )
        except OSError as exc:
            raise RuntimeError("无法检查 Zoom Cookie 文件状态") from exc
        if current_revision != expected_revision:
            raise ZoomCookieChangedError(
                "Zoom Cookie 在刷新期间已被替换或删除，本次刷新已丢弃"
            )
        _write_zoom_cookies(cookies, path)
        new_revision = _cookie_revision(path.read_bytes())

    return _cookie_save_result(cookies, counts), new_revision


def cookie_expiration_summary(
    cookies: list[dict[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Return aggregate expiry information without cookie identifiers."""
    now = time.time() if now is None else now
    expirations = sorted(
        float(cookie["expires"])
        for cookie in cookies
        if isinstance(cookie.get("expires"), (int, float))
        and not isinstance(cookie.get("expires"), bool)
        and float(cookie["expires"]) > now
    )

    def as_iso(timestamp: float | None) -> str | None:
        if timestamp is None:
            return None
        return datetime.fromtimestamp(
            timestamp,
            tz=timezone.utc,
        ).isoformat(timespec="seconds")

    persistent_count = len(expirations)
    return {
        "session_cookie_count": len(cookies) - persistent_count,
        "persistent_cookie_count": persistent_count,
        "earliest_expiration": as_iso(expirations[0] if expirations else None),
        "latest_expiration": as_iso(expirations[-1] if expirations else None),
    }


def zoom_cookie_status(path: Path = ZOOM_COOKIE_PATH) -> dict[str, Any]:
    path = Path(path)
    with _COOKIE_LOCK:
        if not path.is_file():
            return {
                "configured": False,
                "valid": False,
                "cookie_count": 0,
                "domains": [],
                "updated_at": None,
                "session_cookie_count": 0,
                "persistent_cookie_count": 0,
                "earliest_expiration": None,
                "latest_expiration": None,
            }

        try:
            cookies = load_zoom_cookies(path)
            valid = True
            error = None
        except RuntimeError as exc:
            cookies = []
            valid = False
            error = str(exc)

        try:
            updated_at = datetime.fromtimestamp(
                path.stat().st_mtime,
                tz=timezone.utc,
            ).isoformat(timespec="seconds")
        except OSError:
            updated_at = None

        result: dict[str, Any] = {
            "configured": True,
            "valid": valid,
            "cookie_count": len(cookies),
            "domains": sorted({cookie["domain"] for cookie in cookies}),
            "updated_at": updated_at,
            **cookie_expiration_summary(cookies),
        }
        if error:
            result["error"] = error
        return result


def delete_zoom_cookies(path: Path = ZOOM_COOKIE_PATH) -> bool:
    path = Path(path)
    with _COOKIE_LOCK:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False


def _normalize_zoom_credentials(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ValueError("账号密码格式无效")

    account = payload.get("account")
    password = payload.get("password")
    if not isinstance(account, str) or not account.strip():
        raise ValueError("请输入 Zoom 账号")
    if not isinstance(password, str) or not password:
        raise ValueError("请输入 Zoom 密码")

    account = account.strip()
    if len(account) > 256:
        raise ValueError("Zoom 账号过长")
    if len(password) > 1024:
        raise ValueError("Zoom 密码过长")

    return {"account": account, "password": password}


def save_zoom_credentials(
    payload: Any,
    path: Path = ZOOM_CREDENTIAL_PATH,
) -> dict[str, Any]:
    """Atomically persist direct Zoom credentials without returning secrets."""
    credentials = _normalize_zoom_credentials(payload)
    path = Path(path)

    with _CREDENTIAL_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass

        temp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_name = temp_file.name
                os.chmod(temp_name, 0o600)
                json.dump(
                    credentials,
                    temp_file,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                temp_file.flush()
                os.fsync(temp_file.fileno())

            os.replace(temp_name, path)
            os.chmod(path, 0o600)
        finally:
            if temp_name and os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

    return zoom_credential_status(path)


def load_zoom_credentials(
    path: Path = ZOOM_CREDENTIAL_PATH,
) -> dict[str, str] | None:
    path = Path(path)
    with _CREDENTIAL_LOCK:
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return _normalize_zoom_credentials(payload)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError("Zoom 账号密码配置无效，请在控制台重新保存") from exc


def zoom_credential_status(
    path: Path = ZOOM_CREDENTIAL_PATH,
) -> dict[str, Any]:
    """Return a deliberately non-identifying credential summary."""
    path = Path(path)
    with _CREDENTIAL_LOCK:
        if not path.is_file():
            return {
                "configured": False,
                "valid": False,
                "updated_at": None,
            }

        try:
            load_zoom_credentials(path)
            valid = True
            error = None
        except RuntimeError as exc:
            valid = False
            error = str(exc)

        try:
            updated_at = datetime.fromtimestamp(
                path.stat().st_mtime,
                tz=timezone.utc,
            ).isoformat(timespec="seconds")
        except OSError:
            updated_at = None

        result: dict[str, Any] = {
            "configured": True,
            "valid": valid,
            "updated_at": updated_at,
        }
        if error:
            result["error"] = error
        return result


def delete_zoom_credentials(
    path: Path = ZOOM_CREDENTIAL_PATH,
) -> bool:
    path = Path(path)
    with _CREDENTIAL_LOCK:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
