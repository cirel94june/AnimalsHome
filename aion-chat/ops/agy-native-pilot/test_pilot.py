import asyncio
import json
from pathlib import Path
import unittest
from pilot import ACPError, NativeAgent


class Input:
    def __init__(self, process):
        self.p = process
    def write(self, data):
        request = json.loads(data)
        self.p.sent.append(request)
        method = request.get('method')
        if method == 'initialize':
            self.p.reply(request, {'protocolVersion': self.p.version})
        if method == 'session/new':
            self.p.reply(request, {'sessionId': 'native-1'})
        if method == 'session/prompt':
            if self.p.hang:
                return
            self.p.queue.put_nowait({'jsonrpc':'2.0','id':990,'method':'session/request_permission','params':{}})
            for session in ('foreign', 'native-1'):
                self.p.queue.put_nowait({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':session,'update':{'sessionUpdate':'tool_call','title':session}}})
            self.p.reply(request, {'stopReason': 'end_turn'})
    async def drain(self):
        pass


class Fake:
    def __init__(self, version=1, hang=False):
        self.version, self.hang = version, hang
        self.queue = asyncio.Queue()
        self.sent = []
        self.stdin = Input(self)
        self.stdout = self
    def reply(self, request, result):
        self.queue.put_nowait({'jsonrpc':'2.0','id':request['id'],'result':result})
    async def readline(self):
        return (json.dumps(await self.queue.get())+'\n').encode()


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_native_session_is_reused_and_tools_visible(self):
        p, events = Fake(), []
        a = NativeAgent(p, events.append)
        await a.open(Path('/tmp/pilot'))
        await a.prompt('first')
        await a.prompt('second')
        self.assertEqual([m['method'] for m in p.sent if 'method' in m], ['initialize','session/new','session/prompt','session/prompt'])
        self.assertEqual([m['params']['sessionId'] for m in p.sent if m.get('method')=='session/prompt'], ['native-1']*2)
        self.assertEqual([e['title'] for e in events if 'title' in e], ['native-1']*2)
        self.assertEqual([m['result']['outcome']['outcome'] for m in p.sent if m.get('id')==990], ['cancelled']*2)
    async def test_timeout_no_retry(self):
        p = Fake(hang=True)
        a = NativeAgent(p, lambda e:None, timeout=.02)
        await a.open(Path('/tmp/pilot'))
        with self.assertRaises(asyncio.TimeoutError):
            await a.prompt('one')
        with self.assertRaises(ACPError):
            await a.prompt('two')
        self.assertEqual(sum(m.get('method')=='session/prompt' for m in p.sent),1)
    async def test_bad_version_stops_before_session(self):
        p = Fake(version=9)
        a = NativeAgent(p, lambda e:None)
        with self.assertRaises(ACPError):
            await a.open(Path('/tmp/pilot'))
        self.assertEqual(len(p.sent),1)
        self.assertTrue(a.failed)

if __name__ == '__main__':
    unittest.main()
