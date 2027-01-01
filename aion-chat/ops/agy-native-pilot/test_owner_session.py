import asyncio
import tempfile
import unittest
from pathlib import Path
from owner_session import Identity, Refused, SessionController

HOME=Identity("jasper","private","home",True)
TG=Identity("jasper","private","tg",True)

class Proc:
    returncode=None
    def terminate(self): self.returncode=0
    async def wait(self): return self.returncode
    def kill(self): self.returncode=-9

class Fake:
    def __init__(self,event,fail=False):
        self.proc=Proc(); self.event=event; self.calls=[]; self.fail=fail
    async def open(self,workspace): self.workspace=workspace
    async def prompt(self,text):
        self.calls.append(text)
        if self.fail: raise TimeoutError()
        self.event({"sessionUpdate":"agent_thought_chunk","content":{"type":"text","text":"PRIVATE_THOUGHT"}})
        self.event({"sessionUpdate":"tool_call","rawInput":{"secret":"NOT_REPLY"}})
        self.event({"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"ok"}})
        return {"stopReason":"end_turn"}

class Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name)
        self.agents=[]; self.fail=False
        async def connect(event):
            f=Fake(event,self.fail); self.agents.append(f); return f
        self.connect=connect
        self.b=SessionController(self.root/"claims.sqlite",self.connect,self.root)
    async def asyncTearDown(self):
        await self.b.close(); self.temp.cleanup()
    async def test_owner_private_only(self):
        for identity in [Identity("cloudy","private","home",True),Identity("jasper","big_group","tg",True),Identity("jasper","private","tg",False),Identity("jasper","private","other",True)]:
            with self.assertRaisesRegex(Refused,"owner_private_jasper_only"):
                await self.b.turn(identity,"1","hello")
        self.assertEqual([],self.agents)
    async def test_cross_surface_same_agent_and_visible_only(self):
        self.assertEqual(await self.b.turn(HOME,"1","hello"),{"text":"ok","stopReason":"end_turn"})
        await self.b.turn(TG,"1","next")
        self.assertEqual(len(self.agents),1); self.assertEqual(self.agents[0].calls,["hello","next"])
    async def test_duplicate_and_restart(self):
        await self.b.turn(TG,"125","hello")
        with self.assertRaisesRegex(Refused,"already_claimed"): await self.b.turn(TG,"125","hello")
        await self.b.close()
        self.b=SessionController(self.root/"claims.sqlite",self.connect,self.root)
        with self.assertRaisesRegex(Refused,"already_claimed"): await self.b.turn(TG,"125","hello")
        self.assertEqual(len(self.agents),1)
    async def test_uncertain_failure_no_retry(self):
        self.fail=True
        with self.assertRaises(TimeoutError): await self.b.turn(HOME,"1","hello")
        with self.assertRaisesRegex(Refused,"session_reset_required"): await self.b.turn(HOME,"2","again")
        await self.b.reset(HOME)
        with self.assertRaisesRegex(Refused,"already_claimed"): await self.b.turn(HOME,"1","hello")
        self.assertEqual(len(self.agents),1)
    async def test_concurrent_turn_refused(self):
        async with self.b.lock:
            with self.assertRaisesRegex(Refused,"agent_busy"): await self.b.turn(TG,"2","hello")
    async def test_invalid_turn_no_agent(self):
        with self.assertRaisesRegex(Refused,"invalid_turn"): await self.b.turn(HOME,"../foo","hello")
        self.assertEqual([],self.agents)
    async def test_family_session_replaced_on_scope_switch(self):
        family1=Identity("jasper","home_family","home",True,"a"*64)
        family2=Identity("jasper","home_family","home",True,"b"*64)
        await self.b.turn(HOME,"private1","private")
        await self.b.turn(family1,"group1","group-a",contextual=True)
        self.assertEqual(self.agents[0].proc.returncode,0)
        await self.b.turn(family1,"group2","same room",contextual=True)
        await self.b.turn(family2,"group3","group-b",contextual=True)
        await self.b.turn(TG,"private2","private tg")
        self.assertEqual([a.calls for a in self.agents],[["private"],["group-a","same room"],["group-b"],["private tg"]])
        self.assertEqual([a.proc.returncode for a in self.agents[:-1]],[0,0,0])
    async def test_family_rejects_tg_nonowner_and_bad_key(self):
        for identity in [Identity("jasper","home_family","tg",True,"a"*64),
                         Identity("jasper","home_family","home",False,"a"*64),
                         Identity("jasper","home_family","home",True,"bad"),
                         Identity("jasper","private","home",True,"a"*64)]:
            with self.assertRaisesRegex(Refused,"owner_private_jasper_only"):
                await self.b.turn(identity,"1","text",contextual=True)
        with self.assertRaisesRegex(Refused,"owner_private_jasper_only"):
            await self.b.turn(Identity("jasper","home_family","home",True,"a"*64),"1","text")
        self.assertEqual([],self.agents)

    async def test_turn_usage_allowlist_and_no_stale_receipt(self):
        values={"inputTokens":14962,"outputTokens":28,"cachedReadTokens":10650,
                "cachedWriteTokens":0,"thoughtTokens":0,"totalTokens":25640}
        from unittest.mock import patch
        original=Fake.prompt
        async def prompt(agent,text):
            reply=await original(agent,text)
            if text=="real":
                reply["usage"]={**values,"private":"must not escape"}
            elif text=="bad":
                reply["usage"]={**values,"cachedReadTokens":True}
            return reply
        with patch.object(Fake,"prompt",prompt):
            reply=await self.b.turn(HOME,"r1","real")
            self.assertEqual(reply,{"text":"ok","stopReason":"end_turn","usage":values})
            self.assertNotIn("usage",await self.b.turn(HOME,"r2","missing"))
            self.assertNotIn("usage",await self.b.turn(HOME,"r3","bad"))
            self.assertEqual(self.agents[0].calls,["real","missing","bad"])

if __name__=="__main__": unittest.main()


class NativeImageTest(unittest.IsolatedAsyncioTestCase):
    async def test_capability_and_exact_acp_blocks(self):
        from unittest.mock import AsyncMock
        from pilot import NativeAgent, ACPError
        import base64
        a=NativeAgent(Proc(),lambda update:None)
        a._request=AsyncMock(side_effect=[{"protocolVersion":1,"agentCapabilities":{"promptCapabilities":{"image":True}}},{"sessionId":"s"},{"stopReason":"end_turn"}])
        await a.open(Path("/tmp"))
        images=[{"mimeType":"image/jpeg","data":base64.b64encode(b"\xff\xd8\xffsample\xff\xd9").decode()}]
        await a.prompt("看看",images=images)
        self.assertEqual(a._request.await_args.args,("session/prompt",{"sessionId":"s","prompt":[{"type":"text","text":"看看"},{"type":"image",**images[0]}]}))
        a.supports_images=False
        before=a._request.await_count
        with self.assertRaisesRegex(ACPError,"native_image_unsupported"):
            await a.prompt("看看",images=images)
        self.assertEqual(a._request.await_count,before)

    async def test_selected_owner_chat_only_and_no_retry(self):
        from local_agent import LocalAgent
        import base64
        class VisionFake(Fake):
            supports_images=True
            async def prompt(self,text,*,images=None):
                self.images=images
                return await super().prompt(text)
        images=[{"mimeType":"image/jpeg","data":base64.b64encode(b"\xff\xd8\xffsample\xff\xd9").decode()}]
        seen=[]
        async def connect(event):
            fake=VisionFake(event);seen.append(fake);return fake
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            ctl=SessionController(path/"claims.sqlite",connect,path)
            api=LocalAgent(ctl)
            req={"op":"chat","actor":"jasper","scope":"private","origin":"home","owner_verified":True,"selected_mode":True,"request_id":"photo","text":"看看","images":images}
            try:
                for change in ({"origin":"tg"},{"owner_verified":False},{"op":"activity","scope":"home_activity"},{"images":[{"mimeType":"image/jpeg","data":"bad"}]}):
                    with self.assertRaises(Refused): await api.dispatch(dict(req,**change))
                self.assertEqual(seen,[])
                ans=await api.dispatch(req)
                self.assertEqual(ans["text"],"ok")
                self.assertEqual(seen[0].images,images)
                with self.assertRaisesRegex(Refused,"already_claimed"):await api.dispatch(req)
                self.assertEqual(seen[0].calls,["看看"])
                seen[0].supports_images=False
                with self.assertRaisesRegex(Refused,"native_image_unsupported"):await api.dispatch(dict(req,request_id="no-vision"))
                self.assertFalse(ctl.failed)
                self.assertEqual(seen[0].calls,["看看"])
            finally:
                await ctl.close()


class NativeMomentImageTest(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_moments_image_and_session_isolation(self):
        from local_agent import LocalAgent
        import base64
        class VisionFake(Fake):
            supports_images=True
            async def prompt(self,text,*,images=None):
                self.images=images
                return await super().prompt(text)
        images=[{"mimeType":"image/jpeg","data":base64.b64encode(b"\xff\xd8\xfftest\xff\xd9").decode()}]
        seen=[]
        async def connect(event):
            fake=VisionFake(event);seen.append(fake);return fake
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);ctl=SessionController(path/"claims.sqlite",connect,path);api=LocalAgent(ctl)
            req={"op":"activity","actor":"jasper","scope":"home_moments","origin":"home","owner_verified":False,"selected_mode":True,"request_id":"post","text":"fixture","images":images}
            try:
                for change in ({"origin":"tg"},{"scope":"home_activity"},{"owner_verified":True},{"actor":"other"},{"selected_mode":False},{"op":"chat"},{"memory_tools":True},{"images":[]},{"images":[{"mimeType":"image/jpeg","data":"bad"}]}):
                    with self.assertRaises(Refused):await api.dispatch(dict(req,**change))
                self.assertEqual(seen,[])
                self.assertEqual((await api.dispatch(req))["text"],"ok")
                self.assertEqual(seen[0].images,images)
                with self.assertRaisesRegex(Refused,"already_claimed"):await api.dispatch(req)
                await api.dispatch(dict(req,request_id="post2"))
                self.assertEqual(len(seen),2)
                self.assertEqual(seen[0].proc.returncode,0)
            finally:await ctl.close()


class NativeWakeImageTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_phone_wake_scope_single_image(self):
        from local_agent import LocalAgent
        import base64
        class VisionFake(Fake):
            supports_images=True
            async def prompt(self,text,*,images=None):
                self.images=images
                return await super().prompt(text)
        image={"mimeType":"image/jpeg","data":base64.b64encode(b"\xff\xd8\xfftest\xff\xd9").decode()}
        seen=[]
        async def connect(event):
            f=VisionFake(event);seen.append(f);return f
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);ctl=SessionController(path/"claims.sqlite",connect,path);api=LocalAgent(ctl)
            q={"op":"activity","actor":"jasper","scope":"home_wake","origin":"home","owner_verified":False,"selected_mode":True,"request_id":"wake","text":"fixture","images":[image]}
            try:
                for change in ({"origin":"tg"},{"scope":"home_activity"},{"owner_verified":True},{"actor":"other"},{"selected_mode":False},{"op":"chat"},{"memory_tools":True},{"images":[]},{"images":[image,image]}):
                    with self.assertRaises(Refused):await api.dispatch(dict(q,**change))
                self.assertEqual(seen,[])
                self.assertEqual((await api.dispatch(q))["text"],"ok")
                self.assertEqual(seen[0].images,[image])
                with self.assertRaisesRegex(Refused,"already_claimed"):await api.dispatch(q)
                await api.dispatch(dict(q,request_id="wake2"))
                self.assertEqual(len(seen),2)
                self.assertEqual(seen[0].proc.returncode,0)
            finally:await ctl.close()


class NativeVisualImageTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_visual_scope_single_image(self):
        from local_agent import LocalAgent
        import base64
        class VisionFake(Fake):
            supports_images=True
            async def prompt(self,text,*,images=None):
                self.images=images
                return await super().prompt(text)
        image={"mimeType":"image/jpeg","data":base64.b64encode(b"\xff\xd8\xfftest\xff\xd9").decode()}
        seen=[]
        async def connect(event):
            f=VisionFake(event);seen.append(f);return f
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);ctl=SessionController(path/"claims.sqlite",connect,path);api=LocalAgent(ctl)
            q={"op":"activity","actor":"jasper","scope":"home_visual","origin":"home","owner_verified":False,"selected_mode":True,"request_id":"wake","text":"fixture","images":[image]}
            try:
                for change in ({"origin":"tg"},{"scope":"home_activity"},{"owner_verified":True},{"actor":"other"},{"selected_mode":False},{"op":"chat"},{"memory_tools":True},{"images":[]},{"images":[image,image]}):
                    with self.assertRaises(Refused):await api.dispatch(dict(q,**change))
                self.assertEqual(seen,[])
                self.assertEqual((await api.dispatch(q))["text"],"ok")
                self.assertEqual(seen[0].images,[image])
                with self.assertRaisesRegex(Refused,"already_claimed"):await api.dispatch(q)
                await api.dispatch(dict(q,request_id="wake2"))
                self.assertEqual(len(seen),2)
                self.assertEqual(seen[0].proc.returncode,0)
            finally:await ctl.close()

class TGSharedTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=Test.asyncSetUp
    asyncTearDown=Test.asyncTearDown
    async def test_tg_shared_fresh_sessions(self):
        from unittest.mock import patch
        async def select(agent,model):agent.model=model
        def models(agent):return {"current":agent.model}
        shared=Identity("jasper","tg_shared","tg",False,None,True)
        await self.b.turn(HOME,"home1","private data")
        with patch.object(Fake,"select_model",select,create=True),patch.object(Fake,"models",models,create=True):
            for i in range(2):
                await self.b.turn(shared,"shared"+str(i),"group message",contextual=True,model_choice="native-test")
        self.assertEqual([a.calls for a in self.agents],[["private data"],["group message"],["group message"]])
        with self.assertRaises(Refused):
            await self.b.turn(shared,"mem","group",contextual=True,model_choice="native-test",memory_callback=lambda _: "private")
        with self.assertRaises(Refused):
            await self.b.turn(shared,"img","group",contextual=True,model_choice="native-test",images=[{"mimeType":"image/jpeg","data":"bad"}])
        with self.assertRaises(Refused):
            await self.b.turn(Identity("connor","tg_shared","tg",False,None,True),"bad","group",contextual=True,model_choice="native-test")

class TGSharedDispatch(unittest.IsolatedAsyncioTestCase):
    async def test_shared_turn_timeout_and_no_owner_callback(self):
        from local_agent import LocalAgent
        from unittest.mock import AsyncMock,patch
        class Controller:
            def _auth(self,i):assert i.scope=="tg_shared" and i.owner_verified is False
            async def turn(self,*args,**kwargs):
                assert kwargs["model_choice"]=="native-test" and "memory_callback" not in kwargs
                return {"text":"reply","stopReason":"end_turn"}
        a=LocalAgent(Controller())
        req={"op":"tg_shared","actor":"jasper","scope":"tg_shared","origin":"tg","owner_verified":False,"request_id":"id","text":"group","selected_mode":True,"model_choice":"native-test"}
        calls=[]
        async def wait_for(coro,timeout):
            calls.append(timeout);return await coro
        with patch("local_agent.asyncio.wait_for",wait_for):
            assert (await a.dispatch(req))["text"]=="reply"
        assert calls==[85]
        with self.assertRaises(Refused):await a.dispatch({**req,"memory_tools":True})
