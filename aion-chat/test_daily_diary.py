import asyncio
import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
import aiosqlite
import daily_diary as d

class DailyDiaryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name)/"test.db"
        self.p = patch.object(d,"get_db",lambda: aiosqlite.connect(self.db))
        self.p.start()
        async with d.get_db() as db:
            await db.execute("CREATE TABLE diary_entries(author TEXT,created_at REAL,source_type TEXT,source_end_ts REAL)")
            await db.commit()
        self.now = datetime(2026,11,24,14,tzinfo=d.TZ).timestamp()
    async def asyncTearDown(self):
        self.p.stop()
        self.tmp.cleanup()
    def test_policy(self):
        self.assertFalse(d.eligible(self.now,self.now-1801,True))
        self.assertFalse(d.eligible(self.now-8*3600,self.now-8*3600-1801,True))
        evening = self.now+4*3600
        self.assertFalse(d.eligible(evening,evening-1801,True))
        self.assertFalse(d.eligible(evening,evening-60,True))
        self.assertFalse(d.eligible(self.now,self.now-60,True))
        self.assertFalse(d.eligible(self.now,0,False))
        self.assertTrue(d.eligible(self.now+7*3600,0,False))
        self.assertTrue(d.eligible(self.now+7*3600,self.now+7*3600-60,True))
        self.assertTrue(d.eligible(self.now+9*3600,self.now+9*3600-60,True))
    def test_balanced_bucket_keeps_early_and_late_rows(self):
        lines=[f"row {i} " + "字"*220 for i in range(16)]
        chosen=d.balanced_lines(lines,2600)
        self.assertEqual(chosen[0],lines[0])
        self.assertEqual(chosen[-1],lines[-1])
        self.assertLessEqual(len("\n".join(chosen)),2600)

    async def test_same_budget_all_actors(self):
        for a in ("aion","connor","ai3"):
            self.assertTrue(await d._claim(a,self.now))
            self.assertFalse(await d._claim(a,self.now+600))
            self.assertTrue(await d._claim(a,self.now+3601))
            self.assertFalse(await d._claim(a,self.now+7200))
            self.assertTrue(await d._claim(a,self.now+86400))
    async def test_concurrent_claim(self):
        r=await asyncio.gather(d._claim("connor",self.now),d._claim("connor",self.now))
        self.assertEqual(sum(r),1)
    async def test_legacy_today_counts_yesterday_does_not(self):
        async with d.get_db() as db:
            await db.executemany("INSERT INTO diary_entries(author,created_at,source_type) VALUES(?,?,?)",[
                ("aion",self.now-1,"memory_digest"),("connor",self.now-86400,"chatroom_digest"),
                ("ai3",self.now-1,"seat_digest")])
            await db.commit()
        self.assertFalse(await d._claim("aion",self.now))
        self.assertTrue(await d._claim("connor",self.now))
        self.assertFalse(await d._claim("ai3",self.now))

    async def test_review_window_each_actor(self):
        midnight=d.day_bounds(self.now)[1]
        for i,a in enumerate(("aion","connor","ai3")):
            cutoff=midnight-10800+i*60
            async with d.get_db() as db:
                await db.executemany("INSERT INTO diary_entries VALUES(?,?,?,?)",[
                    (a,cutoff+120,"unified_daily",cutoff),
                    (a,midnight-100,"idle_memory",midnight-200)])
                await db.commit()
            self.assertEqual(await d._review_start(a,self.now),cutoff)
        self.assertEqual(await d._review_start("unknown",self.now),midnight-86400)

    def test_hub_cutoff(self):
        start=datetime(2026,11,23,21,tzinfo=d.TZ).timestamp()
        end=start+86400
        rows=[{"id":str(i),"at":datetime.fromtimestamp(ts,d.TZ).isoformat()}
              for i,ts in enumerate([start-1,start,start+1,end,end+1])]
        got=d._hub_window({"chats":rows,"memories":rows},start,end)
        self.assertEqual([r["id"] for r in got["chats"]],["2","3"])
        self.assertEqual(got["chats"],got["memories"])

    async def test_materials_previous_tail_and_today_for_all_actors(self):
        import sys, types
        from unittest.mock import AsyncMock
        midnight=d.day_bounds(self.now)[1]
        start=midnight-3*3600
        now=midnight+21*3600
        dates=[]
        async def fake_timeline(actor, limit, since_ts, until_ts):
            return [{"source":"private","id":i,"content":label,"sender":"user","created_at":ts}
                    for i,(label,ts) in enumerate([("already covered",start),("last night",start+600),("today morning",midnight+3600),("today evening",now-600)])
                    if since_ts<=ts<=until_ts]
        async def fake_fetch(actor,date,public_diary_excerpts=False):
            dates.append((actor,date,public_diary_excerpts))
            ts=start+900 if date=="2026-11-23" else now-300
            rows=[{"at":datetime.fromtimestamp(ts,d.TZ).isoformat(),"summary":"TG "+date}]
            return {"chats":rows,"memories":[]}
        mock_modules={
            "context_builder":types.SimpleNamespace(fetch_merged_timeline=fake_timeline),
            "autonomy":types.SimpleNamespace(_actor_label=lambda a:a),
            "autonomy_state":types.SimpleNamespace(seeky_pet_enabled=lambda:True),
            "hub_day":types.SimpleNamespace(fetch_day=fake_fetch,format_day=lambda data,date,user:" ".join(x["summary"] for x in data["chats"]))}
        async with d.get_db() as db:
            for sql in (
                "CREATE TABLE idle_events(actor TEXT,created_at REAL,title TEXT,detail TEXT)",
                "CREATE TABLE moments(created_at REAL,author TEXT,content TEXT)",
                "CREATE TABLE memories(content TEXT,created_at REAL,source_end_ts REAL,archive_state TEXT)",
                "CREATE TABLE chatroom_memories(content TEXT,created_at REAL,source_end_ts REAL,archive_state TEXT,scope TEXT)"
            ): await db.execute(sql)
            await db.execute("INSERT INTO moments VALUES(?,?,?)",(start+700,"user","late moment"))
            await db.commit()
        with patch.dict(sys.modules,mock_modules):
            for actor in ("aion","connor","ai3"):
                chats,summaries,events,moments,hub=await d._materials(actor,now,"user",start)
                self.assertIn("last night",chats)
                self.assertIn("today morning",chats)
                self.assertIn("today evening",chats)
                self.assertNotIn("already covered",chats)
                self.assertIn("late moment",moments)
                self.assertIn("TG 2026-11-23",hub)
                self.assertIn("TG 2026-11-24",hub)
        self.assertEqual(len(dates),6)
        self.assertTrue(all(x[2] for x in dates))
