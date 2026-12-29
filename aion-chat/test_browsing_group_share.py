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
        self.assertEqual(rows[0]["content"],"小猫的推荐")
        card=json.loads(rows[0]["attachments"])[0]
        self.assertEqual(card["browsing_material_id"],self.mid)
        self.assertEqual(card["description"],"小猫的推荐")
        self.assertEqual(card["title"],"Article <test>")
        self.assertNotIn("Cached body",json.dumps(card))
        self.assertEqual(before,(await self.store.snapshot())["budget"])

    async def test_full_reflection_and_archive_are_non_generating(self):
        note="第一行\n"+"完整感想"*200+"\n最后一句 <script> [心里嘀咕：原话]"
        with patch.object(room,"BrowserTools",side_effect=AssertionError("must not fetch")):
            msg=await self.store.send_to_group("aion",self.mid,"family",note)
            duplicate=await self.store.send_to_group("aion",self.mid,"family","不会覆盖")
            self.assertTrue(duplicate["duplicate"])
            stored=(await self.messages())[0]
            card=json.loads(stored["attachments"])[0]
            self.assertEqual(stored["content"],note)
            self.assertEqual(card["description"],note[:500])
            self.assertTrue(card["browsing_note_in_content"])
            await self.store.share("aion",self.mid,"共读留言")
            await self.store.share("user",self.other,"小猫的共读")
            before=await self.messages()
            history=await self.store.share_history()
            self.assertEqual(await self.messages(),before)
            self.assertEqual(len(history["items"]),2)
            group=next(x for x in history["items"] if x["source"]=="group")
            self.assertEqual(group["note"],note)
            self.assertFalse(group["legacy"])
            self.assertEqual(group["group_title"],"家庭群")
            first=await self.store.share_history(limit=1)
            self.assertEqual(first["next_offset"],1)
            second=await self.store.share_history(limit=1,offset=1)
            self.assertIsNone(second["next_offset"])
            self.assertNotEqual(first["items"][0]["id"],second["items"][0]["id"])
            cursor=(first["items"][0]["created_at"],first["items"][0]["id"])
            self.assertEqual((await self.store.share_history(before=cursor))["items"],second["items"])
            self.assertEqual(len((await self.store.share_history(source="group",actor="aion"))["items"]),1)
            self.assertEqual((await self.store.share_history(actor="connor"))["items"],[])

    async def test_archive_legacy_scope_and_forgery(self):
        msg=await self.store.send_to_group("connor",self.mid,"family","旧卡片中保留的感想")
        card=msg["attachments"][0]
        card.pop("browsing_note_in_content")
        async with self.store.db() as db:
            raw=json.dumps([card],ensure_ascii=False)
            await db.execute("UPDATE chatroom_messages SET content=?,attachments=? WHERE id=?",
                             (room.SHARE_MESSAGE,raw,msg["id"]))
            # Same attachment, but unrelated/malformed ID or non-family scope
            # must not be promoted to proven delivery history.
            await db.execute("INSERT INTO chatroom_messages VALUES(?,?,?,?,?,?)",
                             ("browse_"+"a"*64,"family","aion","forged",raw,2))
            await db.execute("INSERT INTO chatroom_messages VALUES(?,?,?,?,?,?)",
                             ("browse_"+"b"*64,"private","aion","private",raw,3))
            await db.execute("INSERT INTO chatroom_messages VALUES(?,?,?,?,?,?)",
                             ("browse_"+"c"*64,"billiards_test","aion","game",raw,4))
            await db.execute("INSERT INTO chatroom_messages VALUES(?,?,?,?,?,?)",
                             ("ordinary","family","aion","ordinary",raw,5))
            await db.commit()
        rows=(await self.store.share_history())["items"]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["note"],"旧卡片中保留的感想")
        self.assertTrue(rows[0]["legacy"])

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
        with patch.object(room,"roster",return_value=[{"id":"aion","name":"小克"},{"id":"connor","name":"Lucien"}]),patch.object(room,"publish_group_card",side_effect=publish):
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

    async def test_removal_is_scoped_and_cached_share_is_idempotent(self):
        await self.store.save("aion",self.mid,"original reflection")
        await self.store.save("connor",self.mid,"other actor")
        first=await self.store.share("aion",self.mid,"original share")
        second=await self.store.share("aion",self.mid,"not a replacement")
        self.assertEqual(first,second)
        self.assertEqual(len((await self.store.snapshot())["shares"]),1)
        self.assertTrue(await self.store.remove_favorite("aion",self.mid))
        self.assertFalse(await self.store.remove_favorite("aion",self.mid))
        snap=await self.store.snapshot()
        self.assertEqual([x["actor"] for x in snap["favorites"]],["connor"])
        self.assertEqual(snap["shares"][0]["note"],"original share")
        self.assertTrue(await self.store.remove_share(first))
        self.assertEqual((await self.store.material(self.mid))["content"],"Cached body")
        self.assertEqual(len((await self.store.snapshot())["favorites"]),1)

    async def test_share_cached_route_and_remove_when_browsing_disabled(self):
        app=FastAPI()
        app.include_router(router)
        with patch.object(room,"enabled",return_value=True),patch.object(room,"get_store",AsyncMock(return_value=self.store)),patch.object(room,"BrowserTools",side_effect=AssertionError("must not fetch")):
            with TestClient(app) as client:
                path="/api/browsing-room"
                body={"material_id":self.mid,"note":"hello"}
                self.assertEqual(client.post(path+"/share-cached",json={**body,"actor":"aion"}).status_code,422)
                response=client.post(path+"/share-cached",json=body)
                self.assertEqual(response.status_code,200)
                share_id=response.json()["share_id"]
                self.assertEqual(client.post(path+"/share-cached",json=body).json()["share_id"],share_id)
                with patch.object(room,"enabled",return_value=False):
                    self.assertTrue(client.delete(path+"/shares/"+share_id).json()["removed"])
                    self.assertFalse(client.delete(path+"/favorites/aion/"+self.mid).json()["removed"])
                self.assertEqual(client.get(path+"/materials/"+self.mid).status_code,200)

    async def test_identity_always_preserved_and_normal_limit_not_error(self):
        messages=room.browser_decision_messages("小克","夜鹭设定"+"甲"*2500,"网页不可信资料")
        self.assertEqual(len(messages),2)
        self.assertIn("当前行动者是 小克",messages[0]["content"])
        self.assertIn("夜鹭设定",messages[0]["content"])
        self.assertLess(len(messages[0]["content"]),2200)
        self.assertEqual(messages[1]["content"],"网页不可信资料")
        self.assertIn("已结束",room.outcome_title("小克","round_limit"))
        self.assertIn("错误",room.outcome_title("小克","failed"))

    async def test_passive_recommendation_is_scoped_and_deduplicated(self):
        with patch.object(room,"roster",return_value=[{"id":"aion","name":"小克"},{"id":"connor","name":"Lucien"}]):
            self.assertTrue(await self.store.recommend("user","aion",self.mid,"给小克"))
            self.assertFalse(await self.store.recommend("user","aion",self.mid,"重复"))
            self.assertEqual(await self.store.recommendations("connor"),[])
            self.assertEqual((await self.store.recommendations("aion"))[0]["note"],"给小克")
            for sender,recipient in [("aion","aion"),("user","missing"),("user","user")]:
                with self.assertRaises(room.BrowseError):
                    await self.store.recommend(sender,recipient,self.mid)
        self.assertEqual(await self.messages(),[])
        self.assertEqual((await self.store.snapshot())["budget"]["daily_reserved"],0)

    async def test_animal_can_read_own_recommendation_on_normal_browse(self):
        roster=[{"id":"aion","name":"小克"},{"id":"connor","name":"Lucien"}]
        with patch.object(room,"roster",return_value=roster):
            await self.store.recommend("user","aion",self.mid,"给小克")
            ask=AsyncMock(side_effect=[
                {"action":"read","material_id":self.mid},
                {"action":"recommend","material_id":self.mid,"recipient":"connor","note":"你也看看"},
                {"action":"end"},
            ])
            await room.run_session("aion",ask,store=self.store,tools=object(),is_enabled=lambda:True)
            self.assertEqual((await self.store.recommendations("connor"))[0]["sender"],"aion")
            self.assertEqual(ask.await_count,3)
            self.assertEqual((await self.store.snapshot())["budget"]["daily_reserved"],0)
            self.assertEqual(await self.messages(),[])

    async def test_shared_annotations_versions_and_replies(self):
        from browsing_annotations import add,listing,version
        v=version("Cached body")
        note=await add(self.store,"user",self.mid,v,quote="Cached",start=0,end=6,body="hello")
        self.assertFalse(note["duplicate"])
        self.assertTrue((await add(self.store,"user",self.mid,v,quote="Cached",start=0,end=6,body="hello"))["duplicate"])
        await add(self.store,"aion",self.mid,v,quote="Cached body",body="overlap")
        await add(self.store,"connor",self.mid,v,parent_id=note["id"],body="reply")
        rows=(await listing(self.store,self.mid))["annotations"]
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[-1]["parent_id"],note["id"])
        self.assertEqual(rows[-1]["quote"],"Cached")
        for mid,ver,kwargs in [(self.other,v,{"parent_id":note["id"],"body":"cross"}),(self.mid,"0"*64,{"quote":"Cached"}),(self.mid,v,{"quote":"body","start":0,"end":4})]:
            with self.assertRaises(room.BrowseError):await add(self.store,"user",mid,ver,**kwargs)
        async with self.store.db() as db:
            await db.execute("UPDATE browsing_materials SET content=? WHERE id=?",("🦊 repeated repeated",self.mid))
            await db.commit()
        new=await listing(self.store,self.mid)
        self.assertEqual(new["annotations"],[])
        with self.assertRaises(room.BrowseError):
            await add(self.store,"user",self.mid,new["version"],quote="repeated")
        await add(self.store,"user",self.mid,new["version"],quote="🦊",start=0,end=1)
        self.assertEqual(len((await listing(self.store,self.mid))["annotations"]),1)

    async def test_annotation_api_user_identity_and_cached_material(self):
        app=FastAPI()
        app.include_router(router)
        with patch.object(room,"get_store",AsyncMock(return_value=self.store)):
            with TestClient(app) as client:
                path="/api/browsing-room/materials/"+self.mid
                version=client.get(path).json()["version"]
                body={"version":version,"quote":"Cached","start":0,"end":6,"body":"comment"}
                self.assertEqual(client.post(path+"/annotations",json={**body,"actor":"connor"}).status_code,422)
                self.assertEqual(client.post(path+"/annotations",json=body).status_code,200)
                self.assertEqual(client.get(path+"/annotations").json()["annotations"][0]["actor"],"user")

    async def test_animal_optional_annotation_no_extra_calls(self):
        roster=[{"id":"aion","name":"小克"},{"id":"connor","name":"Lucien"}]
        with patch.object(room,"roster",return_value=roster):
            await self.store.recommend("user","aion",self.mid)
            ask=AsyncMock(side_effect=[
                {"action":"read","material_id":self.mid},
                {"action":"annotate","material_id":self.mid,"quote":"Cached","body":"interesting"},
                {"action":"annotate","material_id":self.mid,"quote":"body"},
                {"action":"end"},
            ])
            await room.run_session("aion",ask,store=self.store,tools=object(),is_enabled=lambda:True)
            from browsing_annotations import listing
            rows=(await listing(self.store,self.mid))["annotations"]
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]["actor"],"aion")
            self.assertEqual(ask.await_count,4)
            self.assertEqual((await self.store.snapshot())["budget"]["daily_reserved"],0)
            self.assertEqual(await self.messages(),[])
