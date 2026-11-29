import tempfile
import unittest
from pathlib import Path
from studio_projects import ProjectLedger
from studio_desks import StudioDesks

class DeskTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger=ProjectLedger(Path(tmp.name)/"db")
        self.desks=StudioDesks(self.ledger)
        self.p=self.ledger.create_project("Project")
    def test_owner_and_author_filter(self):
        a=self.ledger.create_task(self.p,"A","connor")
        self.ledger.create_task(self.p,"B","aion")
        self.ledger.add_note(self.p,"aion","idea","Bird")
        self.ledger.add_note(self.p,"connor","handoff","Fox",a)
        d=self.desks.snapshot("connor")
        self.assertEqual([t["title"] for t in d["tasks"]],["A"])
        self.assertEqual([n["body"] for n in d["notes"]],["Fox"])
        self.assertEqual(d["tasks"][0]["project_title"],"Project")
        self.assertEqual(len(self.desks.discussion()),2)
    def test_preference_does_not_grant_execution(self):
        self.assertEqual(self.desks.snapshot("aion")["preferred_line"],"unconfigured")
        self.desks.set_preference("aion","claude")
        self.assertEqual(self.desks.snapshot("aion")["mode"],"discussion_only")
        self.assertEqual(self.desks.snapshot("connor")["mode"],"manual_repair")
        self.assertEqual(self.desks.snapshot("connor")["preferred_line"],"unconfigured")
        with self.assertRaises(ValueError): self.desks.set_preference("aion","shell")
    def test_existing_ledger_unchanged(self):
        t=self.ledger.create_task(self.p,"Existing","connor")
        before=self.ledger.project(self.p)
        self.desks.set_preference("connor","api")
        self.assertEqual(StudioDesks(self.ledger).snapshot("connor")["preferred_line"],"api")
        self.assertEqual(self.ledger.project(self.p),before)
