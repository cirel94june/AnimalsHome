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
