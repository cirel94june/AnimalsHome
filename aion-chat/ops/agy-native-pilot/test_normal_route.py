import os, sys, types, unittest, importlib.util
from pathlib import Path
from unittest.mock import AsyncMock
from fastapi import FastAPI, HTTPException
import httpx
base=Path(os.environ.get('AGY_HOME_CANDIDATE_DIR',str(Path(__file__).resolve().parents[2]))).resolve()
sys.path.insert(0,str(base))
import jasper_agent_client as client
# Auth stays in real existing gateway; simulate only authenticated identity results.
route_pkg=types.ModuleType('routes'); route_pkg.__path__=[]; sys.modules['routes']=route_pkg
bot=types.ModuleType('routes.tg_shared_bot'); sys.modules[bot.__name__]=bot
async def actor(request):
    if request.headers.get('x-test-actor') is None: raise HTTPException(403)
    return request.headers['x-test-actor']
def scope(d):
    if d['chat_id']!='100' or d['sender_id']!='100':raise HTTPException(403)
bot._bot=actor;bot._check_scope=scope
owner=types.ModuleType('routes.tg_shared_owner');sys.modules[owner.__name__]=owner
async def check_owner(request,**kw):
    if request.headers.get('x-test-owner')!='1':raise HTTPException(403)
owner._owner=check_owner
limits=types.ModuleType('request_limits');sys.modules['request_limits']=limits
async def read_body_limited(request,size):
    content=await request.body()
    if len(content)>size:raise HTTPException(413)
    return content
limits.read_body_limited=read_body_limited
spec=importlib.util.spec_from_file_location('routes.jasper_agent',base/'routes'/'jasper_agent.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
app=FastAPI();app.include_router(m.router)
class Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://example.invalid')
        self.mock=AsyncMock(return_value={'ok':True,'text':'ok','stopReason':'end_turn'});client.request=self.mock
        self.d={'op':'chat','chat_kind':'private','chat_id':'100','sender_id':'100','message_id':'1','text':'x'*20000}
    async def asyncTearDown(self):await self.http.aclose()
    async def req(self,d=None,actor='jasper'):
        return await self.http.post('/api/outing/tg-jasper-agent',json=d or self.d,headers={'x-test-actor':actor} if actor else {})
    async def test_native_context_owner(self):
        r=await self.req();self.assertEqual(r.status_code,200);self.mock.assert_awaited_once_with('chat',origin='tg',request_id='1',text=self.d['text'])
    async def test_private_identity(self):
        for d,a in [(self.d,'cloudy'),(self.d,None),({**self.d,'sender_id':'101'},'jasper'),({**self.d,'chat_kind':'big_group'},'jasper')]:self.assertEqual((await self.req(d,a)).status_code,403)
        self.mock.assert_not_awaited()
    async def test_manual_limit_and_context_limit(self):
        self.assertEqual((await self.req({**self.d,'op':'turn'})).status_code,400)
        self.assertEqual((await self.req({**self.d,'text':'x'*131073})).status_code,400)
        self.mock.assert_not_awaited()
    async def test_debug_home_page_cannot_submit_contextual_chat(self):
        r=await self.http.post('/api/jasper-agent',json={'op':'chat','request_id':'a'*32,'text':'normal'},headers={'x-test-owner':'1'});self.assertEqual(r.status_code,400);self.mock.assert_not_awaited()

if __name__=='__main__': unittest.main()
