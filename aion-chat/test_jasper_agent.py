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
            self.assertTrue(await authorize(object(),"private",attachments=["/uploads/photo.png"]))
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
            self.assertGreaterEqual(seat.await_count,2)
            owner_calls=[call for call in seat.await_args_list if call.kwargs["native_home"]]
            self.assertEqual(len(owner_calls),1);self.assertEqual(owner_calls[0].kwargs["native_turn_id"],"m1")
            seat.reset_mock();msgs[0]["content"]="@fox"
            await fn("family",room,msgs,"a","b",asyncio.Queue(),30,native_home=True,native_turn_id="m1")
            self.assertTrue(seat.await_count>=1)
            self.assertTrue(all(not call.kwargs["native_home"] for call in seat.await_args_list))
            seat.reset_mock();msgs[0]["content"]="hello"
            await fn("family",room,msgs,"a","b",asyncio.Queue(),30)
            self.assertTrue(all(not call.kwargs["native_home"] for call in seat.await_args_list))

    async def test_group_capture_and_superseded_turn(self):
        import ast, re, time, httpx
        from unittest.mock import Mock
        import jasper_agent_client as native
        source=ast.parse((Path(__file__).parent/"routes/chatroom.py").read_text())
        names=("_native_home_turn_allowed","_generate_seat_reply")
        nodes=[n for n in source.body if isinstance(n,(ast.AsyncFunctionDef,ast.FunctionDef)) and n.name in names]
        seat=Mock();seat.check_ready.return_value=({},native.NATIVE_ROUTE)
        seat.SeatNotReady=RuntimeError
        seat.merged_messages=AsyncMock(return_value=[]);seat.build_context=AsyncMock(return_value=[{"role":"user","content":"group"}])
        hub=Mock();hub.pending_user_turn.side_effect=lambda rows,actor:rows[-1] if rows else None
        hub.paired_user_message.return_value="user";hub.acknowledge_model_delivery=AsyncMock()
        save=AsyncMock(return_value={"id":"reply"});fail=AsyncMock();cmd=AsyncMock(return_value=("answer",{}))
        cfg=types.ModuleType("config");cfg.model_snapshot=lambda key:{"native":True};cfg.ensure_model_unchanged=Mock()
        trace=types.ModuleType("cache_request_trace");trace.seed=lambda *a,**k:None
        class Filter:
            def feed(self,x):return x
        policy=Mock();policy.OUTING_CMD_PATTERN=re.compile("never-match")
        g=dict(seat_chat=seat,memory_hub_bridge=hub,_save_msg=save,_save_chatroom_reply_failure=fail,
               _save_chatroom_generation_failure=AsyncMock(),group_prompt_rows=lambda rows,room:rows,
               asyncio=asyncio,time=time,httpx=httpx,add_rich_ui_prompt=lambda x:None,
               append_group_turn_style=lambda *a:None,_group_reaction_context=lambda *a:"",
               KnownCommandStreamFilter=Filter,_seat_still_ready=lambda *a:True,
               isolate_model_stream=lambda gen,*a,**k:gen,CLI_STATUS_PREFIX="STATUS:",
               _apply_group_likes=AsyncMock(return_value=("answer",False)),process_note_commands=AsyncMock(return_value="answer"),
               mcp_policy=policy,_process_outing=AsyncMock(return_value="answer"),PRIVATE_WHISPER_CMD_PATTERN=re.compile("never-match"),
               is_capability_enabled=lambda x:False,_process_seat_commands=cmd,_visible_chatroom_text=lambda x:x,
               _music_attachments_from_triggered=lambda x:[],_spawn_seat_followups=Mock(),_turtle_soup=AsyncMock())
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"reply","exec"),g)
        fn=g["_generate_seat_reply"];msgs=[{"id":"m1","sender":"user","content":"hi","room_id":"family",
            "attachments":[{"type":"group_reactions","items":[{"actor":"connor","emoji":"❤️"}]},
                           {"type":"group_likes","actors":["aion"]}]}]
        with patch.dict(sys.modules,{"config":cfg,"cache_request_trace":trace}),patch.object(native,"home_chat",AsyncMock(return_value=("answer",[{"delivery_token":"sample"}]))) as call:
            await fn("family",{"type":"group"},msgs,asyncio.Queue(),30,actor="ai3",group=True,native_home=True,native_turn_id="m1")
            self.assertEqual(seat.build_context.await_args.kwargs["group"],True)
            self.assertTrue(seat.build_context.await_args.kwargs["include_image_attachments"])
            self.assertEqual(seat.merged_messages.await_args.kwargs["group_room_id"],"family")
            self.assertEqual(call.await_args.kwargs["family_room"],"family")
            self.assertTrue(call.await_args.kwargs["allow_commands"])
            self.assertEqual(cmd.await_count,1)
            self.assertEqual(hub.schedule_chatroom_capture.call_args.args[3],"group")
            self.assertEqual(hub.acknowledge_model_delivery.await_count,1)
            await fn("family",{"type":"group"},msgs,asyncio.Queue(),30,actor="ai3",group=True,native_home=True,native_turn_id="another")
            self.assertEqual(call.await_count,1);self.assertEqual(fail.await_count,1)
            await fn("family",{"type":"group"},[dict(msgs[0],attachments=msgs[0]["attachments"]+[{"type":"audio","url":"/uploads/voice.mp3"}])],asyncio.Queue(),30,actor="ai3",group=True,native_home=True,native_turn_id="m1")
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


class OneRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_typed_route_seat_background_and_cannot_forge(self):
        import ast
        from unittest.mock import Mock
        import jasper_agent_client as native
        base=Path(__file__).parent
        def excerpt(file,names,scope):
            tree=ast.parse((base/file).read_text())
            nodes=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
            exec(compile(ast.Module(body=nodes,type_ignores=[]),file,"exec"),scope)
        cfg=types.ModuleType("config");cfg.SETTINGS={native.HOME_ROUTE_KEY:True};cfg.save_settings=Mock()
        cfg.codex_forbidden=lambda a,k:False;cfg.others_private_route=lambda a,k:False;cfg.same_underlying_model=lambda a,b:True
        actors=types.ModuleType("actors");actors.get_actor=lambda a:{"model":"old","background_model":"old"}
        models={"old":{"provider":"custom_openai"}}
        class Changed(RuntimeError):pass
        g={"MODELS":models,"is_model_deprecated":lambda k:False,"_clean_text":lambda x:str(x or ""),"default_model_key":lambda:"old","ModelChanged":Changed}
        excerpt("config.py",{"model_snapshot","resolve_model_key","ensure_model_unchanged"},g)
        excerpt("seat_chat.py",{"seat_model"},{**g,"actors":actors})
        seat={**g,"actors":actors};excerpt("seat_chat.py",{"seat_model"},seat)
        jobs={**g,"log":Mock()};excerpt("memory_hub_jobs.py",{"own_model","background_model"},jobs)
        with patch.dict(sys.modules,{"config":cfg,"actors":actors}):
            key=seat["seat_model"]("ai3")
            self.assertIs(key,native.NATIVE_ROUTE);self.assertEqual(seat["seat_model"]("ai4"),"old")
            self.assertIs(jobs["background_model"]("ai3","old"),key)
            self.assertEqual(jobs["background_model"]("ai4","old"),"old")
            self.assertIs(g["resolve_model_key"](key),key)
            with self.assertRaises(Changed):g["resolve_model_key"](str(key))
            pinned=g["model_snapshot"](key);g["ensure_model_unchanged"](key,pinned)
            native.set_home_selected(False);self.assertEqual(seat["seat_model"]("ai3"),"old")
            native.set_home_selected(True)
            with self.assertRaises(Changed):g["ensure_model_unchanged"](key,pinned)

    async def test_native_activity_stream_no_original_fallback(self):
        import ast
        from unittest.mock import Mock
        import jasper_agent_client as native
        tree=ast.parse((Path(__file__).parent/"ai_providers.py").read_text())
        node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_stream_ai_counted")
        scope={"with_current_device_context":lambda x:x,"resolve_model_key":Mock(side_effect=AssertionError("old route called")),
               "_stream_ai":Mock(side_effect=AssertionError("old provider called"))}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"ai_providers","exec"),scope)
        fn=scope[node.name];usage=types.ModuleType("usage_log");usage.kind_for_module=lambda caller:caller
        with patch.dict(sys.modules,{"usage_log":usage}),patch.object(native,"activity_chat",AsyncMock(return_value=("reply",[]))) as call:
            self.assertEqual([x async for x in fn("autonomy",[{"role":"user","content":"test"}],native.NATIVE_ROUTE,{})],["reply"])
            self.assertEqual(call.await_count,1)
            call.side_effect=native.NativeUnavailable("offline")
            with self.assertRaises(native.NativeUnavailable):
                [x async for x in fn("daily_diary",[],native.NATIVE_ROUTE,{})]
            self.assertEqual(call.await_count,2);scope["resolve_model_key"].assert_not_called();scope["_stream_ai"].assert_not_called()

    async def test_activity_wire_selected_and_no_attachments(self):
        import jasper_agent_client as native
        with patch.object(native,"home_selected",return_value=True),patch.object(native,"request",AsyncMock(return_value={"ok":True,"text":"done"})) as call:
            result=await native.activity_chat([{"role":"user","content":"write diary"}])
            self.assertEqual(result,("done",[]))
            self.assertEqual(call.await_args.args,("activity",))
            self.assertIs(call.await_args.kwargs["selected_mode"],True)
            with self.assertRaises(native.NativeUnavailable):await native.activity_chat([{"role":"user","content":"picture","attachments":[{}]}])
            self.assertEqual(call.await_count,1)


class NativeUsageReceiptTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_usage_complete_missing_invalid_and_zero(self):
        import jasper_agent_client as native
        import reply_usage
        usage={"inputTokens":14962,"outputTokens":28,"cachedReadTokens":10650,
               "cachedWriteTokens":0,"thoughtTokens":0,"totalTokens":25640}
        cases=[(usage,25612,10650,1), ({**usage,"cachedReadTokens":False},0,0,0),
               ({**usage,"totalTokens":14990},0,0,0), (None,0,0,0),
               ({"inputTokens":100,"outputTokens":5,"cachedReadTokens":0,
                 "cachedWriteTokens":10,"thoughtTokens":1,"totalTokens":115},110,0,1)]
        for payload,total,read,reported in cases:
            with self.subTest(payload=payload):
                meta={}
                response={"ok":True,"text":"ok","stopReason":"end_turn","usage":payload}
                with patch.object(native,"home_selected",return_value=True),patch.object(native,"request",AsyncMock(return_value=response)) as request:
                    answer,receipts=await native.home_chat([{"role":"user","content":"hi"}],"id",usage_meta=meta)
                    self.assertEqual((answer,receipts),("ok",[]))
                    request.assert_awaited_once()
                item=reply_usage.attachments(meta)[0]
                self.assertEqual((item["calls"],item["reported_calls"],item["cache_reported_calls"],
                                  item["input_tokens"],item["cache_read_tokens"]),(1,reported,reported,total,read))
                self.assertNotIn("raw",item)
    async def test_wire_only_exposes_numeric_usage(self):
        import jasper_agent_client as native
        usage={"inputTokens":10,"outputTokens":5,"cachedReadTokens":20,
               "cachedWriteTokens":1,"totalTokens":36}
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"sock")
            async def handle(r,w):
                await r.readline()
                w.write((json.dumps({"ok":True,"text":"ok","stopReason":"end_turn",
                                     "usage":{**usage,"not_usage":"PRIVATE"}})+"\n").encode())
                await w.drain();w.close();await w.wait_closed()
            server=await asyncio.start_unix_server(handle,path=path)
            try:
                with patch.object(native,"SOCKET",path):
                    result=await native.request("turn",request_id="id",text="hi")
                self.assertEqual(result["usage"],usage)
            finally:
                server.close();await server.wait_closed()


class NativeImageTest(unittest.IsolatedAsyncioTestCase):
    async def test_image_file_to_native_wire_and_scope(self):
        import base64
        from PIL import Image
        import jasper_agent_client as native
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            photo=root/"photo.png"
            Image.new("RGB",(32,24),"red").save(photo)
            media=types.ModuleType("ai_providers")
            for key in ("UPLOADS_DIR","CODEX_UPLOADS_DIR","ALBUM_IMAGES_DIR","SCREENSHOTS_DIR"):
                setattr(media,key,root)
            media._resolve_attachment_path=lambda ref: root/Path(ref).name
            path=str(root/"sock")
            received=[]
            async def handle(r,w):
                received.append(json.loads(await r.readline()))
                w.write(b'{"ok":true,"text":"ok","stopReason":"end_turn"}\n')
                await w.drain();w.close();await w.wait_closed()
            server=await asyncio.start_unix_server(handle,path=path)
            try:
                with patch.dict(sys.modules,{"ai_providers":media}),patch.object(native,"SOCKET",path),patch.object(native,"home_selected",return_value=True),patch.object(native,"home_model_choice",return_value=None):
                    msg={"role":"user","content":"看看","attachments":["/uploads/photo.png"]}
                    for scope in (None,"family"):
                        result,_=await native.home_chat([msg],"id-"+str(scope),family_room=scope)
                        self.assertEqual(result,"ok")
                        self.assertEqual(received[-1]["scope"],"private" if scope is None else "home_family")
                        self.assertIn("附图 1",received[-1]["text"])
                        img=received[-1]["images"][0]
                        self.assertEqual(img["mimeType"],"image/jpeg")
                        from io import BytesIO
                        with Image.open(BytesIO(base64.b64decode(img["data"]))) as decoded:
                            self.assertEqual(decoded.size,(32,24))
                            self.assertGreater(decoded.getpixel((5,5))[0],240)
                    for ref in ("https://example.org/image.jpg","/uploads/../private.jpg","/uploads/a.wav","/uploads/%2e%2e/a.jpg"):
                        with self.assertRaises(native.NativeUnavailable): native.validate_native_attachments([ref])
                    with tempfile.TemporaryDirectory() as outside:
                        other=Path(outside)/"private.png";Image.new("RGB",(4,4)).save(other)
                        (root/"symlink.png").symlink_to(other)
                        with self.assertRaises(native.NativeUnavailable): native._inline_image("/uploads/symlink.png")
                    self.assertEqual(len(received),2)
            finally:
                server.close();await server.wait_closed()


class NativeMomentActivityTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_moments_internal_local_images(self):
        import jasper_agent_client as native
        cfg=types.ModuleType("config");cfg.SETTINGS={native.HOME_ROUTE_KEY:True}
        image={"mimeType":"image/jpeg","data":"fixture"}
        with patch.dict(sys.modules,{"config":cfg}),patch.object(native,"_inline_image",return_value=image),patch.object(native,"request",AsyncMock(return_value={"ok":True,"text":"comment","stopReason":"end_turn"})) as call:
            post=[{"role":"user","content":"fixture","attachments":["/uploads/photo.jpg"]}]
            result=await native.activity_chat(post,moments=True)
            self.assertEqual(result,("comment",[]))
            self.assertEqual(call.await_args.kwargs["images"],[image])
            self.assertTrue(call.await_args.kwargs["moment_images"])
            self.assertIn("朋友圈附图 1",call.await_args.kwargs["text"])
            for bad,flag in [(post,False),([{"role":"user","content":"x","attachments":["/screenshots/a.jpg"]}],True),([{"role":"user","content":"x","attachments":["/uploads/../secret.jpg"]}],True),(post+post,True)]:
                with self.assertRaises(native.NativeUnavailable):await native.activity_chat(bad,moments=flag)
            self.assertEqual(call.await_count,1)
            await native.activity_chat([{"role":"user","content":"text"}],moments=True)
            self.assertNotIn("images",call.await_args.kwargs)
            self.assertNotIn("moment_images",call.await_args.kwargs)


class NativeWakeMonitorTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_phone_wake_attachment(self):
        import jasper_agent_client as native
        cfg=types.ModuleType("config");cfg.SETTINGS={native.HOME_ROUTE_KEY:True}
        capture={"role":"user","content":"fixture","_context":"autonomy_wake_monitor","attachments":["/screenshots/monitor_autonomy_wake_1798719209123456789.jpg"]}
        image={"mimeType":"image/jpeg","data":"fixture"}
        with patch.dict(sys.modules,{"config":cfg}),patch.object(native,"_inline_image",return_value=image),patch.object(native,"request",AsyncMock(return_value={"ok":True,"text":"ok"})) as call:
            self.assertEqual(await native.activity_chat([capture],wake_monitor=True),("ok",[]))
            self.assertTrue(call.await_args.kwargs["wake_images"])
            self.assertEqual(call.await_args.kwargs["images"],[image])
            for msg,flag in [(capture,False),(dict(capture,_context="history"),True),(dict(capture,attachments=["/screenshots/monitor_sentinel_patrol_1.jpg"]),True),(dict(capture,attachments=["/uploads/picture.jpg"]),True),(dict(capture,attachments=capture["attachments"]*2),True)]:
                with self.assertRaises(native.NativeUnavailable):await native.activity_chat([msg],wake_monitor=flag)
            self.assertEqual(call.await_count,1)
            await native.activity_chat([{"role":"user","content":"text"}],wake_monitor=True)
            self.assertNotIn("wake_images",call.await_args.kwargs)


class NativeVisualParityTest(unittest.IsolatedAsyncioTestCase):
    async def test_trusted_single_visual_and_receipt(self):
        import jasper_agent_client as n
        receipt={"inputTokens":10,"outputTokens":5,"cachedReadTokens":8,"cachedWriteTokens":2,"totalTokens":25}
        with patch.object(n,"home_selected",return_value=True),patch.object(n,"_inline_image",return_value={"mimeType":"image/jpeg","data":"fixture"}),patch.object(n,"_record_native_stats") as stats,patch.object(n,"request",AsyncMock(return_value={"ok":True,"text":"ok","usage":receipt})) as wire:
            for kind,ref,caller in [("manual","/screenshots/cam_check_phone_1.jpg","routes.chatroom"),("schedule","/screenshots/monitor_scheduled_monitor_2.jpg","routes.chatroom"),("sentinel","/screenshots/monitor_phone_wake_3.jpg","routes.chatroom"),("world","/uploads/travel/0123456789abcdef.png","world_window")]:
                msg={"role":"user","content":"fixture","attachments":[ref]}
                with self.assertRaises(n.NativeUnavailable):await n.activity_chat([msg],visual_caller=caller)
                n.mark_visual(msg,kind)
                with self.assertRaises(n.NativeUnavailable):await n.activity_chat([msg],visual_caller="unknown")
                with self.assertRaises(n.NativeUnavailable):await n.activity_chat([msg],visual_caller=caller,moments=True)
                with self.assertRaises(n.NativeUnavailable):await n.activity_chat([dict(msg,attachments=["/uploads/secret.jpg"])],visual_caller=caller)
                meta={}
                await n.activity_chat([msg],visual_caller=caller,usage_meta=meta)
                self.assertTrue(wire.await_args.kwargs["visual_images"])
                self.assertEqual(meta["_reply_usage"]["input_tokens"],20)
            self.assertEqual(wire.await_count,4)
            self.assertEqual(stats.call_count,4)

    async def test_fifo_cancellation_and_no_resend(self):
        import jasper_agent_client as n
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"sock")
            release=asyncio.Event();first=asyncio.Event();seen=[]
            async def handle(r,w):
                req=json.loads(await r.readline())
                seen.append(req["request_id"])
                if len(seen)==1:
                    first.set();await release.wait()
                w.write(b'{"ok":true,"text":"ok","stopReason":"end_turn"}\n')
                await w.drain();w.close();await w.wait_closed()
            server=await asyncio.start_unix_server(handle,path=path)
            try:
                with patch.object(n,"SOCKET",path),patch.object(n,"home_selected",return_value=True),patch.object(n,"home_model_choice",return_value=None),patch.object(n,"selection_revision",return_value=3),patch.object(n,"_HOME_QUEUE",asyncio.Lock()),patch.object(n,"_HOME_WAITERS",0):
                    def req(i):
                        return n.request("chat",request_id=i,text="fixture",selected_mode=True)
                    a=asyncio.create_task(req("a"));await first.wait()
                    b=asyncio.create_task(req("b"));await asyncio.sleep(0)
                    cancelled=asyncio.create_task(req("cancel"));await asyncio.sleep(0)
                    c=asyncio.create_task(req("c"));await asyncio.sleep(0)
                    cancelled.cancel()
                    with self.assertRaises(asyncio.CancelledError):await cancelled
                    release.set();await asyncio.gather(a,b,c)
                    self.assertEqual(seen,["a","b","c"])
            finally:
                server.close();await server.wait_closed()


    async def test_queued_stop_and_selection_change_never_send(self):
        import jasper_agent_client as n
        lock=asyncio.Lock();await lock.acquire()
        stop=asyncio.Event()
        rev=[1]
        with patch.object(n,"_HOME_QUEUE",lock),patch.object(n,"_HOME_WAITERS",0),patch.object(n,"home_selected",return_value=True),patch.object(n,"home_model_choice",return_value=None),patch.object(n,"selection_revision",side_effect=lambda:rev[0]),patch("asyncio.open_unix_connection",new=AsyncMock()) as wire:
            task=asyncio.create_task(n.activity_chat([{"role":"user","content":"fixture"}],cancel_event=stop))
            await asyncio.sleep(0)
            stop.set();lock.release()
            with self.assertRaises(n.NativeUnavailable):await task
            self.assertFalse(lock.locked())
            wire.assert_not_awaited()
            await lock.acquire()
            task=asyncio.create_task(n.request("chat",request_id="changed",text="fixture",selected_mode=True))
            await asyncio.sleep(0)
            rev[0]=2;lock.release()
            with self.assertRaises(n.NativeUnavailable):await task
            self.assertFalse(lock.locked())
            wire.assert_not_awaited()
