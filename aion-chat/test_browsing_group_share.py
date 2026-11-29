"""Isolated regression for cached family article delivery."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import browsing_room as room
from routes.browsing_room import router


class BrowsingGroupShareTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=room.Store(Path(tmp.name)/"test.db")
        await self.store.init()
        self.mid="a"*32
        self.other="b"*32
        async with self.store.db() as db:
            await db.executescript("""
                CREATE TABLE chatroom_rooms(id TEXT PRIMARY KEY,title TEXT,type TEXT,updated_at REAL);
                CREATE TABLE chatroom_messages(id TEXT PRIMARY KEY,room_id TEXT,sender TEXT,content TEXT,attachments TEXT,created_at REAL);
                INSERT INTO chatroom_rooms VALUES('family','家庭群','group',1),('private','私聊','connor_1v1',2),('billiards_test','球桌','group',3);
            """)
            for mid,status in [(self.mid,"success"),(self.other,"success"),("failed","failed")]:
                await db.execute("INSERT INTO browsing_materials VALUES(?,?,?,?,?,?,?,?)",
                    (mid,"https://example.org/"+mid,"Article <test>","Cached body","",status,"",1))
            await db.commit()

    async def messages(self):
        async with self.store.db() as db:
            return [dict(x) for x in await (await db.execute("SELECT * FROM chatroom_messages")).fetchall()]

    async def test_atomic_duplicate_and_cached_card(self):
        before=(await self.store.snapshot())["budget"]
        results=await asyncio.gather(*(self.store.send_to_group("user",self.mid,"family","小猫的推荐") for _ in range(3)))
        self.assertEqual(sum(not r.get("duplicate") for r in results),1)
        rows=await self.messages()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["sender"],"user")
        card=json.loads(rows[0]["attachments"])[0]
        self.assertEqual(card["browsing_material_id"],self.mid)
        self.assertEqual(card["description"],"小猫的推荐")
        self.assertEqual(card["title"],"Article <test>")
        self.assertNotIn("Cached body",json.dumps(card))
        self.assertEqual(before,(await self.store.snapshot())["budget"])

    async def test_group_and_material_boundaries(self):
        self.assertEqual([x["id"] for x in await self.store.groups()],["family"])
        for mid,target in [(self.mid,"private"),(self.mid,"billiards_test"),(self.mid,"missing"),("failed","family"),("missing","family")]:
            with self.assertRaises(room.BrowseError):
                await self.store.send_to_group("user",mid,target)
        self.assertEqual(await self.messages(),[])

    async def test_actor_uses_existing_decisions_one_delivery(self):
        await self.store.save("connor",self.mid)
        await self.store.save("connor",self.other)
        ask=AsyncMock(side_effect=[
            {"action":"group_share","material_id":self.mid,"group_id":"family","note":"推荐"},
            {"action":"group_share","material_id":self.other,"group_id":"family"},
            {"action":"end"},
        ])
        async def publish(store,actor,mid,gid,note):
            msg=await store.send_to_group(actor,mid,gid,note)
            return {"duplicate":bool(msg.get("duplicate"))}
        with patch.object(room,"actor_check"),patch.object(room,"publish_group_card",side_effect=publish):
            await room.run_session("connor",ask,store=self.store,tools=object(),is_enabled=lambda:True)
        rows=await self.messages()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["sender"],"connor")
        self.assertEqual(ask.await_count,3)
        self.assertEqual((await self.store.snapshot())["budget"]["daily_reserved"],0)

    async def test_route_cannot_impersonate_and_disabled(self):
        app=FastAPI()
        app.include_router(router)
        publish=AsyncMock(return_value={"ok":True})
        with patch.object(room,"enabled",return_value=True),patch.object(room,"get_store",AsyncMock(return_value=self.store)),patch.object(room,"publish_group_card",publish):
            with TestClient(app) as client:
                path="/api/browsing-room/share-group"
                body={"material_id":self.mid,"group_id":"family"}
                self.assertEqual(client.post(path,json={**body,"actor":"connor"}).status_code,422)
                self.assertEqual(client.post(path,json=body).status_code,200)
                self.assertEqual(publish.await_args.args[1],"user")
                self.assertEqual(publish.await_count,1)
                with patch.object(room,"enabled",return_value=False):
                    self.assertEqual(client.post(path,json=body).status_code,409)
                    self.assertEqual(publish.await_count,1)
