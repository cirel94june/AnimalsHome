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


class HomeNativeFamilyTest(unittest.IsolatedAsyncioTestCase):
    async def test_authorization_room_and_scope(self):
        import ast
        from unittest.mock import Mock
        import jasper_agent_client as native
        cfg=types.ModuleType("config");cfg.SETTINGS={native.HOME_ROUTE_KEY:True};cfg.save_settings=Mock()
        owner=types.ModuleType("routes.tg_shared_owner");owner._owner=AsyncMock()
        row=("group","")
        class DB:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            async def execute(self,*args):return self
            async def fetchone(self):return row
        source=ast.parse((Path(__file__).parent/"routes/chatroom.py").read_text())
        node=next(n for n in source.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_native_home_authorize")
        g={"get_db":DB};exec(compile(ast.Module(body=[node],type_ignores=[]),"auth","exec"),g)
        authorize=g[node.name]
        with patch.dict(sys.modules,{"config":cfg,"routes.tg_shared_owner":owner}):
            self.assertTrue(await authorize(object(),"family"))
            with self.assertRaises(HTTPException):await authorize(None,"family")
            self.assertFalse(await authorize(object(),"billiards_test"))
            self.assertFalse(await authorize(object(),"family",target="ai4"))
            row=("seat_1v1","ai3")
            self.assertTrue(await authorize(object(),"private"))
            with self.assertRaises(HTTPException):await authorize(object(),"private",attachments=[{}])
            row=("seat_1v1","ai4");self.assertFalse(await authorize(object(),"other"))
            cfg.SETTINGS[native.HOME_ROUTE_KEY]=False;self.assertFalse(await authorize(None,"family"))

    async def test_group_native_prompt_and_wire(self):
        import hashlib
        import jasper_agent_client as native
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"sock");received=[]
            async def handle(r,w):
                received.append(json.loads(await r.readline()))
                w.write(b'{"ok":true,"text":"ok","stopReason":"end_turn"}\n');await w.drain();w.close();await w.wait_closed()
            server=await asyncio.start_unix_server(handle,path=path)
            try:
                with patch.object(native,"SOCKET",path),patch.object(native,"home_selected",return_value=True):
                    answer,receipts=await native.home_chat([{"role":"user","content":"test"}],"id",family_room="family")
                    self.assertEqual(answer,"ok");self.assertEqual(receipts,[])
                    self.assertEqual(received[0]["scope"],"home_family")
                    self.assertEqual(received[0]["room_key"],hashlib.sha256(b"family").hexdigest())
                    self.assertIn("当前场景：Home 家庭群",received[0]["text"])
                    with self.assertRaises(ValueError):await native.request("chat",origin="tg",text="test",request_id="x",family_room="family")
            finally:server.close();await server.wait_closed()

    async def test_group_orchestration_owner_once_and_background_normal(self):
        import ast,time,random
        from unittest.mock import Mock
        import group_mentions
        source=ast.parse((Path(__file__).parent/"routes/chatroom.py").read_text())
        node=next(n for n in source.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_generate_group_replies")
        room={"type":"group"};msgs=[{"id":"m1","sender":"user","content":"hello","room_id":"family"}]
        seat=AsyncMock()
        async def latest(room,actor,started):return "@dog" if actor in ("aion","connor") else ""
        def mentions(text,members):
            return [key for key,token in [("ai3","@dog"),("aion","@fox")] if key in members and token in text]
        async def load(*args):return room,msgs
        g=dict(group_prompt_rows=lambda rows,room:rows,memory_hub_bridge=Mock(),load_chatroom_config=lambda:{"reply_order":"aion"},
               get_chatroom_names=lambda:("owner","fox","bird"),_seat_name_map=lambda:{"ai3":"dog"},
               instant_digest=AsyncMock(return_value={}),_group_seat_members=lambda **kw:["ai3"], group_mentions=group_mentions,time=time,random=random,
               _load_room_and_messages=load,_reply_aion=AsyncMock(),_reply_connor=AsyncMock(),
               _generate_seat_reply=seat,_latest_text_from=latest,_is_ai_sender=lambda x:x!="user")
        exec(compile(ast.Module(body=[node],type_ignores=[]),"group","exec"),g)
        fn=g[node.name]
        with patch.object(group_mentions,"find_mentions",side_effect=mentions):
            await fn("family",room,msgs,"a","b",asyncio.Queue(),30,native_home=True,native_turn_id="m1")
            self.assertEqual(seat.await_count,1);self.assertTrue(seat.await_args.kwargs["native_home"])
            self.assertEqual(seat.await_args.kwargs["native_turn_id"],"m1")
            seat.reset_mock();msgs[0]["content"]="@fox"
            await fn("family",room,msgs,"a","b",asyncio.Queue(),30,native_home=True,native_turn_id="m1")
            self.assertTrue(seat.await_count>=1)
            self.assertTrue(all(not call.kwargs["native_home"] for call in seat.await_args_list))
            seat.reset_mock();msgs[0]["content"]="hello"
            await fn("family",room,msgs,"a","b",asyncio.Queue(),30)
            self.assertTrue(all(not call.kwargs["native_home"] for call in seat.await_args_list))

    async def test_group_capture_and_superseded_turn(self):
        import ast
        from unittest.mock import Mock
        import jasper_agent_client as native
        source=ast.parse((Path(__file__).parent/"routes/chatroom.py").read_text())
        nodes=[n for n in source.body if isinstance(n,(ast.AsyncFunctionDef,ast.FunctionDef)) and n.name in ("_native_jasper_ready","_generate_native_jasper_private")]
        seat=Mock();seat.actors.get_actor.return_value={"enabled":True};seat.actors.persona_sections.return_value={"identity_core":"persona"}
        seat.merged_messages=AsyncMock(return_value=[]);seat.build_context=AsyncMock(return_value=[{"role":"user","content":"group"}])
        hub=Mock();hub.pending_user_turn.side_effect=lambda rows,actor: rows[-1] if rows else None
        hub.paired_user_message.return_value="user";hub.acknowledge_model_delivery=AsyncMock()
        save=AsyncMock(return_value={"id":"reply"});fail=AsyncMock()
        g=dict(seat_chat=seat,memory_hub_bridge=hub,_save_msg=save,_save_chatroom_reply_failure=fail,_visible_chatroom_text=lambda x:x)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"reply","exec"),g)
        fn=g["_generate_native_jasper_private"];msgs=[{"id":"m1","sender":"user","content":"hi","room_id":"family"}]
        with patch.object(native,"home_chat",AsyncMock(return_value=("answer",[{"delivery_token":"sample"}]))) as call:
            await fn("family",msgs,asyncio.Queue(),30,"r1",None,group=True,native_turn_id="m1")
            self.assertEqual(seat.build_context.await_args.kwargs["group"],True)
            self.assertEqual(seat.merged_messages.await_args.kwargs["group_room_id"],"family")
            self.assertEqual(call.await_args.kwargs["family_room"],"family")
            self.assertEqual(hub.schedule_chatroom_capture.call_args.args[3],"group")
            self.assertEqual(hub.acknowledge_model_delivery.await_count,1)
            await fn("family",msgs,asyncio.Queue(),30,"r2",None,group=True,native_turn_id="another")
            self.assertEqual(call.await_count,1);self.assertEqual(fail.await_count,1)
            await fn("family",[dict(msgs[0],attachments=[{}])],asyncio.Queue(),30,"r3",None,group=True,native_turn_id="m1")
            self.assertEqual(call.await_count,1);self.assertEqual(fail.await_count,2)

class NativeReadOnlyMemoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_home_query_reuses_bound_identity_and_no_write(self):
        import jasper_agent_client as native
        from dataclasses import dataclass
        @dataclass(frozen=True)
        class Query: query:str
        cap=types.ModuleType("capabilities");cap.is_capability_enabled=lambda name:name=="memory_search"
        req=types.ModuleType("active_memory_search");req.MemorySearchRequest=Query
        hub=types.ModuleType("hub_active_search");hub.KEEPSAKE_HELP="WRITE_HELP";hub.MANAGE_HELP="MANAGE_HELP"
        hub.hub_search_context=AsyncMock(return_value="evidence\nWRITE_HELP\nMANAGE_HELP\nmem:x 可整理版本=secret")
        with patch.dict(sys.modules,{"capabilities":cap,"active_memory_search":req,"hub_active_search":hub}),patch.object(native,"home_selected",return_value=True):
            result=await native.home_memory_lookup("topic",room_id="family",group=True,question="owner question")
            self.assertEqual(result,"evidence")
            hub.hub_search_context.assert_awaited_once_with("ai3",[Query("topic")],"owner question",scene="private_group",chat_id="family")
            result=await native.home_memory_lookup("private",room_id="private-room",group=False,question="")
            self.assertEqual(result,"evidence")
            self.assertEqual(hub.hub_search_context.await_args.kwargs["scene"],"private")
            await native.home_memory_lookup("x"*81,room_id="family",group=True,question="")
            cap.is_capability_enabled=lambda name:False
            await native.home_memory_lookup("topic",room_id="family",group=True,question="")
            self.assertEqual(hub.hub_search_context.await_count,2)

    async def test_reject_callback_without_home_or_extra_identity(self):
        import jasper_agent_client as native
        lookup=AsyncMock(return_value="bad")
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"sock")
            async def handle(r,w):
                await r.readline()
                w.write(b'{"type":"memory_search","id":1,"query":"x","actor":"other"}\n')
                await w.drain();w.close();await w.wait_closed()
            server=await asyncio.start_unix_server(handle,path=path)
            try:
                with patch.object(native,"SOCKET",path):
                    with self.assertRaises(native.NativeUnavailable):await native.request("chat",request_id="id",text="hello",lookup=lookup)
                lookup.assert_not_awaited()
            finally:server.close();await server.wait_closed()
