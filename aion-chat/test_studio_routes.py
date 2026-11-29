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
        app.include_router(create_router(access, lambda: {"user":"Owner","member":"Animal","system":"System"}, lambda: path))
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
