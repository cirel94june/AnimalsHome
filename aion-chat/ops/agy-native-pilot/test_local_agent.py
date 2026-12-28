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

class MemoryRoundTripTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_unix_owner_callback_one_prompt(self):
        import sys,importlib.util
        from pilot import NativeAgent
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);workspace=root/"workspace";workspace.mkdir()
            fake=root/"fake_acp.py"
            fake.write_text("""
import json,sys,subprocess
def emit(obj): print(json.dumps({"jsonrpc":"2.0",**obj}),flush=True)
def call(p,obj):
 p.stdin.write(json.dumps({"jsonrpc":"2.0",**obj})+"\\n");p.stdin.flush();return json.loads(p.stdout.readline())
mcp=None
for line in sys.stdin:
 d=json.loads(line);m=d.get("method")
 if m=="initialize":emit({"id":d["id"],"result":{"protocolVersion":1}})
 elif m=="session/new":
  s=d["params"]["mcpServers"][0]
  mcp=subprocess.Popen([s["command"],*s["args"]],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
  init=call(mcp,{"id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}})
  assert "tools" in init["result"]["capabilities"]
  tools=call(mcp,{"id":2,"method":"tools/list"})
  assert [x["name"] for x in tools["result"]["tools"]]==["memory_search"]
  pre=call(mcp,{"id":3,"method":"tools/call","params":{"name":"memory_search","arguments":{"query":"before owner turn"}}})
  assert pre["result"]["isError"]
  emit({"id":d["id"],"result":{"sessionId":"s"}})
 elif m=="session/prompt":
  bad=call(mcp,{"id":4,"method":"tools/call","params":{"name":"memory_search","arguments":{"query":"q","actor":"other"}}})
  assert bad["result"]["isError"]
  a=call(mcp,{"id":5,"method":"tools/call","params":{"name":"memory_search","arguments":{"query":"alpha"}}})
  b=call(mcp,{"id":6,"method":"tools/call","params":{"name":"memory_search","arguments":{"query":"beta"}}})
  c=call(mcp,{"id":7,"method":"tools/call","params":{"name":"memory_search","arguments":{"query":"over budget"}}})
  assert a["result"]["content"][0]["text"]=="mock alpha" and b["result"]["content"][0]["text"]=="mock beta" and c["result"]["isError"]
  emit({"method":"session/update","params":{"sessionId":"s","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"owner reply"}}}})
  emit({"id":d["id"],"result":{"stopReason":"end_turn"}})
""")
            connects=[]
            async def connect(event):
                env=dict(os.environ,HOME=str(root))
                proc=await asyncio.create_subprocess_exec(sys.executable,str(fake),env=env,
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                connects.append(proc)
                return NativeAgent(proc,event,timeout=15)
            ctl=SessionController(root/"claims.sqlite",connect,workspace)
            api=LocalAgent(ctl,peer_uid=os.getuid())
            srv=await asyncio.start_unix_server(api.handle,path=str(root/"broker.sock"),limit=MAX_LINE)
            client_path=Path(__file__).resolve().parents[2]/"jasper_agent_client.py"
            spec=importlib.util.spec_from_file_location("home_native_testclient",client_path)
            client=importlib.util.module_from_spec(spec);spec.loader.exec_module(client)
            client.SOCKET=str(root/"broker.sock")
            calls=[]
            async def lookup(query):calls.append(query);return "mock "+query
            try:
                self.assertEqual((await client.request("enable"))["state"],"enabled")
                with self.assertRaises(ValueError):await client.request("chat",origin="tg",request_id="tg",text="bad",lookup=lookup)
                result=await client.request("chat",request_id="m1",text="owner",lookup=lookup,family_room="family")
                self.assertEqual(result["text"],"owner reply")
                self.assertEqual(calls,["alpha","beta"]);self.assertEqual(len(connects),1)
                # Unrelated same-UID process cannot query the live relay path.
                from pilot import memory_socket_lookup
                denied=await asyncio.to_thread(memory_socket_lookup,ctl.memory.path,"not descendant")
                self.assertFalse(denied["ok"])
                self.assertEqual(calls,["alpha","beta"])
            finally:
                srv.close();await srv.wait_closed();await ctl.close()
                self.assertFalse(list(workspace.glob(".agy-memory-*")))


class SelectedModeTest(LocalTest):
    async def test_persisted_selection_allows_activity_after_service_restart(self):
        self.assertEqual((await self.request({"op":"status"}))["state"],"disabled")
        d=self.req("activity",request_id="diary1",text="write diary")
        d.update(scope="home_activity",owner_verified=False,selected_mode=True)
        self.assertEqual((await self.request(d))["text"],"ok")
        self.assertEqual((await self.request({**d,"request_id":"activity2","text":"daily activity"}))["text"],"ok")
        self.assertEqual([a.calls for a in self.agents],[["write diary"],["daily activity"]])
        self.assertEqual(self.agents[0].proc.returncode,0)
        self.assertEqual((await self.request(d))["error"],"already_claimed")
    async def test_activity_cannot_be_tg_or_unselected(self):
        d=self.req("activity",request_id="bad",text="no")
        d.update(scope="home_activity",owner_verified=False,selected_mode=True)
        for invalid in [dict(d,origin="tg"),dict(d,owner_verified=True),dict(d,actor="cloudy"),dict(d,selected_mode=False),dict(d,memory_tools=True)]:
            result=await self.request(invalid)
            self.assertFalse(result["ok"])
        self.assertEqual([],self.agents)
        self.assertEqual((await self.request({"op":"status"}))["state"],"disabled")
