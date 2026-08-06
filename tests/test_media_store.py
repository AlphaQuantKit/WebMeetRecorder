import sys
import tempfile
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from media_store import (
    RecordingNotFoundError,
    RecordingPathError,
    delete_recording_file,
)


class RecordingFileDeletionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "recordings"
        self.recording_dir = self.root / "meeting_20260805"
        self.recording_dir.mkdir(parents=True)
        self.relative = Path("meeting_20260805") / "meeting.mkv"
        self.recording = self.root / self.relative
        self.recording.write_bytes(b"recording")
        self.metadata = self.recording_dir / ".metadata.json"
        self.metadata.write_text("{}", encoding="utf-8")

    def tearDown(self):
        self.tempdir.cleanup()

    def test_recording_can_be_deleted_without_removing_sidecars(self):
        deleted = delete_recording_file(self.root, str(self.relative))

        self.assertEqual(str(self.relative), deleted)
        self.assertFalse(self.recording.exists())
        self.assertTrue(self.metadata.exists())

    def test_active_recording_cannot_be_deleted(self):
        with self.assertRaisesRegex(RuntimeError, "正在录制"):
            delete_recording_file(
                self.root,
                str(self.relative),
                active_output=str(self.relative),
            )

        self.assertTrue(self.recording.exists())

    def test_path_traversal_is_rejected(self):
        outside = Path(self.tempdir.name) / "outside.mkv"
        outside.write_bytes(b"keep")

        with self.assertRaisesRegex(RecordingPathError, "非法"):
            delete_recording_file(self.root, "../outside.mkv")

        self.assertTrue(outside.exists())

    def test_non_media_and_missing_files_are_rejected(self):
        note = self.recording_dir / "notes.txt"
        note.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(RecordingPathError, "MKV 或 MP4"):
            delete_recording_file(
                self.root,
                str(note.relative_to(self.root)),
            )
        with self.assertRaises(RecordingNotFoundError):
            delete_recording_file(
                self.root,
                "meeting_20260805/missing.mp4",
            )


if __name__ == "__main__":
    unittest.main()
