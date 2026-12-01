"""Offline owner-route tests; no real authentication, browser, or service calls."""
import unittest
from unittest.mock import patch,AsyncMock
from fastapi import FastAPI
import httpx
from routes.xhs_owner_pilot import router

CFG={"host":"example.org"}
HEADERS={"host":"example.org","origin":"https://example.org","x-requested-with":"AnimalsHome","sec-fetch-site":"same-origin","cf-access-jwt-assertion":"fixture","content-type":"application/json"}

class PilotRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app=FastAPI()
        app.include_router(router,prefix="/api/xhs-lite")
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://example.org")
        self.addAsyncCleanup(self.client.aclose)
        for name,value in [
            ("xhs_pilot_client.cf_access.settings",CFG),
            ("xhs_pilot_client.cf_access.verify_claims",AsyncMock(return_value={"email":"owner@example.org"})),
            ("xhs_pilot_client.call",AsyncMock(return_value={"ok":True,"result":{"confirmed":False,"pending":False}}))]:
            p=patch(name,return_value=value) if not isinstance(value,AsyncMock) else patch(name,new=value)
            mocked=p.start()
            self.addCleanup(p.stop)
            if name.endswith("verify_claims"):self.verify=mocked
            if name.endswith(".call"):self.bridge=mocked

    async def post(self,operation="status",body=b"{}",headers=None):
        return await self.client.post("/api/xhs-lite/owner-pilot/"+operation,content=body,headers=HEADERS if headers is None else headers)

    async def test_owner_status_and_no_cache(self):
        r=await self.post()
        self.assertEqual(r.status_code,200)
        self.assertTrue(r.json()["ok"])
        self.assertIn("no-store",r.headers["cache-control"])
        self.bridge.assert_awaited_once_with("status",{})

    async def test_no_access_service_claim_or_cross_origin(self):
        for changes in ({"origin":"https://evil.org"},{"host":"evil.org"},{"sec-fetch-site":"cross-site"},{"x-requested-with":""},{"cf-access-jwt-assertion":""}):
            r=await self.post(headers={**HEADERS,**changes})
            self.assertEqual(r.status_code,403)
        for claims in (None,{"common_name":"bot"},{"email":"owner@example.org","common_name":"bot"},{"email":""}):
            self.verify.return_value=claims
            self.assertEqual((await self.post()).status_code,403)
        self.bridge.assert_not_awaited()

    async def test_invalid_or_duplicate_or_large_request_rejected(self):
        for body in (b"[]",b'{"x":1,"x":2}',b"x"*1025,b"{"):
            self.assertEqual((await self.post(body=body)).status_code,400)
        self.assertEqual((await self.post(headers={**HEADERS,"content-type":"text/plain"})).status_code,400)
        self.bridge.assert_not_awaited()

    async def test_fixed_operations_and_service_failure(self):
        self.assertEqual((await self.post("exec")).status_code,422)
        self.bridge.assert_not_awaited()
        self.bridge.side_effect=RuntimeError("private diagnostic")
        r=await self.post()
        self.assertEqual(r.status_code,503)
        self.assertEqual(r.json()["error"],"pilot_unavailable")
        self.assertNotIn("private diagnostic",r.text)
