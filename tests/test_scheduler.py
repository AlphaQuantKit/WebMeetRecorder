import stat
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from scheduler import ScheduleStore, iso_utc, utc_now


class ScheduleStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "schedules.json"
        self.store = ScheduleStore(self.path)

    def tearDown(self):
        self.tempdir.cleanup()

    def create(self, **overrides):
        values = {
            "url": "https://example.zoom.us/w/98765432100?pwd=fake",
            "start_at": iso_utc(utc_now() + timedelta(hours=2)),
            "advance_minutes": 30,
            "name": "Weekly meeting",
            "guest_name": "Recorder",
            "password": "secret-passcode",
            "debug": False,
            "recording_format": "mkv",
            "auto_stop_on_end": True,
        }
        values.update(overrides)
        return self.store.create(**values)

    def edit(self, schedule_id, **overrides):
        values = {
            "url": "https://example.zoom.us/j/12345678901?pwd=updated",
            "start_at": iso_utc(utc_now() + timedelta(hours=3)),
            "advance_minutes": 15,
            "name": "Updated meeting",
            "guest_name": "Updated guest",
            "password": "",
            "clear_password": False,
            "debug": True,
            "recording_format": "mp4",
            "auto_stop_on_end": False,
            "task_mode": "attend",
        }
        values.update(overrides)
        return self.store.edit(schedule_id, **values)

    def test_schedule_is_persisted_without_echoing_password(self):
        created = self.create()
        self.assertTrue(created["has_password"])
        self.assertTrue(created["auto_stop_on_end"])
        self.assertEqual("record", created["mode"])
        self.assertNotIn("password", created)
        listed = ScheduleStore(self.path).list_public()
        self.assertEqual(created["id"], listed[0]["id"])
        self.assertNotIn("password", listed[0])
        if sys.platform != "win32":
            mode = stat.S_IMODE(self.path.stat().st_mode)
            self.assertEqual(0o600, mode)

    def test_due_schedule_is_returned_at_advance_time(self):
        created = self.create(
            start_at=iso_utc(utc_now() + timedelta(minutes=20)),
            advance_minutes=30,
        )
        due = self.store.next_due()
        self.assertIsNotNone(due)
        self.assertEqual(created["id"], due["id"])
        self.assertEqual("secret-passcode", due["password"])

    def test_manual_stop_mode_is_persisted(self):
        created = self.create(auto_stop_on_end=False)
        self.assertFalse(created["auto_stop_on_end"])
        listed = ScheduleStore(self.path).list_public()
        self.assertFalse(listed[0]["auto_stop_on_end"])

    def test_attendance_only_mode_is_persisted(self):
        created = self.create(task_mode="attend")
        self.assertEqual("attend", created["mode"])
        listed = ScheduleStore(self.path).list_public()
        self.assertEqual("attend", listed[0]["mode"])

    def test_scheduled_task_can_be_edited_without_revealing_password(self):
        created = self.create()
        edited = self.edit(created["id"])

        self.assertEqual("Updated meeting", edited["name"])
        self.assertEqual("attend", edited["mode"])
        self.assertEqual("mp4", edited["format"])
        self.assertEqual(15, edited["advance_minutes"])
        self.assertFalse(edited["auto_stop_on_end"])
        self.assertTrue(edited["has_password"])
        self.assertNotIn("password", edited)

        due = self.store._load_unlocked()[0]
        self.assertEqual("secret-passcode", due["password"])
        self.assertIn("updated_at", due)

    def test_edit_can_replace_or_clear_password(self):
        created = self.create()
        self.edit(created["id"], password="replacement")
        self.assertEqual(
            "replacement",
            self.store._load_unlocked()[0]["password"],
        )

        cleared = self.edit(created["id"], clear_password=True)
        self.assertFalse(cleared["has_password"])
        self.assertEqual("", self.store._load_unlocked()[0]["password"])

    def test_running_task_cannot_be_edited(self):
        created = self.create()
        self.store.update(created["id"], status="running")
        with self.assertRaisesRegex(RuntimeError, "等待执行"):
            self.edit(created["id"])

    def test_invalid_edit_does_not_overwrite_existing_task(self):
        created = self.create()
        before = self.store._load_unlocked()[0]

        with self.assertRaisesRegex(ValueError, "晚于当前时间"):
            self.edit(
                created["id"],
                start_at=iso_utc(utc_now() - timedelta(minutes=1)),
            )

        after = self.store._load_unlocked()[0]
        self.assertEqual(before, after)

    def test_interrupted_running_schedule_recovers_after_restart(self):
        created = self.create()
        self.store.update(created["id"], status="running")
        recovered = ScheduleStore(self.path).list_public()[0]
        self.assertEqual("scheduled", recovered["status"])

    def test_running_schedule_cannot_be_deleted(self):
        created = self.create()
        self.store.update(created["id"], status="running")
        with self.assertRaisesRegex(RuntimeError, "不能删除"):
            self.store.delete(created["id"])

    def test_invalid_time_and_advance_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "晚于当前时间"):
            self.create(start_at=iso_utc(utc_now() - timedelta(minutes=1)))
        with self.assertRaisesRegex(ValueError, "0 到 10080"):
            self.create(advance_minutes=10081)
        with self.assertRaisesRegex(ValueError, "任务模式"):
            self.create(task_mode="unsupported")


if __name__ == "__main__":
    unittest.main()
