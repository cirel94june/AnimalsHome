import asyncio
import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,Mock,patch
import browser_service as b
from browser_pilot import Policy,PilotError,Resource

P=Policy(['example.org'])
URL='https://example.org/'
SETTINGS={'protected_hosts':['private.example'],'protected_ips':['192.0.2.1']}


class SocketTests(unittest.IsolatedAsyncioTestCase):
    def test_frames_and_duplicate_keys(self):
        self.assertEqual(b.read_message(io.BytesIO(b.encode({'url':URL},4096)),4096),{'url':URL})
        for data in (b'\0\0\0\0',b'\0\0\xff\xff',b'\0\0\0\x05x'):
            with self.assertRaises(PilotError): b.read_message(io.BytesIO(data),4096)
        with self.assertRaises(PilotError):b.decode(b'{"url":"a","url":"b"}')

    def test_broker_rejects_unapproved_requests(self):
        fetch=Mock(return_value=Resource(200,'text/html',b'page'))
        for msg in ({'url':URL,'method':'POST'},{'url':'https://private.example/','method':'GET'},
                    {'url':URL,'method':'GET','cookie':'secret'}):
            with self.assertRaises(PilotError):b.broker(msg,P,SETTINGS,fetch=fetch)
        fetch.assert_not_called()
        r=b.broker({'url':URL,'method':'GET'},P,SETTINGS,fetch=fetch)
        self.assertEqual(base64.b64decode(r['body']),b'page')
        self.assertEqual(fetch.call_args.kwargs,SETTINGS)

    async def test_render_requires_sandbox_and_exact_request(self):
        call=AsyncMock(return_value={'ok':True,'status':200,'content_type':'text/html','body':'cGFnZQ=='})
        async def engine(url,**kw):
            self.assertTrue(kw['sandbox'])
            self.assertEqual(kw['executable_path'],b.EXECUTABLE)
            self.assertEqual((await kw['fetch'](url,'GET')).body,b'page')
            return {'url':url,'title':'test','text':'page','links':[],'screenshot':b'image'}
        engine=AsyncMock(side_effect=engine)
        with self.assertRaises(PilotError):
            await b.render_request({'url':URL,'screenshot':False,'sandbox':False},P,call=call,engine=engine)
        engine.assert_not_awaited()
        r=await b.render_request({'url':URL,'screenshot':True},P,call=call,engine=engine)
        self.assertEqual(base64.b64decode(r['screenshot']),b'image')
        self.assertEqual(call.call_args.args[:2],(b.BROKER_SOCKET,{'url':URL,'method':'GET'}))

    async def test_actual_unix_socket_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'s')
            async def handler(reader,writer):
                n=int.from_bytes(await reader.readexactly(4),'big')
                self.assertEqual(b.decode(await reader.readexactly(n)),{'url':URL})
                writer.write(b.encode({'ok':True,'title':'example'},4096))
                await writer.drain()
                writer.close()
                await writer.wait_closed()
            server=await asyncio.start_unix_server(handler,path)
            async with server:
                r=await b.exchange(path,{'url':URL},4096,timeout=2)
                self.assertEqual(r['title'],'example')

    async def test_close_reset_preserves_explicit_reply_or_read_error(self):
        for message in ({'ok':False,'error':'rejected'}, {'ok':True,'title':'example'}, None):
            reader=asyncio.StreamReader()
            if message is not None:
                reader.feed_data(b.encode(message,4096))
            else:
                reader.set_exception(ConnectionResetError('read failed'))
            writer=Mock()
            writer.drain=AsyncMock()
            writer.wait_closed=AsyncMock(side_effect=ConnectionResetError('close failed'))
            with patch.object(asyncio,'open_unix_connection',new=AsyncMock(return_value=(reader,writer))):
                if message is None:
                    with self.assertRaisesRegex(ConnectionResetError,'read failed'):
                        await b.exchange('socket',{'url':URL},4096,timeout=2)
                elif not message['ok']:
                    with self.assertRaises(b.Rejected):
                        await b.exchange('socket',{'url':URL},4096,timeout=2)
                else:
                    self.assertEqual(await b.exchange('socket',{'url':URL},4096,timeout=2),message)
            writer.close.assert_called_once()

    async def test_socket_reply_over_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'s')
            async def handler(reader,writer):
                n=int.from_bytes(await reader.readexactly(4),'big')
                await reader.readexactly(n)
                writer.write((5000).to_bytes(4,'big'))
                await writer.drain()
                writer.close()
                await writer.wait_closed()
            server=await asyncio.start_unix_server(handler,path)
            async with server:
                with self.assertRaises(PilotError): await b.exchange(path,{'url':URL},4096,timeout=2)
