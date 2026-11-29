import tempfile
import unittest
from pathlib import Path
from studio_projects import ProjectLedger
from studio_repair import LinkedStudio, linked_studio
from repair_store import RepairStore

class LinkedTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger=ProjectLedger(Path(tmp.name)/"project.sqlite")
        self.a=self.ledger.create_project("A")
        self.b=self.ledger.create_project("B")
        self.ledger.create_task(self.a,"task","connor")
        self.store=RepairStore(Path(tmp.name)/"repair")
    def test_explicit_link_and_legacy(self):
        old=self.store.create("old")
        self.assertIsNone(linked_studio(old,"connor"))
        linked=self.store.create("new",0,studio_project_id=self.a)
        self.assertEqual(self.store.task(linked["id"])["studio_project_id"],self.a)
        self.assertEqual(linked["context_minutes"],0)
    def test_bound_read_write(self):
        tool=LinkedStudio(self.ledger,self.a,"connor",{"connor","aion"})
        self.assertEqual(tool.dispatch("studio_read_linked_project",{})["title"],"A")
        tool.dispatch("studio_leave_handoff",{"kind":"handoff","body":"Verified"})
        self.assertEqual(self.ledger.project(self.a)["notes"][0]["author"],"connor")
        self.assertEqual(self.ledger.project(self.b)["notes"],[])
        for args in [{"kind":"idea","body":"x","project_id":self.b},{"kind":"idea","body":"x","author":"aion"}]:
            with self.assertRaises(ValueError):tool.dispatch("studio_leave_handoff",args)
        with self.assertRaises(ValueError):tool.dispatch("update_task",{})
    def test_bounded_writes(self):
        t=LinkedStudio(self.ledger,self.a,"connor",{"connor"})
        for _ in range(3):t.dispatch("studio_leave_handoff",{"kind":"idea","body":"x"})
        with self.assertRaises(ValueError):t.dispatch("studio_leave_handoff",{"kind":"idea","body":"x"})
        self.assertEqual(len(self.ledger.project(self.a)["notes"]),3)
