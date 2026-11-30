"""Disposable DB integration: browser, old extractor, cached sharing and screenshots."""
import asyncio
import base64
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,Mock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import browsing_browser as adapter
import browsing_room as room
from browser_pilot import Policy,PilotError
from routes.browsing_room import router

URL='https://example.org/'
TEXT='A publicly readable article with enough text. '*5
JPEG=b'\xff\xd8example screenshot\xff\xd9'

class BrowserIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=room.Store(Path(tmp.name)/'test.db')
        await self.store.init()
        self.public=patch.object(room,'public_url',side_effect=lambda u:u)
        self.public.start()
        self.addCleanup(self.public.stop)
        self.browser=Mock()
        self.browser.accepts.return_value=True
        self.browser.read=AsyncMock(return_value={'url':URL,'title':'Example','raw_content':TEXT,'screenshot':JPEG})
        self.extract=AsyncMock(return_value={'results':[{'url':URL,'title':'Old reader','raw_content':TEXT}]})
        self.tools=room.BrowserTools(self.store,extract=self.extract,browser=self.browser)

    async def test_browser_cache_and_budget(self):
        sid=await self.store.start('connor')
        m,n=await asyncio.gather(self.tools.read(URL,sid=sid,actor='connor'),self.tools.read(URL,sid=sid,actor='connor'))
        self.assertEqual(m,n)
        self.browser.read.assert_awaited_once_with(URL)
        self.extract.assert_not_awaited()
        self.assertEqual(await self.store.screenshot(m['id']),JPEG)
        await self.store.save('connor',m['id'],'my note')
        await self.store.share('user',m['id'],'read together')
        async with self.store.db() as db:
            rows=await (await db.execute('SELECT kind,reserved,reported FROM browsing_budget')).fetchall()
            self.assertEqual([tuple(r) for r in rows],[('browser',1,0)])
            self.assertEqual((await (await db.execute('SELECT reads FROM browsing_sessions WHERE id=?',(sid,))).fetchone())[0],1)
        self.assertEqual((await self.store.snapshot())['favorites'][0]['reflection'],'my note')

    async def test_old_extraction_and_no_automatic_paid_retry(self):
        self.browser.accepts.return_value=False
        material=await self.tools.read(URL)
        self.extract.assert_awaited_once()
        self.assertIsNone(await self.store.screenshot(material['id']))
        self.browser.read.assert_not_awaited()
        self.browser.accepts.return_value=True
        self.browser.read.side_effect=PilotError('failed')
        with self.assertRaises(room.BrowseError):await self.tools.read(URL+'new')
        self.assertEqual(self.extract.await_count,1)
        self.assertEqual((await self.store.material(material['id']))['content'],TEXT.strip())

    async def test_budget_and_challenge(self):
        await self.store.set_settings({'daily_credits':0})
        with self.assertRaises(room.BudgetStop):await self.tools.read(URL)
        self.browser.read.assert_not_awaited()
        await self.store.set_settings({'daily_credits':20})
        self.browser.read.return_value={'url':URL,'title':'Login','raw_content':'verify that you are human '*8,'screenshot':JPEG}
        with self.assertRaises(room.BrowseError):await self.tools.read(URL)
        mid=hashlib.sha256(URL.encode()).hexdigest()[:32]
        self.assertIsNone(await self.store.screenshot(mid))

    async def test_screenshot_endpoint_and_version(self):
        m=await self.tools.read(URL)
        mid=m['id']
        app=FastAPI();app.include_router(router)
        with patch.object(room,'get_store',AsyncMock(return_value=self.store)):
            with TestClient(app) as client:
                self.assertTrue(client.get('/api/browsing-room/materials/'+mid).json()['has_screenshot'])
                response=client.get('/api/browsing-room/materials/'+mid+'/screenshot')
                self.assertEqual(response.content,JPEG)
                self.assertEqual(response.headers['content-type'],'image/jpeg')
                self.assertEqual(response.headers['cache-control'],'private, no-store')
                self.assertEqual(client.get('/api/browsing-room/materials/missing/screenshot').status_code,404)
        async with self.store.db() as db:
            await db.execute("UPDATE browsing_materials SET content='new text' WHERE id=?",(mid,));await db.commit()
        self.assertIsNone(await self.store.screenshot(mid))

    async def test_screenshot_cap_preserves_old_records(self):
        async with self.store.db() as db:
            for i in range(30):await db.execute('INSERT INTO browsing_screenshots VALUES(?,?,?,?)',(str(i),'v',JPEG,1))
            await db.commit()
        m=await self.tools.read(URL)
        self.assertIsNone(await self.store.screenshot(m['id']))
        async with self.store.db() as db:
            self.assertEqual((await (await db.execute('SELECT COUNT(*) FROM browsing_screenshots')).fetchone())[0],30)

    async def test_adapter_strict_opt_in_and_payload(self):
        client=adapter.BrowserAdapter()
        with patch.dict('os.environ',{'ANIMALSHOME_BROWSER_PILOT':'0'}):
            self.assertFalse(client.accepts(URL))
        data={'ok':True,'url':URL,'title':'Title','text':TEXT,'links':[],'screenshot':base64.b64encode(JPEG).decode()}
        with patch.object(adapter,'configured_policy',return_value=Policy(['example.org'])),patch.object(adapter,'exchange',AsyncMock(return_value=data)) as call:
            self.assertFalse(client.accepts('https://other.example/'))
            self.assertEqual((await client.read(URL))['screenshot'],JPEG)
            self.assertEqual(call.call_args.args[1],{'url':URL,'screenshot':True})
            with self.assertRaises(PilotError):await client.read('https://other.example/')
            data['screenshot']=base64.b64encode(b'not jpeg').decode()
            with self.assertRaises(PilotError):await client.read(URL)
