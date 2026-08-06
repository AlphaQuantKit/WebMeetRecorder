from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SCHEDULE_PATH = Path(
    os.environ.get("SCHEDULE_PATH", "/data/schedules.json")
)
MAX_SCHEDULES = int(os.environ.get("MAX_SCHEDULES", "200"))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def parse_datetime(value: str) -> datetime:
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("会议时间格式无效") from exc
    if parsed.tzinfo is None:
        raise ValueError("会议时间必须包含时区")
    return parsed.astimezone(timezone.utc)


class ScheduleStore:
    def __init__(self, path: Path = SCHEDULE_PATH):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._recover_interrupted()

    def _load_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("定时任务文件损坏或无法读取") from exc
        if not isinstance(payload, dict) or not isinstance(
            payload.get("items"), list
        ):
            raise RuntimeError("定时任务文件格式无效")
        return payload["items"]

    def _write_unlocked(self, items: list[dict[str, Any]]) -> None:
        payload = json.dumps(
            {"version": 1, "items": items},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        fd, temporary = tempfile.mkstemp(
            prefix=".schedules-",
            suffix=".tmp",
            dir=self.path.parent,
        )
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            with os.fdopen(fd, "wb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    @staticmethod
    def _public(item: dict[str, Any]) -> dict[str, Any]:
        result = {
            key: value
            for key, value in item.items()
            if key != "password"
        }
        result.setdefault("mode", "record")
        result["has_password"] = bool(item.get("password"))
        return result

    def _recover_interrupted(self) -> None:
        with self._lock:
            items = self._load_unlocked()
            changed = False
            for item in items:
                if item.get("status") == "running":
                    item["status"] = "scheduled"
                    item["message"] = (
                        "服务重启后恢复，等待任务执行器空闲"
                    )
                    item.pop("started_at", None)
                    changed = True
            if changed:
                self._write_unlocked(items)

    def create(
        self,
        *,
        url: str,
        start_at: str,
        advance_minutes: int,
        name: str,
        guest_name: str,
        password: str,
        debug: bool,
        recording_format: str,
        auto_stop_on_end: bool = True,
        task_mode: str = "record",
    ) -> dict[str, Any]:
        meeting_time = parse_datetime(start_at)
        if meeting_time <= utc_now():
            raise ValueError("会议时间必须晚于当前时间")
        if not isinstance(advance_minutes, int):
            raise ValueError("提前入会时间必须是整数分钟")
        if advance_minutes < 0 or advance_minutes > 7 * 24 * 60:
            raise ValueError("提前入会时间必须在 0 到 10080 分钟之间")
        recording_format = recording_format.strip().lower()
        if recording_format not in {"mkv", "mp4"}:
            raise ValueError("录制格式只支持 MKV 或 MP4")
        task_mode = task_mode.strip().lower()
        if task_mode not in {"record", "attend"}:
            raise ValueError("任务模式只支持参会并录制或仅参会")

        join_time = meeting_time - timedelta(minutes=advance_minutes)
        now = utc_now()
        item = {
            "id": uuid.uuid4().hex[:12],
            "status": "scheduled",
            "message": (
                "已到提前入会时间，等待执行"
                if join_time <= now
                else "等待提前入会时间"
            ),
            "url": url,
            "name": name,
            "guest_name": guest_name,
            "password": password,
            "debug": bool(debug),
            "mode": task_mode,
            "format": recording_format,
            "auto_stop_on_end": bool(auto_stop_on_end),
            "start_at": iso_utc(meeting_time),
            "join_at": iso_utc(join_time),
            "advance_minutes": advance_minutes,
            "created_at": iso_utc(now),
        }

        with self._lock:
            items = self._load_unlocked()
            active_count = sum(
                entry.get("status") in {"scheduled", "running"}
                for entry in items
            )
            if active_count >= MAX_SCHEDULES:
                raise RuntimeError("待执行定时任务数量已达到上限")
            items.append(item)
            self._write_unlocked(items)
        return self._public(item)

    def list_public(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [self._public(item) for item in self._load_unlocked()]
        status_order = {
            "running": 0,
            "scheduled": 1,
            "error": 2,
            "completed": 3,
        }
        return sorted(
            items,
            key=lambda item: (
                status_order.get(item.get("status"), 9),
                item.get("join_at", ""),
            ),
        )

    def next_due(self, now: datetime | None = None) -> dict[str, Any] | None:
        current = now or utc_now()
        with self._lock:
            due = [
                item
                for item in self._load_unlocked()
                if item.get("status") == "scheduled"
                and parse_datetime(item["join_at"]) <= current
            ]
            if not due:
                return None
            return dict(min(due, key=lambda item: item["join_at"]))

    def update(self, schedule_id: str, **values: Any) -> dict[str, Any]:
        with self._lock:
            items = self._load_unlocked()
            for item in items:
                if item.get("id") == schedule_id:
                    item.update(values)
                    self._write_unlocked(items)
                    return self._public(item)
        raise KeyError("定时任务不存在")

    def edit(
        self,
        schedule_id: str,
        *,
        url: str,
        start_at: str,
        advance_minutes: int,
        name: str,
        guest_name: str,
        password: str,
        clear_password: bool,
        debug: bool,
        recording_format: str,
        auto_stop_on_end: bool,
        task_mode: str,
    ) -> dict[str, Any]:
        meeting_time = parse_datetime(start_at)
        if meeting_time <= utc_now():
            raise ValueError("会议时间必须晚于当前时间")
        if not isinstance(advance_minutes, int):
            raise ValueError("提前入会时间必须是整数分钟")
        if advance_minutes < 0 or advance_minutes > 7 * 24 * 60:
            raise ValueError("提前入会时间必须在 0 到 10080 分钟之间")

        recording_format = recording_format.strip().lower()
        if recording_format not in {"mkv", "mp4"}:
            raise ValueError("录制格式只支持 MKV 或 MP4")
        task_mode = task_mode.strip().lower()
        if task_mode not in {"record", "attend"}:
            raise ValueError("任务模式只支持参会并录制或仅参会")

        join_time = meeting_time - timedelta(minutes=advance_minutes)
        now = utc_now()
        with self._lock:
            items = self._load_unlocked()
            for item in items:
                if item.get("id") != schedule_id:
                    continue
                if item.get("status") != "scheduled":
                    raise RuntimeError("只有等待执行的定时任务可以修改")

                saved_password = str(item.get("password", ""))
                next_password = (
                    ""
                    if clear_password
                    else (password if password else saved_password)
                )
                item.update({
                    "status": "scheduled",
                    "message": (
                        "已到提前入会时间，等待执行"
                        if join_time <= now
                        else "等待提前入会时间"
                    ),
                    "url": url,
                    "name": name,
                    "guest_name": guest_name,
                    "password": next_password,
                    "debug": bool(debug),
                    "mode": task_mode,
                    "format": recording_format,
                    "auto_stop_on_end": bool(auto_stop_on_end),
                    "start_at": iso_utc(meeting_time),
                    "join_at": iso_utc(join_time),
                    "advance_minutes": advance_minutes,
                    "updated_at": iso_utc(now),
                })
                for transient in ("started_at", "finished_at", "output"):
                    item.pop(transient, None)
                self._write_unlocked(items)
                return self._public(item)
        raise KeyError("定时任务不存在")

    def delete(self, schedule_id: str) -> None:
        with self._lock:
            items = self._load_unlocked()
            for item in items:
                if item.get("id") != schedule_id:
                    continue
                if item.get("status") == "running":
                    raise RuntimeError(
                        "正在执行的定时任务不能删除，请先停止当前任务"
                    )
                items.remove(item)
                self._write_unlocked(items)
                return
        raise KeyError("定时任务不存在")
