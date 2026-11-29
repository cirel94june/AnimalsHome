import tempfile
import unittest
from pathlib import Path

from studio_projects import Conflict, ProjectLedger
from studio_service import Principal, StudioService


class ServiceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "studio.sqlite3"
        self.manager = StudioService(ProjectLedger(self.path), Principal("member-a", True))
        self.reader = StudioService(ProjectLedger(self.path), Principal("member-b"))
        self.pid = self.manager.create_project("Reading room")
        self.tid = self.manager.create_task(self.pid, "Share article", "member-a")

    def test_shared_progress(self):
        self.manager.update_task(self.tid, 0, "doing")
        self.assertEqual(self.reader.project(self.pid)["tasks"][0]["status"], "doing")
        self.assertEqual(self.reader.list_projects()[0]["id"], self.pid)

    def test_discussion_without_management(self):
        self.reader.add_note(self.pid, "discussion", "Reuse existing reader", self.tid)
        note = self.manager.project(self.pid)["notes"][0]
        self.assertEqual(note["author"], "member-b")
        self.assertEqual(note["body"], "Reuse existing reader")

    def test_non_manager_cannot_manage(self):
        for call in (
            lambda: self.reader.create_project("Extra"),
            lambda: self.reader.create_task(self.pid, "Extra", "member-b"),
            lambda: self.reader.update_task(self.tid, 0, "done", "fake"),
        ):
            with self.assertRaises(PermissionError):
                call()
        self.assertEqual(len(self.manager.list_projects()), 1)
        self.assertEqual(len(self.manager.project(self.pid)["tasks"]), 1)

    def test_cannot_spoof_note_author(self):
        with self.assertRaises(TypeError):
            self.reader.add_note(self.pid, "discussion", "fake", author="member-a")
        self.assertEqual(self.manager.project(self.pid)["notes"], [])

    def test_concurrent_edit_conflict(self):
        self.manager.update_task(self.tid, 0, "doing")
        other = StudioService(ProjectLedger(self.path), Principal("owner", True))
        with self.assertRaises(Conflict):
            other.update_task(self.tid, 0, "blocked")

    def test_empty_actor_rejected(self):
        with self.assertRaises(ValueError):
            StudioService(ProjectLedger(self.path), Principal(" "))
