import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from owner_session import SessionController
from local_agent import LocalAgent, MAX_LINE
from test_owner_session import Fake

class LocalTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)
        self.agents=[]
        async def connect(event):
            f=Fake(event); self.agents.append(f); return f
        self.ctl=SessionController(self.path/"claims.sqlite",connect,self.path)
        self.api=LocalAgent(self.ctl,peer_uid=os.getuid())
        self.socket=self.path/"test.sock"
        self.server=await asyncio.start_unix_server(self.api.handle,path=str(self.socket),limit=MAX_LINE)
    async def asyncTearDown(self):
        self.server.close(); await self.server.wait_closed()
        await self.ctl.close(); self.temp.cleanup()
    async def request(self,data):
        r,w=await asyncio.open_unix_connection(str(self.socket))
        w.write((json.dumps(data)+"\n").encode()); await w.drain()
        result=json.loads(await r.readline())
        w.close(); await w.wait_closed()
        return result
    def req(self,op,**values):
        return dict(op=op,actor="jasper",scope="private",origin="home",owner_verified=True,**values)
    async def test_default_disabled_no_agent(self):
        self.assertEqual((await self.request({"op":"status"}))["state"],"disabled")
        self.assertEqual((await self.request(self.req("turn",request_id="1",text="hello")))["error"],"agent_disabled")
        self.assertEqual(len(self.agents),0)
    async def test_peer_credential(self):
        self.api.peer_uid=os.getuid()+1
        self.assertEqual((await self.request({"op":"status"}))["error"],"peer_denied")
    async def test_explicit_enable_and_disable(self):
        self.assertTrue((await self.request(self.req("enable")))["ok"])
        self.assertEqual(len(self.agents),0)
        self.assertEqual((await self.request(self.req("turn",request_id="1",text="hello")))["text"],"ok")
        self.assertTrue((await self.request(self.req("disable")))["ok"])
        self.assertEqual((await self.request(self.req("turn",request_id="2",text="hello")))["error"],"agent_disabled")
        self.assertEqual(len(self.agents),1)
    async def test_no_group_or_nonowner_enable(self):
        for key,val in [("scope","big_group"),("owner_verified",False),("actor","cloudy")]:
            data=self.req("enable");data[key]=val
            self.assertEqual((await self.request(data))["error"],"owner_private_jasper_only")
    async def test_no_model_or_arbitrary_parameters(self):
        self.assertEqual((await self.request({**self.req("enable"),"model":"x"}))["error"],"invalid_request")
        self.assertEqual(len(self.agents),0)

if __name__=="__main__": unittest.main()


class ContextualTest(LocalTest):
    async def test_native_context_bounded_and_manual_limit_preserved(self):
        await self.request(self.req("enable")); large="记忆"*10000
        self.assertEqual((await self.request(self.req("turn",request_id="large",text=large)))["error"],"invalid_turn")
        self.assertEqual((await self.request(self.req("chat",request_id="large",text=large)))["text"],"ok")
        self.assertEqual(self.agents[0].calls,[large])
        self.assertEqual((await self.request(self.req("chat",request_id="large",text=large)))["error"],"already_claimed")
        self.assertEqual((await self.request(self.req("chat",request_id="too-big",text="x"*131073)))["error"],"invalid_turn")
    async def test_contextual_owner_only(self):
        await self.request(self.req("enable")); d=self.req("chat",request_id="1",text="private")
        d["scope"]="big_group";self.assertEqual((await self.request(d))["error"],"owner_private_jasper_only")

class FamilySocketTest(LocalTest):
    async def test_family_real_socket_and_invalid_scope(self):
        await self.request(self.req("enable"))
        d=self.req("chat",request_id="group1",text="family")
        d.update(scope="home_family",room_key="a"*64)
        self.assertEqual((await self.request(d))["text"],"ok")
        self.assertEqual((await self.request({**d,"request_id":"bad","origin":"tg"}))["error"],"owner_private_jasper_only")
        self.assertEqual((await self.request({**d,"request_id":"bad","room_key":"bad"}))["error"],"owner_private_jasper_only")
        self.assertEqual((await self.request({**self.req("enable"),"scope":"home_family","room_key":"a"*64}))["error"],"invalid_request")
        self.assertEqual((await self.request({**d,"request_id":"group2","room_key":"b"*64}))["text"],"ok")
        self.assertEqual([a.calls for a in self.agents],[["family"],["family"]])
        self.assertEqual(self.agents[0].proc.returncode,0)
