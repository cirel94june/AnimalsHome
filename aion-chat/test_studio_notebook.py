import tempfile, unittest
from pathlib import Path
from studio_projects import ProjectLedger, Conflict
from studio_notebook import Notebook, NotebookTools

class NotebookTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger=ProjectLedger(Path(tmp.name)/"db")
        self.fox=Notebook(self.ledger,"connor")
        self.bird=Notebook(self.ledger,"aion")
    def test_private_actor_and_index_only(self):
        p=self.fox.create("Idea","Do A")["id"]
        self.assertNotIn("body",self.fox.list()[0])
        self.assertEqual(self.bird.list(),[])
        with self.assertRaises(KeyError): self.bird.read(p)
        with self.assertRaises(KeyError): self.bird.edit(p,0,"A","B")
    def test_exact_patch_and_revision(self):
        p=self.fox.create("Idea","Try A then test")["id"]
        self.fox.edit(p,0,"A","B")
        self.assertEqual(self.fox.read(p)["body"],"Try B then test")
        with self.assertRaises(Conflict): self.fox.edit(p,0,"B","C")
        with self.assertRaises(Conflict): self.fox.edit(p,1,"A","C")
        with self.ledger._db() as db:
            self.assertEqual(db.execute("SELECT body FROM studio_notebook_history WHERE page_id=?",(p,)).fetchone()[0],"Try A then test")
        self.fox.archive(p,1)
        self.assertEqual(self.fox.list(),[])
        self.assertEqual(self.fox.read(p)["body"],"Try B then test")
    def test_tools_reject_spoofing(self):
        t=NotebookTools(self.ledger,"connor")
        with self.assertRaises(ValueError):
            t.dispatch("work_notes_create",{"title":"x","body":"y","actor":"aion"})
        p=t.dispatch("work_notes_create",{"title":"x","body":"y"})
        self.assertEqual(t.dispatch("work_notes_read",{"page_id":p["id"]})["body"],"y")

    def test_paginated_tool_index(self):
        for i in range(13): self.fox.create("Page "+str(i),"Content")
        tools=NotebookTools(self.ledger,"connor")
        a=tools.dispatch("work_notes_list",{"offset":0})
        b=tools.dispatch("work_notes_list",{"offset":a["next_offset"]})
        self.assertEqual(len(a["pages"]),10)
        self.assertEqual(len(b["pages"]),3)
        self.assertIsNone(b["next_offset"])
        self.assertEqual(len({p["id"] for p in a["pages"]+b["pages"]}),13)
        self.assertTrue(all("body" not in p for p in a["pages"]))
        with self.assertRaises(ValueError):tools.dispatch("work_notes_list",{"offset":-1})
