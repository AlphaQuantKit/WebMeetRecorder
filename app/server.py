import asyncio
import base64
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import ssl
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from cookie_keepalive import ZoomCookieKeepalive
from media_store import (
    RecordingNotFoundError,
    RecordingPathError,
    delete_recording_file,
)
from recorder import ZoomRecorder, _display_pool
from scheduler import ScheduleStore, iso_utc, utc_now
from tls_server import ThreadedTLSHTTPServer
from zoom_auth import (
    MAX_CREDENTIAL_UPLOAD_BYTES,
    MAX_COOKIE_UPLOAD_BYTES,
    delete_zoom_credentials,
    delete_zoom_cookies,
    save_zoom_credentials,
    save_zoom_cookies,
    validate_zoom_join_url,
    zoom_credential_status,
    zoom_cookie_status,
)

HOST = os.environ.get("WEB_HOST", "0.0.0.0")
PORT = int(os.environ.get("WEB_PORT", "8080"))
APP_NAME = (
    re.sub(
        r"[\r\n]+",
        " ",
        os.environ.get("APP_NAME", "WebMeet Recorder"),
    ).strip()[:80]
    or "WebMeet Recorder"
)
USER = os.environ.get("WEB_USERNAME", "recorder")
PASSWORD = os.environ.get("WEB_PASSWORD", "")
STATIC_DIR = Path(__file__).with_name("static")
VERSION_PATH = Path(
    os.environ.get("VERSION_PATH", "/app/VERSION")
)
RECORDINGS = Path(
    os.environ.get("RECORDINGS_DIR", "/recordings")
).resolve()
DEFAULT_GUEST = os.environ.get(
    "GUEST_NAME",
    "WebMeet Recorder",
)
TRUST_PROXY_HTTPS = (
    os.environ.get("TRUST_PROXY_HTTPS", "false").lower()
    == "true"
)
WEB_TLS_CERT = os.environ.get("WEB_TLS_CERT", "")
WEB_TLS_KEY = os.environ.get("WEB_TLS_KEY", "")
ENABLE_HSTS = os.environ.get("WEB_HSTS", "false").lower() == "true"

try:
    APP_VERSION = VERSION_PATH.read_text(encoding="utf-8").strip()
except OSError:
    APP_VERSION = "dev"
if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", APP_VERSION):
    APP_VERSION = "dev"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("webmeet.server")

if not PASSWORD:
    raise RuntimeError("WEB_PASSWORD 不能为空")


def clean_name(value: str) -> str:
    value = re.sub(
        r"[^\w\u4e00-\u9fff.-]+",
        "_",
        value.strip(),
        flags=re.UNICODE,
    )
    return value.strip("._")[:80]


def check_url(value: str) -> str:
    return validate_zoom_join_url(value)


class Manager:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.state_lock = threading.Lock()
        self.recorder = None
        self.task = None
        self.display_num = None

        self.state = {
            "status": "idle",
            "message": "空闲",
            "url": None,
            "name": None,
            "output": None,
            "duration": "0m00s",
            "size": "—",
            "format": None,
            "mode": "record",
            "auto_stop_on_end": True,
            "meeting_end_detected": False,
            "failure_screenshot": None,
        }

    def set(self, **values):
        with self.state_lock:
            self.state.update(values)

    def get(self):
        with self.state_lock:
            data = dict(self.state)

        if self.recorder and self.recorder.is_recording:
            data["duration"] = self.recorder.elapsed_str()
            data["size"] = self.recorder.file_size_str()

        data["active"] = bool(
            self.task and not self.task.done()
        )
        return data

    async def start(
        self,
        url: str,
        name: str,
        guest: str,
        password: str,
        debug: bool,
        recording_format: str,
        auto_stop_on_end: bool = True,
        task_mode: str = "record",
    ):
        async with self.lock:
            if self.task and not self.task.done():
                raise RuntimeError(
                    "已有会议任务正在运行"
                )

            recording_format = (
                recording_format.strip().lower()
            )
            if recording_format not in {"mkv", "mp4"}:
                raise ValueError(
                    "录制格式只支持 MKV 或 MP4"
                )
            task_mode = task_mode.strip().lower()
            if task_mode not in {"record", "attend"}:
                raise ValueError(
                    "任务模式只支持参会并录制或仅参会"
                )
            recording_enabled = task_mode == "record"

            number, display, sink = (
                await _display_pool.acquire()
            )
            self.display_num = number

            async def started(filename: str | None):
                values = {
                    "status": (
                        "recording"
                        if recording_enabled
                        else "attending"
                    ),
                    "message": (
                        "已进入会议，正在录制"
                        if recording_enabled
                        else "已进入会议，仅参会中"
                    ),
                    "output": None,
                }
                if filename:
                    values["output"] = str(
                        Path(filename).relative_to(
                            RECORDINGS
                        )
                    )
                self.set(**values)

            async def stopped(
                filename: str | None,
                duration: str,
                size: str,
                auto_ended: bool = False,
            ):
                if recording_enabled:
                    if auto_ended:
                        message = (
                            "会议自动结束，录像已保存"
                            if filename
                            else "会议自动结束，未生成录像文件"
                        )
                    else:
                        message = (
                            "已手动停止并保存录像"
                            if filename
                            else "任务已手动停止，未生成录像文件"
                        )
                else:
                    message = (
                        "会议自动结束，参会任务已完成"
                        if auto_ended
                        else "仅参会任务已手动停止"
                    )
                values = dict(
                    status="completed",
                    message=message,
                    output=None,
                    duration=duration,
                    size=size,
                )
                if filename:
                    values["output"] = str(
                        Path(filename).relative_to(
                            RECORDINGS
                        )
                    )
                self.set(**values)

            async def failed(message: str):
                values = dict(
                    status="error",
                    message=message,
                )
                if (
                    self.recorder
                    and self.recorder.failure_screenshot_path
                ):
                    values["failure_screenshot"] = str(
                        self.recorder.failure_screenshot_path.relative_to(
                            RECORDINGS
                        )
                    )
                self.set(**values)

            async def waiting(message: str = ""):
                self.set(
                    status="waiting",
                    message=(
                        "已进入会议，正在等待音频"
                        if not message
                        else message
                    ),
                )

            async def meeting_ended(reason: str):
                self.set(
                    status=(
                        "recording"
                        if recording_enabled
                        else "attending"
                    ),
                    message=(
                        "检测到会议结束，自动停止已关闭；"
                        "请在确认后手动停止任务"
                    ),
                    meeting_end_detected=True,
                )

            recording_name = clean_name(name)

            self.recorder = ZoomRecorder(
                display=display,
                sink=sink,
                guest_name=(
                    guest.strip()[:80]
                    or DEFAULT_GUEST
                ),
                recording_prefix=(
                    recording_name or None
                ),
                meeting_password=(
                    password.strip() or None
                ),
                debug=debug,
                recording_format=recording_format,
                auto_stop_on_end=auto_stop_on_end,
                recording_enabled=recording_enabled,
                on_started=started,
                on_stopped=stopped,
                on_error=failed,
                on_waiting=waiting,
                on_meeting_ended=meeting_ended,
            )

            self.set(
                status="starting",
                message=(
                    "正在启动浏览器，入会后开始录制"
                    if recording_enabled
                    else "正在启动浏览器并加入会议（不录制）"
                ),
                url=url,
                name=recording_name or "自动命名",
                output=None,
                duration="0m00s",
                size="—",
                debug=debug,
                format=(recording_format if recording_enabled else None),
                mode=task_mode,
                auto_stop_on_end=auto_stop_on_end,
                meeting_end_detected=False,
                failure_screenshot=None,
                started_at=datetime.now().isoformat(
                    timespec="seconds"
                ),
            )

            self.task = asyncio.create_task(
                self.run(url, number)
            )

            return self.get()

    async def run(self, url: str, number: int):
        try:
            await self.recorder.record(url)

        except Exception as exc:
            log.exception("会议任务异常")
            self.set(
                status="error",
                message=str(exc),
            )

        finally:
            try:
                await _display_pool.release(number)
            except Exception:
                log.exception(
                    "释放虚拟显示器失败"
                )

            self.display_num = None

            if self.get()["status"] in {
                "starting",
                "waiting",
                "recording",
                "attending",
                "stopping",
            }:
                self.set(
                    status="completed",
                    message="会议任务已结束",
                )

    async def stop(self):
        async with self.lock:
            if (
                not self.task
                or self.task.done()
                or not self.recorder
            ):
                raise RuntimeError(
                    "当前没有正在运行的会议任务"
                )

            self.set(
                status="stopping",
                message="正在停止会议任务",
            )

            await self.recorder.stop()
            return self.get()

    async def capture_screenshot(self):
        async with self.lock:
            if (
                not self.task
                or self.task.done()
                or not self.recorder
            ):
                raise RuntimeError(
                    "当前没有可截屏的会议任务"
                )
            return await self.recorder.capture_live_screenshot()


manager = Manager()
schedule_store = ScheduleStore()
cookie_keepalive = ZoomCookieKeepalive()
event_loop = asyncio.new_event_loop()


def run_event_loop():
    asyncio.set_event_loop(event_loop)
    event_loop.run_forever()


threading.Thread(
    target=run_event_loop,
    name="webmeet-async",
    daemon=True,
).start()


STATIC_ASSETS = {
    "/assets/app.css": ("app.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/assets/favicon.svg": ("favicon.svg", "image/svg+xml"),
}


def render_index() -> bytes:
    template = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    page = template.replace(
        "{{APP_NAME}}",
        html.escape(APP_NAME),
    ).replace(
        "{{DEFAULT_GUEST}}",
        html.escape(DEFAULT_GUEST, quote=True),
    ).replace(
        "{{APP_VERSION}}",
        html.escape(APP_VERSION),
    )
    return page.encode("utf-8")


async def run_schedule_loop():
    log.info("Schedule runner started")
    while True:
        try:
            due = schedule_store.next_due()
            if not due or manager.get()["active"]:
                await asyncio.sleep(2)
                continue

            schedule_id = due["id"]
            schedule_store.update(
                schedule_id,
                status="running",
                message=(
                    "已到提前入会时间，正在启动录制"
                    if due.get("mode", "record") == "record"
                    else "已到提前入会时间，正在加入会议（不录制）"
                ),
                started_at=iso_utc(utc_now()),
            )
            log.info(
                "Starting scheduled meeting task %s for %s",
                schedule_id,
                due["start_at"],
            )

            try:
                await manager.start(
                    url=due["url"],
                    name=due.get("name", ""),
                    guest=due.get("guest_name", DEFAULT_GUEST),
                    password=due.get("password", ""),
                    debug=bool(due.get("debug", True)),
                    recording_format=due.get("format", "mkv"),
                    auto_stop_on_end=bool(
                        due.get("auto_stop_on_end", True)
                    ),
                    task_mode=due.get("mode", "record"),
                )
                task = manager.task
                if task:
                    await task
                state = manager.get()
                failed = state.get("status") == "error"
                schedule_store.update(
                    schedule_id,
                    status="error" if failed else "completed",
                    message=state.get("message") or "会议任务已结束",
                    output=state.get("output"),
                    finished_at=iso_utc(utc_now()),
                )
            except Exception as exc:
                message = str(exc)
                if "已有会议任务" in message:
                    schedule_store.update(
                        schedule_id,
                        status="scheduled",
                        message="任务执行器忙，空闲后将自动执行",
                    )
                else:
                    log.exception(
                        "Scheduled meeting task %s failed",
                        schedule_id,
                    )
                    schedule_store.update(
                        schedule_id,
                        status="error",
                        message=message,
                        finished_at=iso_utc(utc_now()),
                    )
        except Exception:
            log.exception("Schedule runner iteration failed")
            await asyncio.sleep(5)




class Handler(BaseHTTPRequestHandler):
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            (
                "default-src 'self'; "
                "base-uri 'none'; "
                "connect-src 'self'; "
                "font-src 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'; "
                "img-src 'self' blob:; "
                "object-src 'none'; "
                "script-src 'self'; "
                "style-src 'self'"
            ),
        )
        if ENABLE_HSTS and isinstance(self.connection, ssl.SSLSocket):
            self.send_header(
                "Strict-Transport-Security",
                "max-age=31536000",
            )
        super().end_headers()

    def log_message(self, fmt, *args):
        log.info(
            "%s - %s",
            self.client_address[0],
            fmt % args,
        )

    def authenticated(self):
        header = self.headers.get(
            "Authorization",
            "",
        )

        try:
            encoded = header.removeprefix(
                "Basic "
            )
            raw = base64.b64decode(
                encoded,
                validate=True,
            ).decode("utf-8")
            username, password = raw.split(
                ":",
                1,
            )

            valid = (
                header.startswith("Basic ")
                and hmac.compare_digest(
                    username,
                    USER,
                )
                and hmac.compare_digest(
                    password,
                    PASSWORD,
                )
            )

        except Exception:
            valid = False

        if not valid:
            self.send_response(401)
            self.send_header(
                "WWW-Authenticate",
                f'Basic realm="{APP_NAME.replace(chr(34), chr(39)).replace(chr(92), "")}"',
            )
            self.send_header(
                "Content-Length",
                "0",
            )
            self.end_headers()

        return valid

    def send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        cache_control: str = "no-store",
    ):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def secure_auth_transport(self):
        if isinstance(self.connection, ssl.SSLSocket):
            return True
        if TRUST_PROXY_HTTPS:
            forwarded = self.headers.get(
                "X-Forwarded-Proto",
                "",
            ).split(",", 1)[0].strip().lower()
            return forwarded == "https"
        return False

    def send_json(self, status, data):
        body = json.dumps(
            data,
            ensure_ascii=False,
        ).encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8",
        )
        self.send_header(
            "Content-Length",
            str(len(body)),
        )
        self.send_header(
            "Cache-Control",
            "no-store",
        )
        self.end_headers()
        self.wfile.write(body)

    def read_json(self, max_bytes=65536):
        length = int(
            self.headers.get(
                "Content-Length",
                "0",
            )
        )

        if length < 0 or length > max_bytes:
            raise ValueError("请求过大")

        raw = self.rfile.read(length)

        if not raw:
            return {}

        return json.loads(
            raw.decode("utf-8")
        )

    def schedule_fields(self, payload):
        try:
            advance_minutes = int(
                payload.get("advance_minutes", 0)
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "提前入会时间必须是整数分钟"
            ) from exc
        return {
            "url": check_url(
                str(payload.get("url", ""))
            ),
            "start_at": str(
                payload.get("start_at", "")
            ),
            "advance_minutes": advance_minutes,
            "name": clean_name(
                str(payload.get("name", ""))
            ),
            "guest_name": (
                str(
                    payload.get(
                        "guest_name",
                        DEFAULT_GUEST,
                    )
                ).strip()[:80]
                or DEFAULT_GUEST
            ),
            "password": str(
                payload.get("password", "")
            ).strip(),
            "debug": bool(payload.get("debug", True)),
            "recording_format": str(
                payload.get("format", "mkv")
            ),
            "auto_stop_on_end": bool(
                payload.get("auto_stop_on_end", True)
            ),
            "task_mode": str(
                payload.get("mode", "record")
            ),
        }

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/health":
            self.send_json(
                200,
                {
                    "ok": True,
                    "service": APP_NAME,
                    "version": APP_VERSION,
                },
            )
            return

        if not self.authenticated():
            return

        if parsed.path == "/":
            self.send_bytes(
                200,
                render_index(),
                "text/html; charset=utf-8",
            )
            return

        if parsed.path in STATIC_ASSETS:
            filename, content_type = STATIC_ASSETS[parsed.path]
            self.send_bytes(
                200,
                (STATIC_DIR / filename).read_bytes(),
                content_type,
                "public, max-age=3600",
            )
            return

        if parsed.path == "/api/status":
            self.send_json(
                200,
                manager.get(),
            )
            return

        if parsed.path == "/api/auth/status":
            auth_status = zoom_cookie_status()
            auth_status["keepalive"] = cookie_keepalive.status()
            auth_status["secure_transport"] = (
                self.secure_auth_transport()
            )
            self.send_json(
                200,
                auth_status,
            )
            return

        if parsed.path == "/api/auth/credentials/status":
            credential_status = zoom_credential_status()
            credential_status["secure_transport"] = (
                self.secure_auth_transport()
            )
            self.send_json(
                200,
                credential_status,
            )
            return

        if parsed.path == "/api/schedules":
            self.send_json(
                200,
                {
                    "items": schedule_store.list_public(),
                    "server_time": iso_utc(utc_now()),
                },
            )
            return

        if parsed.path == "/api/screenshot":
            try:
                future = asyncio.run_coroutine_threadsafe(
                    manager.capture_screenshot(),
                    event_loop,
                )
                png = future.result(timeout=15)
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "image/png",
                )
                self.send_header(
                    "Content-Length",
                    str(len(png)),
                )
                self.send_header(
                    "Content-Disposition",
                    'inline; filename="webmeet-live.png"',
                )
                self.send_header(
                    "Cache-Control",
                    "no-store, max-age=0",
                )
                self.end_headers()
                self.wfile.write(png)
            except FutureTimeoutError:
                self.send_json(
                    504,
                    {"error": "实时截屏超时"},
                )
            except Exception as exc:
                self.send_json(
                    409,
                    {"error": str(exc)},
                )
            return

        if parsed.path == "/api/recordings":
            items = []
            files = []
            for pattern in ("*.mkv", "*.mp4"):
                for file in RECORDINGS.rglob(pattern):
                    try:
                        resolved = file.resolve()
                        resolved.relative_to(RECORDINGS)
                        stat_result = resolved.stat()
                    except (FileNotFoundError, OSError, ValueError):
                        # A concurrent deletion must not break the whole list.
                        continue
                    files.append((file, stat_result))
            files.sort(
                key=lambda item: item[1].st_mtime,
                reverse=True,
            )

            for file, stat_result in files:
                size = stat_result.st_size

                if size >= 1024 ** 3:
                    size_text = (
                        f"{size / 1024 ** 3:.1f} GB"
                    )
                elif size >= 1024 ** 2:
                    size_text = (
                        f"{size / 1024 ** 2:.1f} MB"
                    )
                else:
                    size_text = (
                        f"{size / 1024:.1f} KB"
                    )

                items.append({
                    "path": str(
                        file.relative_to(
                            RECORDINGS
                        )
                    ),
                    "size": size_text,
                    "format": file.suffix.lstrip(".").lower(),
                    "modified_at": datetime.fromtimestamp(
                        stat_result.st_mtime
                    ).astimezone().isoformat(timespec="seconds"),
                })

            self.send_json(
                200,
                {"items": items},
            )
            return

        if parsed.path == "/api/download":
            requested = parse_qs(
                parsed.query
            ).get("path", [""])[0]

            target = (
                RECORDINGS
                / unquote(requested)
            ).resolve()

            try:
                target.relative_to(RECORDINGS)
            except ValueError:
                self.send_json(
                    400,
                    {"error": "非法文件路径"},
                )
                return

            if (
                not target.is_file()
                or (
                    target.suffix.lower() not in {
                        ".mp4",
                        ".mkv",
                    }
                    and not (
                        target.suffix.lower() == ".png"
                        and target.name.startswith("failure_")
                    )
                )
            ):
                self.send_json(
                    404,
                    {"error": "文件不存在"},
                )
                return

            self.send_response(200)
            self.send_header(
                "Content-Type",
                mimetypes.guess_type(
                    target.name
                )[0]
                or "application/octet-stream",
            )
            self.send_header(
                "Content-Length",
                str(target.stat().st_size),
            )
            self.send_header(
                "Content-Disposition",
                (
                    "inline; filename*=UTF-8''"
                    if target.suffix.lower() == ".png"
                    else "attachment; filename*=UTF-8''"
                )
                + quote(target.name),
            )
            self.end_headers()

            with target.open("rb") as file:
                while True:
                    chunk = file.read(
                        1024 * 1024
                    )

                    if not chunk:
                        break

                    self.wfile.write(chunk)

            return

        self.send_json(
            404,
            {"error": "Not found"},
        )

    def do_POST(self):
        if not self.authenticated():
            return

        try:
            if self.path == "/api/auth/cookies":
                if not self.secure_auth_transport():
                    self.send_json(
                        403,
                        {
                            "error": (
                                "Cookie 上传仅允许通过 HTTPS；"
                                "纯 HTTP 部署请改用 TLS/反代或通过 SSH 写入 /auth"
                            )
                        },
                    )
                    return
                content_type = self.headers.get(
                    "Content-Type",
                    "",
                ).split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    self.send_json(
                        415,
                        {"error": "仅接受 application/json"},
                    )
                    return
                payload = self.read_json(
                    MAX_COOKIE_UPLOAD_BYTES
                )
                result = save_zoom_cookies(payload)
                cookie_keepalive.notify_cookie_changed(event_loop)
                result.update(zoom_cookie_status())
                result["keepalive"] = cookie_keepalive.status()
                result["secure_transport"] = True
                self.send_json(200, result)
                return

            if self.path == "/api/auth/credentials":
                if not self.secure_auth_transport():
                    self.send_json(
                        403,
                        {
                            "error": (
                                "账号密码仅允许通过 HTTPS 保存；"
                                "请使用 TLS 或可信 HTTPS 反向代理"
                            )
                        },
                    )
                    return
                content_type = self.headers.get(
                    "Content-Type",
                    "",
                ).split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    self.send_json(
                        415,
                        {"error": "仅接受 application/json"},
                    )
                    return
                payload = self.read_json(
                    MAX_CREDENTIAL_UPLOAD_BYTES
                )
                result = save_zoom_credentials(payload)
                result["secure_transport"] = True
                self.send_json(200, result)
                return

            payload = self.read_json()

            if self.path == "/api/schedules":
                result = schedule_store.create(
                    **self.schedule_fields(payload)
                )
                self.send_json(201, result)
                return

            if self.path == "/api/start":
                future = (
                    asyncio.run_coroutine_threadsafe(
                        manager.start(
                            url=check_url(
                                str(
                                    payload.get(
                                        "url",
                                        "",
                                    )
                                )
                            ),
                            name=str(
                                payload.get(
                                    "name",
                                    "",
                                )
                            ),
                            guest=str(
                                payload.get(
                                    "guest_name",
                                    DEFAULT_GUEST,
                                )
                            ),
                            password=str(
                                payload.get(
                                    "password",
                                    "",
                                )
                            ),
                            debug=bool(
                                payload.get(
                                    "debug",
                                    True,
                                )
                            ),
                            recording_format=str(
                                payload.get(
                                    "format",
                                    "mkv",
                                )
                            ),
                            auto_stop_on_end=bool(
                                payload.get(
                                    "auto_stop_on_end",
                                    True,
                                )
                            ),
                            task_mode=str(
                                payload.get(
                                    "mode",
                                    "record",
                                )
                            ),
                        ),
                        event_loop,
                    )
                )

                self.send_json(
                    202,
                    future.result(timeout=20),
                )
                return

            if self.path == "/api/stop":
                future = (
                    asyncio.run_coroutine_threadsafe(
                        manager.stop(),
                        event_loop,
                    )
                )

                self.send_json(
                    202,
                    future.result(timeout=20),
                )
                return

            self.send_json(
                404,
                {"error": "Not found"},
            )

        except FutureTimeoutError:
            self.send_json(
                504,
                {
                    "error":
                    "操作超时，请检查容器日志"
                },
            )

        except Exception as exc:
            self.send_json(
                400,
                {"error": str(exc)},
            )

    def do_PUT(self):
        if not self.authenticated():
            return

        parsed = urlparse(self.path)
        if parsed.path != "/api/schedules":
            self.send_json(
                404,
                {"error": "Not found"},
            )
            return

        schedule_id = parse_qs(
            parsed.query
        ).get("id", [""])[0].strip()
        if not re.fullmatch(r"[a-f0-9]{12}", schedule_id):
            self.send_json(
                400,
                {"error": "定时任务 ID 无效"},
            )
            return

        try:
            payload = self.read_json()
            fields = self.schedule_fields(payload)
            result = schedule_store.edit(
                schedule_id,
                clear_password=bool(
                    payload.get("clear_password", False)
                ),
                **fields,
            )
            self.send_json(200, result)
        except KeyError as exc:
            self.send_json(404, {"error": str(exc.args[0])})
        except RuntimeError as exc:
            self.send_json(409, {"error": str(exc)})
        except Exception as exc:
            self.send_json(400, {"error": str(exc)})

    def do_DELETE(self):
        if not self.authenticated():
            return

        parsed = urlparse(self.path)

        if parsed.path == "/api/schedules":
            schedule_id = parse_qs(
                parsed.query
            ).get("id", [""])[0].strip()
            if not re.fullmatch(r"[a-f0-9]{12}", schedule_id):
                self.send_json(
                    400,
                    {"error": "定时任务 ID 无效"},
                )
                return
            try:
                schedule_store.delete(schedule_id)
                self.send_json(200, {"deleted": True})
            except KeyError as exc:
                self.send_json(404, {"error": str(exc.args[0])})
            except RuntimeError as exc:
                self.send_json(409, {"error": str(exc)})
            return

        if parsed.path == "/api/recordings":
            requested = parse_qs(
                parsed.query
            ).get("path", [""])[0]
            state = manager.get()
            active_output = None
            if state.get("active"):
                active_output = state.get("output")
                recorder = manager.recorder
                recorder_output = getattr(
                    recorder,
                    "output_path",
                    None,
                )
                if recorder_output:
                    try:
                        active_output = str(
                            Path(recorder_output).resolve().relative_to(
                                RECORDINGS
                            )
                        )
                    except (OSError, ValueError):
                        pass

            try:
                deleted_path = delete_recording_file(
                    RECORDINGS,
                    requested,
                    active_output=active_output,
                )
                if (
                    not state.get("active")
                    and state.get("output") == deleted_path
                ):
                    manager.set(
                        output=None,
                        size="—",
                        message="录像文件已删除",
                    )
                log.info("Recording deleted: %s", deleted_path)
                self.send_json(
                    200,
                    {
                        "deleted": True,
                        "path": deleted_path,
                    },
                )
            except RecordingPathError as exc:
                self.send_json(400, {"error": str(exc)})
            except RecordingNotFoundError as exc:
                self.send_json(404, {"error": str(exc)})
            except RuntimeError as exc:
                self.send_json(409, {"error": str(exc)})
            except OSError:
                log.exception("Could not delete recording")
                self.send_json(500, {"error": "录像文件删除失败"})
            return

        if parsed.path not in {
            "/api/auth/cookies",
            "/api/auth/credentials",
        }:
            self.send_json(
                404,
                {"error": "Not found"},
            )
            return

        if not self.secure_auth_transport():
            self.send_json(
                403,
                {"error": "登录态管理仅允许通过 HTTPS"},
            )
            return

        if parsed.path == "/api/auth/cookies":
            delete_zoom_cookies()
            cookie_keepalive.notify_cookie_deleted(event_loop)
            auth_status = zoom_cookie_status()
            auth_status["keepalive"] = cookie_keepalive.status()
        else:
            delete_zoom_credentials()
            auth_status = zoom_credential_status()
        auth_status["secure_transport"] = True
        self.send_json(
            200,
            auth_status,
        )


if __name__ == "__main__":
    RECORDINGS.mkdir(
        parents=True,
        exist_ok=True,
    )

    if bool(WEB_TLS_CERT) != bool(WEB_TLS_KEY):
        raise RuntimeError(
            "WEB_TLS_CERT 与 WEB_TLS_KEY 必须同时配置"
        )

    scheme = "http"
    tls_context = None
    if WEB_TLS_CERT and WEB_TLS_KEY:
        tls_context = ssl.SSLContext(
            ssl.PROTOCOL_TLS_SERVER
        )
        tls_context.load_cert_chain(
            certfile=WEB_TLS_CERT,
            keyfile=WEB_TLS_KEY,
        )
        scheme = "https"

    server = ThreadedTLSHTTPServer(
        (HOST, PORT),
        Handler,
        tls_context=tls_context,
    )

    asyncio.run_coroutine_threadsafe(
        run_schedule_loop(),
        event_loop,
    )
    asyncio.run_coroutine_threadsafe(
        cookie_keepalive.run(
            lambda: bool(manager.get()["active"])
        ),
        event_loop,
    )

    log.info(
        "%s listening on %s://%s:%s",
        APP_NAME,
        scheme,
        HOST,
        PORT,
    )

    server.serve_forever()
