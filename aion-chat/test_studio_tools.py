import tempfile
import unittest
from pathlib import Path

from studio_projects import ProjectLedger
from studio_service import Principal, StudioService
from studio_tools import StudioTools
from studio_import import import_initial


class StudioToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = ProjectLedger(Path(tmp.name) / "projects.sqlite3")
        self.members = {"user", "member-a", "member-b"}
        self.manager = StudioTools(StudioService(self.ledger, Principal("member-a", True)), self.members)
        self.advisor = StudioTools(StudioService(self.ledger, Principal("member-b")), self.members)

    def test_two_clients_share_records(self):
        pid = self.manager.create_project("Test")["id"]
        tid = self.manager.create_task(pid, "Task", "member-a")["id"]
        self.manager.update_task(tid, 0, "doing")
        self.advisor.add_note(pid, "discussion", "Hello", tid)
        project = self.manager.read_project(pid)
        self.assertEqual(project["tasks"][0]["status"], "doing")
        self.assertEqual(project["notes"][0]["author"], "member-b")

    def test_advisor_tool_list(self):
        self.assertEqual(set(self.advisor.exposed()), {"list_projects", "read_project", "add_note"})
        self.assertEqual(len(self.manager.exposed()), 6)
        with self.assertRaises(PermissionError):
            self.advisor.create_project("No")

    def test_invalid_member(self):
        with self.assertRaises(ValueError):
            StudioTools(StudioService(self.ledger, Principal("unknown")), self.members)
        pid = self.manager.create_project("Test")["id"]
        with self.assertRaises(ValueError):
            self.manager.create_task(pid, "Task", "unknown")

    def test_no_identity_argument(self):
        pid = self.manager.create_project("Test")["id"]
        with self.assertRaises(TypeError):
            self.advisor.add_note(pid, "idea", "No", author="member-a")

    def plan(self):
        return {"projects": [{"title": "Reading", "description": "", "tasks": [
            {"title": "Share", "owner": "member-a", "status": "done", "result": "Verified"},
            {"title": "Discuss", "owner": "member-b", "status": "todo", "result": ""},
        ]}]}

    def test_import_once_preserves_edits(self):
        self.assertEqual(import_initial(self.ledger, self.plan(), self.members)["tasks"], 2)
        pid = self.manager.list_projects()["projects"][0]["id"]
        task = self.manager.read_project(pid)["tasks"][1]
        self.manager.update_task(task["id"], 0, "doing")
        self.assertEqual(import_initial(self.ledger, self.plan(), self.members)["status"], "already_imported")
        self.assertEqual(self.manager.read_project(pid)["tasks"][1]["status"], "doing")

    def test_nonempty_import_refused(self):
        self.manager.create_project("Manual")
        with self.assertRaises(ValueError):
            import_initial(self.ledger, self.plan(), self.members)
        self.assertEqual(len(self.manager.list_projects()["projects"]), 1)

    def test_invalid_import_leaves_db_empty(self):
        plan = self.plan()
        plan["projects"][0]["tasks"][1]["owner"] = "unknown"
        with self.assertRaises(ValueError):
            import_initial(self.ledger, plan, self.members)
        self.assertEqual(self.manager.list_projects()["projects"], [])
