"""Offline checks for self-directed browsing interests and private search history."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import browsing_room as room


class BrowseInterestTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = room.Store(Path(tmp.name) / "test.db")
        await self.store.init()
        async with self.store.db() as db:
            await db.execute("CREATE TABLE chatroom_rooms(id TEXT PRIMARY KEY,title TEXT,type TEXT,updated_at REAL)")
            await db.commit()

    async def test_recent_queries_are_scoped_deduplicated_and_bounded(self):
        for i in range(9):
            await self.store.event("old", "connor", "search", "success", {"query": f"topic {i}"})
        await self.store.event("old", "aion", "search", "success", {"query": "OTHER_PRIVATE_QUERY"})
        await self.store.event("old", "connor", "search", "success", {"query": "TOPIC 8"})
        await self.store.event("old", "connor", "read", "success", {"query": "NOT_A_SEARCH"})
        self.assertEqual(await self.store.recent_searches("connor"), ["TOPIC 8", "topic 7", "topic 6", "topic 5", "topic 4", "topic 3"])
        self.assertEqual(await self.store.recent_searches("aion"), ["OTHER_PRIVATE_QUERY"])

    async def test_prompt_preserves_choice_and_does_not_charge_for_history(self):
        await self.store.event("old", "connor", "search", "success", {"query": "old architecture"})
        await self.store.event("old", "aion", "search", "success", {"query": "OTHER_PRIVATE_QUERY"})
        ask = AsyncMock(return_value={"action": "end"})
        before = (await self.store.snapshot())["budget"]
        with patch.object(room, "roster", return_value=[{"id":"connor","name":"Fox"},{"id":"aion","name":"Bird"}]):
            result = await room.run_session("connor", ask, store=self.store, tools=object(), is_enabled=lambda: True)
        self.assertEqual(result.outcome, "finished")
        prompt = ask.await_args.args[0]
        self.assertIn("old architecture", prompt)
        self.assertNotIn("OTHER_PRIVATE_QUERY", prompt)
        self.assertIn("一般使用 general", prompt)
        self.assertIn("可以立即 end", prompt)
        self.assertEqual(before, (await self.store.snapshot())["budget"])
        self.assertEqual(ask.await_count, 1)

if __name__ == "__main__":
    unittest.main()


class BrowseMemoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.store=room.Store(Path(tmp.name)/"test.db");await self.store.init()
        self.mid="a"*32;self.other="b"*32
        async with self.store.db() as db:
            await db.executescript("""
            CREATE TABLE chatroom_rooms(id TEXT PRIMARY KEY,title TEXT,type TEXT,updated_at REAL);
            CREATE TABLE chatroom_messages(id TEXT PRIMARY KEY,room_id TEXT,sender TEXT,content TEXT,attachments TEXT,created_at REAL);
            INSERT INTO chatroom_rooms VALUES('family','家庭群','group',1);
            """)
            for mid,title in ((self.mid,"TEST_OWN_ARTICLE"),(self.other,"TEST_OTHER_ARTICLE")):
                await db.execute("INSERT INTO browsing_materials VALUES(?,?,?,?,?,?,?,?)",
                                 (mid,"https://example.org/"+mid,title,"TEST_CACHED_BODY","",'success','',1))
            await db.commit()

    async def test_post_read_note_existing_decision_and_private_hub(self):
        import types,sys
        from unittest.mock import Mock
        async def read(url,*,sid,actor):
            await self.store.event(sid,actor,"read","success",{"material_id":self.mid})
            return await self.store.material(self.mid)
        tools=types.SimpleNamespace(read=AsyncMock(side_effect=read))
        ask=AsyncMock(side_effect=[
            {"action":"read","url":"https://example.org/one","reading_notes":[{"material_id":self.mid,"summary":"PRE_READ_FAKE"}]},
            {"action":"end","reading_notes":[{"material_id":self.other,"summary":"OTHER_FAKE"},
                                              {"material_id":self.mid,"summary":"今天读到了关于自然的内容，我喜欢它的观察角度。"}]}
        ])
        ann=types.ModuleType("browsing_annotations")
        ann.listing=AsyncMock(return_value={"version":"v","annotations":[]})
        ann.version=lambda text:"v"
        cap=types.ModuleType("capabilities");cap.is_capability_enabled=lambda name:name=="memory_write"
        hub=types.ModuleType("memory_hub_bridge");hub.schedule_remember=Mock()
        with patch.dict(sys.modules,{"browsing_annotations":ann,"capabilities":cap,"memory_hub_bridge":hub}),patch.object(room,"roster",return_value=[{"id":"ai3","name":"Jasper"}]):
            result=await room.run_session("ai3",ask,store=self.store,tools=tools,is_enabled=lambda:True)
        self.assertTrue(result.completed);self.assertEqual(ask.await_count,2)
        self.assertIn("TEST_CACHED_BODY",ask.await_args.args[0])
        self.assertEqual(tools.read.await_count,1)
        hub.schedule_remember.assert_called_once()
        args,kwargs=hub.schedule_remember.call_args
        self.assertEqual(args[0],"ai3");self.assertTrue(kwargs["private"])
        self.assertIn("TEST_OWN_ARTICLE",args[1][0]["content"])
        self.assertNotIn("FAKE",args[1][0]["content"])
        context=await room.own_recent_reading_context("ai3",path=self.store.path)
        self.assertIn("TEST_OWN_ARTICLE",context);self.assertIn("观察角度",context)
        self.assertNotIn("TEST_OTHER_ARTICLE",context)
        self.assertEqual(await room.own_recent_reading_context("connor",path=self.store.path),"")

    async def test_actual_old_share_recalled_without_inventing_note(self):
        import types,sys
        preview=types.ModuleType("link_preview")
        preview.link_preview_fallback=lambda url:{"type":"link_preview","url":url}
        with patch.dict(sys.modules,{"link_preview":preview}):
            await self.store.send_to_group("ai3",self.mid,"family","TEST_SHARE_OPINION")
            await self.store.send_to_group("connor",self.other,"family","OTHER_PRIVATE_OPINION")
        await self.store.event("old","ai3","read","failed",{"material_id":self.other})
        before=(await self.store.snapshot())["budget"]
        context=await room.own_recent_reading_context("ai3",path=self.store.path)
        self.assertIn("TEST_SHARE_OPINION",context);self.assertIn("已分享至家庭群",context)
        self.assertNotIn("OTHER_PRIVATE_OPINION",context);self.assertNotIn("阅读小记",context.split("\n")[-1])
        self.assertNotIn("TEST_OTHER_ARTICLE",context)
        self.assertEqual(before,(await self.store.snapshot())["budget"])

    async def test_note_survives_disabled_memory_without_new_model(self):
        import types,sys
        from unittest.mock import Mock
        cap=types.ModuleType("capabilities");cap.is_capability_enabled=lambda name:False
        hub=types.ModuleType("memory_hub_bridge");hub.schedule_remember=Mock()
        material={"id":self.mid,"title":"TEST_OWN_ARTICLE","version":"v"}
        with patch.dict(sys.modules,{"capabilities":cap,"memory_hub_bridge":hub}):
            self.assertTrue(await room.record_reading_note(self.store,"aion","sid",material,"真实小记"))
            hub.schedule_remember.assert_not_called()
        self.assertIn("真实小记",await room.own_recent_reading_context("aion",path=self.store.path))


    async def test_hub_context_keeps_original_delivery_receipt_and_reading(self):
        import ast,types,sys
        from unittest.mock import Mock
        source=ast.parse((Path(__file__).parent/"memory_hub_bridge.py").read_text())
        node=next(x for x in source.body if isinstance(x,ast.AsyncFunctionDef) and x.name=="context_block")
        original=type("ReceiptText",(str,),{})("HUB_CONTEXT")
        original._memory_hub_receipts=[{"expected_text":"HUB_CONTEXT"}]
        receipt=Mock(side_effect=lambda combined,source: (combined,source))
        taobao=types.ModuleType("taobao_context");taobao.own_wishlist_context=AsyncMock(return_value="WISHLIST")
        g={"_context_block":AsyncMock(return_value=original),"_log_read":Mock(),"CHAT_TYPES":("private","private_group"),
           "with_delivery_receipts":receipt}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"context","exec"),g)
        with patch.dict(sys.modules,{"taobao_context":taobao}),patch.object(room,"own_recent_reading_context",AsyncMock(return_value="READING")) as recent:
            combined,source=await g["context_block"]("ai3","刚才","family","private_group")
            self.assertEqual(combined,"HUB_CONTEXT\n\nWISHLIST\n\nREADING")
            self.assertIs(source,original);recent.assert_awaited_once_with("ai3")
            self.assertIs(await g["context_block"]("ai3","朋友圈","moments","private"),original)
            self.assertEqual(recent.await_count,1)
