"""Route wiring and native socket transport; mock only owner/service auth boundaries."""
import asyncio
import json
from pathlib import Path
import tempfile
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

class RoutesTest(unittest.TestCase):
    def setUp(self):
        owner=types.ModuleType("routes.tg_shared_owner")
        tg=types.ModuleType("routes.tg_shared_bot")
        async def auth(request,**kw):
            if request.headers.get("x-test-owner")!="yes":raise HTTPException(403,"owner_required")
        async def bot(request):
            if request.headers.get("x-test-bot")!="yes":raise HTTPException(403,"bot_auth_required")
            return request.headers.get("x-test-actor","jasper")
        def scope(d):
            if not d["chat_id"]==d["sender_id"]=="123":raise HTTPException(403,"owner_private_required")
        owner._owner=auth;tg._bot=bot;tg._check_scope=scope
        self.modules=patch.dict(sys.modules,{"routes.tg_shared_owner":owner,"routes.tg_shared_bot":tg})
        self.modules.start()
        import importlib
        self.route=importlib.import_module("routes.jasper_agent")
        self.route._owner=auth;self.route._bot=bot;self.route._check_scope=scope
        app=FastAPI();app.include_router(self.route.router)
        self.client=TestClient(app)
        self.native=AsyncMock(return_value={"ok":True,"state":"disabled"})
        self.mock=patch.object(self.route.native,"request",self.native);self.mock.start()
    def tearDown(self):
        self.mock.stop();self.modules.stop()
    def home(self,d,auth=True):return self.client.post("/api/jasper-agent",json=d,headers={"x-test-owner":"yes"} if auth else {})
    def tg(self,d,actor="jasper"):return self.client.post("/api/outing/tg-jasper-agent",json=d,headers={"x-test-bot":"yes","x-test-actor":actor})
    def test_owner_auth_before_dispatch(self):
        self.assertEqual(self.home({"op":"enable"},False).status_code,403)
        self.native.assert_not_awaited()
    def test_home_fixed_private_and_valid_id(self):
        self.native.return_value={"ok":True,"text":"ok","stopReason":"end_turn"}
        d={"op":"turn","request_id":"a"*32,"text":"hello"}
        self.assertEqual(self.home(d).json()["text"],"ok")
        self.native.assert_awaited_once_with("turn",origin="home",request_id="a"*32,text="hello")
        self.assertEqual(self.home(dict(d,actor="other")).status_code,400)
    def test_tg_verified_owner_and_actor_only(self):
        d={"op":"turn","chat_kind":"private","chat_id":"123","sender_id":"123","message_id":"9","text":"hello"}
        self.assertEqual(self.tg(d,"cloudy").status_code,403)
        self.assertEqual(self.tg(dict(d,chat_kind="big_group")).status_code,403)
        self.assertEqual(self.tg(dict(d,sender_id="333")).status_code,403)
        self.native.assert_not_awaited()
        self.assertEqual(self.tg(d).status_code,200)
        self.native.assert_awaited_once_with("turn",origin="tg",request_id="9",text="hello")
    def test_failed_never_fallback(self):
        self.native.side_effect=self.route.native.NativeUnavailable("native_request_unconfirmed")
        self.assertEqual(self.home({"op":"turn","request_id":"b"*32,"text":"hello"}).status_code,503)
        self.assertEqual(self.native.await_count,1)

class SocketTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_wire_and_no_metadata(self):
        import jasper_agent_client as c
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"sock")
            seen=[]
            async def handle(r,w):
                seen.append(json.loads(await r.readline()))
                w.write(b'{"ok":true,"state":"disabled","run_device":123}\n');await w.drain();w.close();await w.wait_closed()
            s=await asyncio.start_unix_server(handle,path=path)
            try:
                with patch.object(c,"SOCKET",path):
                    result=await c.request("status")
                self.assertEqual(seen,[{"op":"status"}])
                self.assertNotIn("run_device",result)
            finally:s.close();await s.wait_closed()
    async def test_offline_status_and_turn(self):
        import jasper_agent_client as c
        with tempfile.TemporaryDirectory() as d,patch.object(c,"SOCKET",str(Path(d)/"missing")):
            self.assertEqual((await c.request("status"))["state"],"offline")
            with self.assertRaises(c.NativeUnavailable):
                await c.request("turn",request_id="a",text="hello")

if __name__=="__main__":unittest.main()
