"""Synthetic regression fixture for read-only family reading projections."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import aiosqlite

from browsing_timeline import (
    browsing_items, xhs_items, covered_idle_event,
    READ_KIND, FAVORITE_KIND, SHELF_KIND, GROUP_KIND, XHS_KIND,
)

MID = "a" * 32
OTHER = "b" * 32


class ReadingTimelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.db = await aiosqlite.connect(self.path / "fixture.sqlite")
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript("""
        CREATE TABLE browsing_materials(id TEXT PRIMARY KEY,title TEXT,status TEXT,url TEXT DEFAULT '');
        CREATE TABLE chatroom_rooms(id TEXT,type TEXT,title TEXT);
        CREATE TABLE chatroom_messages(id TEXT,room_id TEXT,sender TEXT,content TEXT,attachments TEXT,created_at REAL);
        CREATE TABLE browsing_events(id INTEGER PRIMARY KEY,session_id TEXT,actor TEXT,kind TEXT,status TEXT,detail TEXT,created_at REAL);
        CREATE TABLE browsing_sessions(id TEXT,actor TEXT,started_at REAL,ended_at REAL,status TEXT);
        CREATE TABLE browsing_favorites(actor TEXT,material_id TEXT,reflection TEXT,saved_at REAL);
        CREATE TABLE browsing_shares(id TEXT,actor TEXT,material_id TEXT,note TEXT,created_at REAL);
        CREATE TABLE idle_events(actor TEXT,action TEXT,target_type TEXT,target_id TEXT,result_type TEXT,created_at REAL);
        """)
        await self.db.executemany("INSERT INTO browsing_materials(id,title,status) VALUES(?,?,?)",
                                  [(MID,"真实阅读材料","success"),(OTHER,"失败材料","failed")])
        await self.db.executemany("INSERT INTO browsing_sessions VALUES(?,?,?,?,?)",
                                  [("s1","aion",900,1003,"finished"),("s2","connor",900,1004,"finished")])
        await self.db.executemany("INSERT INTO browsing_events VALUES(?,?,?,?,?,?,?)", [
            (1,"s1","aion","read","success",json.dumps({"material_id":MID}),1000),
            (2,"s1","aion","read","cached",json.dumps({"material_id":MID}),1001),
            (3,"s2","connor","read","failed",json.dumps({"material_id":MID}),1002),
            (4,"s2","connor","read","success",json.dumps({"material_id":OTHER}),1002),
            (5,"","user","read","success",json.dumps({"material_id":MID}),1002),
            (6,"","ai3","read","success","oops",1002),
            (7,"","ai3","search","success",json.dumps({"query":"不应出现在时间线"}),1002),
            (8,"","ai3","read","success",json.dumps({"material_id":MID}),1002),
        ])
        await self.db.executemany("INSERT INTO browsing_favorites VALUES(?,?,?,?)", [
            ("aion",MID,"收藏感想",1002),("connor",OTHER,"失败材料",1002),("user",MID,"主人收藏",1002),
        ])
        await self.db.executemany("INSERT INTO browsing_shares VALUES(?,?,?,?,?)", [
            ("share1","aion",MID,"共读留言",1003),("share2","user",MID,"主人的",1004),
            ("share3","ai3",OTHER,"失败",1005),
        ])
        await self.db.execute("INSERT INTO idle_events VALUES('ai3','xhs_roam','xhs_note','x1','xhs_view',1005)")
        await self.db.commit()
        self.log = self.path / "runs.jsonl"
        entries = [
            {"actor":"ai3","created_at":1004,"status":"browsed","manual":False,"note":{"note_id":"x1","title":"已读红书","url":"https://example.com/?secret=x"},"thoughts":"读后感","message":"私人消息不输出"},
            {"actor":"aion","created_at":1004,"status":"browsed","manual":True,"note":{"note_id":"x2","title":"手动红书"},"thoughts":"不含链接凭据"},
            {"actor":"ai3","created_at":1005,"status":"drafted","note":{"note_id":"x3","title":"不能冒充已读"}},
            {"actor":"ai3","created_at":1006,"status":"failed","note":{"note_id":"x4","title":"失败红书"}},
            {"actor":"user","created_at":1006,"status":"browsed","note":{"note_id":"x5","title":"主人读"}},
            {"actor":"connor","created_at":1006,"status":"browsed","note":{"note_id":"x6","title":""}},
        ]
        self.log.write_text("\n".join(json.dumps(x,ensure_ascii=False) for x in entries)+"\nbad-json\n")

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def history(self, *, since, limit, offset, actor, before, source):
        self.assertEqual(source, "group")
        rows = [{"id":"browse_a","source":"group","actor":"aion","created_at":1004,"material_id":MID,"title":"真实阅读材料","note":"分享原文"},
                {"id":"browse_b","source":"group","actor":"ai3","created_at":1004,"material_id":MID,"title":"真实阅读材料","note":"另一次分享"}]
        rows = [r for r in rows if r["created_at"]>=since and (not actor or r["actor"]==actor)
                and (before is None or (r["created_at"],r["id"]) < before)]
        rows.sort(key=lambda r:(r["created_at"],r["id"]),reverse=True)
        return {"items":rows[offset:offset+limit],"next_offset":offset+limit if len(rows)>offset+limit else None}

    async def test_only_real_animals_and_no_writes(self):
        before = self.db.total_changes
        rows,tables = await browsing_items(self.db,cutoff=999,limit=50,share_history=self.history)
        self.assertEqual(self.db.total_changes,before)
        self.assertEqual({x["kind"] for x in rows},{READ_KIND,FAVORITE_KIND,SHELF_KIND,GROUP_KIND})
        self.assertEqual(sum(x["kind"]==READ_KIND for x in rows),3)
        self.assertEqual(sum(x["kind"]==GROUP_KIND for x in rows),2)
        self.assertNotIn("失败材料",str(rows))
        self.assertNotIn("主人收藏",str(rows))
        self.assertNotIn("不应出现在时间线",str(rows))
        self.assertTrue(all(x["actor_id"] in {"aion","ai3"} for x in rows))
        self.assertTrue(all(x["sources"][0]["url"]=="/browsing-room?material="+MID for x in rows))

    async def test_actor_filter_and_tied_cursor(self):
        rows,_=await browsing_items(self.db,cutoff=999,limit=10,who="aion",cursor=(1004,GROUP_KIND,"browse_b"),share_history=self.history)
        self.assertTrue(all(x["actor_id"]=="aion" for x in rows))
        self.assertTrue(any(x["source_id"]=="browse_a" for x in rows))
        self.assertFalse(any(x["source_id"]=="browse_b" for x in rows))
        rows,_=await browsing_items(self.db,cutoff=999,limit=10,who="ai",cursor=(1004,GROUP_KIND,"browse_a"),share_history=self.history)
        self.assertFalse(any(x["kind"]==GROUP_KIND for x in rows))
        rows,_=await browsing_items(self.db,cutoff=999,limit=1,who="user",share_history=self.history)
        self.assertEqual(rows,[])

    async def test_xhs_completed_only_safe_projection_and_paging(self):
        rows,index=await xhs_items(self.log,cutoff=999,limit=10,who="ai")
        self.assertEqual(len(rows),2)
        self.assertTrue(all(x["kind"]==XHS_KIND for x in rows))
        text=str(rows)
        self.assertNotIn("secret=x",text)
        self.assertNotIn("私人消息",text)
        self.assertNotIn("失败红书",text)
        self.assertNotIn("不能冒充",text)
        self.assertTrue(all(x["sources"][0]["url"]=="/xhs-lite-logs" for x in rows))
        first,_=await xhs_items(self.log,cutoff=999,limit=1)
        last=first[0]
        next_rows,_=await xhs_items(self.log,cutoff=999,limit=10,cursor=(last["timestamp"],last["kind"],last["source_id"]))
        self.assertEqual(len(next_rows),1)
        self.assertNotEqual(next_rows[0]["source_id"],last["source_id"])

    async def test_suppress_only_covered_successful_summary(self):
        _,tables=await browsing_items(self.db,cutoff=999,limit=10)
        _,idx=await xhs_items(self.log,cutoff=999,limit=10)
        row=lambda actor,action,ts,target="": {"actor":actor,"action":action,"created_at":ts,"target_id":target}
        summary={"selected_action":"web_roam","outcome":"finished"}
        self.assertTrue(await covered_idle_event(self.db,row("aion","wake_summary",1004),summary,tables,idx))
        self.assertFalse(await covered_idle_event(self.db,row("connor","wake_summary",1005),summary,tables,idx))
        self.assertFalse(await covered_idle_event(self.db,row("aion","wake_summary",1004),{**summary,"outcome":"failed"},tables,idx))
        self.assertFalse(await covered_idle_event(self.db,row("aion","wake_summary",1050),summary,tables,idx))
        xhs={"selected_action":"xhs_roam","outcome":"finished"}
        self.assertTrue(await covered_idle_event(self.db,row("ai3","wake_summary",1006),xhs,tables,idx))
        self.assertFalse(await covered_idle_event(self.db,row("aion","wake_summary",1006),xhs,tables,idx))
        self.assertTrue(await covered_idle_event(self.db,row("ai3","xhs_roam",1005,"x1"),{"status":"browsed"},tables,idx))
        self.assertFalse(await covered_idle_event(self.db,row("ai3","xhs_roam",1005,"x3"),{"status":"drafted"},tables,idx))

    async def test_exact_archive_interface_when_combined(self):
        from browsing_room import Store
        store=Store(self.path/"fixture.sqlite")
        if not hasattr(store, "share_history"):
            self.skipTest("group history helper supplied by combined share repair")
        import hashlib
        def msg_id(actor,room):
            return "browse_"+hashlib.sha256(json.dumps([actor,MID,room],ensure_ascii=False).encode()).hexdigest()
        def atts(note,modern=False):
            data={"type":"link_preview","browsing_material_id":MID,"description":note}
            if modern:
                data["browsing_note_in_content"]=True
            return json.dumps([data],ensure_ascii=False)
        await self.db.execute("UPDATE browsing_materials SET url='https://example.com/source' WHERE id=?",(MID,))
        await self.db.executemany("INSERT INTO chatroom_rooms VALUES(?,?,?)",[("g1","group","家群"),("g2","group","家群2"),("p1","private","私聊"),("billiards_1","group","台球")])
        await self.db.executemany("INSERT INTO chatroom_messages VALUES(?,?,?,?,?,?)",[
            (msg_id("aion","g1"),"g1","aion","分享了一份浏览室材料。",atts("旧摘要"),1007),
            (msg_id("ai3","g2"),"g2","ai3","完整新感言",atts("截断摘要",True),1007),
            (msg_id("ai3","p1"),"p1","ai3","不公开私聊",atts("私聊"),1007),
            (msg_id("ai3","billiards_1"),"billiards_1","ai3","不公开台球",atts("台球"),1007),
            ("browse_"+"c"*64,"g1","aion","伪造消息",atts("不算"),1007),
        ])
        await self.db.commit()
        before=self.db.total_changes
        rows,_=await browsing_items(self.db,cutoff=999,limit=10,share_history=store.share_history)
        group=sorted((x for x in rows if x["kind"]==GROUP_KIND),key=lambda r:r["source_id"],reverse=True)
        self.assertEqual(len(group),2)
        self.assertTrue("旧摘要" in str(group) and "完整新感言" in str(group))
        self.assertNotIn("私聊",str(group))
        self.assertNotIn("伪造消息",str(group))
        first=group[0]
        rows,_=await browsing_items(self.db,cutoff=999,limit=10,cursor=(first["timestamp"],first["kind"],first["source_id"]),share_history=store.share_history)
        self.assertEqual([x["source_id"] for x in rows if x["kind"]==GROUP_KIND],[group[1]["source_id"]])
        self.assertEqual(self.db.total_changes,before)

    async def test_empty_storage_no_schema_creation(self):
        async with aiosqlite.connect(self.path/"empty.sqlite") as db:
            db.row_factory=aiosqlite.Row
            rows,tables=await browsing_items(db,cutoff=999,limit=10)
            self.assertEqual((rows,tables),([],set()))
        self.assertEqual(await xhs_items(self.path/"not-there",cutoff=999,limit=10),([],{}))


if __name__ == "__main__":
    unittest.main()
