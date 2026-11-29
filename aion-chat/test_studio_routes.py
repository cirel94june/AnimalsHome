import tempfile
import unittest
from pathlib import Path

try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.testclient import TestClient
    from studio_routes import create_router
except ModuleNotFoundError as exc:
    if exc.name not in {"fastapi", "httpx", "pydantic", "starlette"}:
        raise
    HAS_HTTP = False
else:
    HAS_HTTP = True


@unittest.skipUnless(HAS_HTTP, "HTTP test dependencies not installed in isolated environment")
class StudioHTTPTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "ledger.sqlite3"
        self.path = path
        app = FastAPI()

        def access(request: Request):
            if request.headers.get("x-test-paired") != "1":
                raise HTTPException(401, "pair first")
            if request.method not in {"GET", "HEAD"} and request.headers.get("x-repair-request") != "1":
                raise HTTPException(403, "origin")
        from repair_store import RepairStore
        self.repair_store=RepairStore(Path(temp.name)/"repair")
        app.include_router(create_router(access, lambda: {"user":"Owner","member":"Animal","system":"System"}, lambda: path, lambda: self.repair_store))
        self.client = TestClient(app)
        self.headers = {"x-test-paired":"1","x-repair-request":"1"}

    def test_unpaired_does_not_open_database(self):
        self.assertEqual(self.client.get("/api/repair/studio/projects").status_code, 401)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.client.post("/api/repair/studio/projects", json={"title":"No"}).status_code, 401)

    def test_mutation_guard_and_forgery(self):
        url = "/api/repair/studio/projects"
        self.assertEqual(self.client.post(url, headers={"x-test-paired":"1"}, json={"title":"No"}).status_code, 403)
        self.assertEqual(self.client.post(url, headers=self.headers, json={"title":"No","actor":"member"}).status_code, 422)

    def test_full_project_flow(self):
        c, h = self.client, self.headers
        r = c.post("/api/repair/studio/projects", headers=h, json={"title":"Browser"})
        self.assertEqual(r.status_code, 201, r.text)
        p = "/api/repair/studio/projects/" + r.json()["id"]
        self.assertEqual(c.post(p+"/tasks",headers=h,json={"title":"Share","owner":"unknown"}).status_code,422)
        t = c.post(p+"/tasks",headers=h,json={"title":"Share","owner":"member"})
        self.assertEqual(t.status_code,201,t.text)
        url="/api/repair/studio/tasks/"+t.json()["id"]
        self.assertEqual(c.patch(url,headers=h,json={"revision":0,"status":"doing"}).status_code,200)
        self.assertEqual(c.patch(url,headers=h,json={"revision":0,"status":"done","result":"Tested"}).status_code,409)
        self.assertEqual(c.patch(url,headers=h,json={"revision":1,"status":"done"}).status_code,422)
        self.assertEqual(c.patch(url,headers=h,json={"revision":1,"status":"done","result":"Tested"}).status_code,200)
        self.assertEqual(c.post(p+"/notes",headers=h,json={"kind":"idea","body":"Next","author":"member"}).status_code,422)
        self.assertEqual(c.post(p+"/notes",headers=h,json={"kind":"idea","body":"Next"}).status_code,201)
        r=c.get(p,headers=h)
        self.assertEqual(r.headers["cache-control"],"no-store")
        self.assertEqual(r.json()["notes"][0]["author"],"user")
        self.assertEqual(r.json()["tasks"][0]["status"],"done")
        self.assertNotIn("system", c.get("/api/repair/studio/projects",headers=h).json()["members"])

    def test_desks_filter_and_preferences_do_not_grant_permissions(self):
        c, h = self.client, self.headers
        root = "/api/repair/studio"
        pid = c.post(root+"/projects", headers=h, json={"title":"Studio"}).json()["id"]
        for owner in ("user","member"):
            self.assertEqual(c.post(root+"/projects/"+pid+"/tasks", headers=h,
                json={"title":owner,"owner":owner}).status_code,201)
        self.assertEqual(c.post(root+"/projects/"+pid+"/notes",headers=h,
            json={"kind":"idea","body":"Shared"}).status_code,201)
        url=root+"/desks/member"
        self.assertEqual(c.get(url).status_code,401)
        d=c.get(url,headers=h).json()
        self.assertEqual([t["owner"] for t in d["tasks"]],["member"])
        self.assertEqual(d["notes"],[])
        self.assertEqual(d["mode"],"discussion_only")
        self.assertEqual(c.put(url+"/preference",headers=h,json={"preferred_line":"shell"}).status_code,422)
        self.assertEqual(c.put(url+"/preference",headers=h,json={"preferred_line":"api","manage":True}).status_code,422)
        self.assertEqual(c.put(url+"/preference",headers=h,json={"preferred_line":"api"}).status_code,200)
        d=c.get(url,headers=h).json()
        self.assertEqual(d["preferred_line"],"api")
        self.assertEqual(d["mode"],"discussion_only")
        self.assertEqual(c.get(root+"/desks/user",headers=h).status_code,404)
        self.assertEqual(c.get(root+"/desks/system",headers=h).status_code,404)
        self.assertEqual(c.get(root+"/discussion").status_code,401)
        self.assertEqual(c.get(root+"/discussion",headers=h).json()["notes"][0]["body"],"Shared")

    def test_project_repair_session_is_paired_and_idle(self):
        c,h=self.client,self.headers
        root="/api/repair/studio/projects"
        pid=c.post(root,headers=h,json={"title":"Work"}).json()["id"]
        url=root+"/"+pid+"/repair-session"
        self.assertEqual(c.post(url).status_code,401)
        self.assertEqual(c.post(root+"/missing/repair-session",headers=h).status_code,404)
        self.assertEqual(self.repair_store.tasks(),[])
        r=c.post(url,headers=h,json={})
        self.assertEqual(r.status_code,201)
        task=self.repair_store.task(r.json()["task_id"])
        self.assertEqual(task["studio_project_id"],pid)
        self.assertEqual(task["context_minutes"],0)
        self.assertIsNone(self.repair_store.active(task["id"]))

    def test_notebook_owner_can_browse_but_not_edit_as_animal(self):
        from studio_projects import ProjectLedger
        from studio_notebook import Notebook
        c,h=self.client,self.headers
        page=Notebook(ProjectLedger(self.path),"member").create("Idea","Current plan")
        url="/api/repair/studio/desks/member/notebook"
        self.assertEqual(c.get(url).status_code,401)
        rows=c.get(url,headers=h).json()["pages"]
        self.assertEqual(rows[0]["title"],"Idea")
        self.assertNotIn("body",rows[0])
        self.assertEqual(c.get(url+"/"+page["id"],headers=h).json()["body"],"Current plan")
        self.assertEqual(c.get("/api/repair/studio/desks/user/notebook",headers=h).status_code,404)
        self.assertEqual(c.put(url+"/"+page["id"],headers=h,json={"body":"spoof"}).status_code,405)
