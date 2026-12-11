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
