from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import tools


class ToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)
        self.event_path = self.data_dir / "event.json"
        self.attendees_path = self.data_dir / "attendees.json"
        self.event_path.write_text('{"name": "Demo Event"}\n', encoding="utf-8")
        self.attendees_path.write_text(
            json.dumps(
                [
                    {
                        "id": "A1",
                        "first_name": "Ava",
                        "last_name": "Kim",
                        "phone": "+14155550101",
                        "status": "pending",
                        "attempts": 0,
                        "history": [],
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.patches = [
            patch.object(tools, "DATA_DIR", self.data_dir),
            patch.object(tools, "EVENT_PATH", self.event_path),
            patch.object(tools, "ATTENDEES_PATH", self.attendees_path),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmpdir.cleanup()

    def test_confirm_attendance_updates_status_and_guest_count(self) -> None:
        updated = tools.confirm_attendance("A1", 3)

        self.assertEqual(updated["status"], "confirmed")
        self.assertEqual(updated["guests_count"], 3)
        self.assertEqual(updated["history"][-1]["event"], "status_changed")

    def test_dial_failure_marks_no_answer_when_final(self) -> None:
        tools.record_dial_attempt("A1")
        updated = tools.record_dial_failure("A1", "408 timeout", final=True)

        self.assertEqual(updated["status"], "no_answer")
        self.assertEqual(updated["last_error"], "408 timeout")

    def test_list_pending_respects_max_attempts(self) -> None:
        tools.record_dial_attempt("A1")

        self.assertEqual(tools.list_pending_attendees(max_attempts=1), [])


if __name__ == "__main__":
    unittest.main()

