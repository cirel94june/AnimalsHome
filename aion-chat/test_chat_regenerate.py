import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routes import chat as chat_routes


class FakeCursor:
    def __init__(self, row=None):
        self.row = row

    async def fetchone(self):
        return self.row

    async def fetchall(self):
        return []


class FakeDb:
    def __init__(self):
        self.row_factory = None
        self.statements = []

    async def execute(self, sql, params=()):
        self.statements.append((sql, params))
        if "SELECT model FROM conversations" in sql:
            return FakeCursor({"model": "unit-model"})
        return FakeCursor()

    async def commit(self):
        return None


class FakeDbContext:
    async def __aenter__(self):
        return FakeDb()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def fake_get_db():
    return FakeDbContext()


async def fake_stream_ai(*args, **kwargs):
    yield "regenerated"


class ChatRegenerateTests(unittest.IsolatedAsyncioTestCase):
    async def test_regenerate_uses_latest_user_message_as_recall_query(self):
        captured = {}
        timeline = AsyncMock(return_value=[])

        def fake_build_recall_query(topic, keywords, *, query_text, recent_messages, status):
            captured["query_text"] = query_text
            captured["recent_messages"] = recent_messages
            return "unit recall query"

        async def fake_instant_digest(actual_recent):
            captured["actual_recent"] = actual_recent
            return {
                "keywords": [],
                "topic": "unit topic",
                "is_search_needed": False,
                "status": "ok",
            }

        rendered_history = [
            {"role": "user", "content": "older user prompt", "attachments": []},
            {"role": "assistant", "content": "older reply", "attachments": []},
            {"role": "user", "content": "latest user prompt", "attachments": []},
        ]

        patches = [
            patch("routes.chat.get_db", new=fake_get_db),
            patch("routes.chat.resolve_model_key", return_value="unit-model"),
            patch("routes.chat.fetch_merged_timeline", new=timeline),
            patch("routes.chat.render_merged_timeline", return_value=list(rendered_history)),
            patch("routes.chat.load_worldbook", return_value={}),
            patch("routes.chat._insert_private_ability_block", new=AsyncMock(return_value=0)),
            patch("routes.chat.instant_digest", new=fake_instant_digest),
            patch("routes.chat.build_health_summary", new=AsyncMock(return_value="")),
            patch("routes.chat.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("routes.chat._build_recall_query", side_effect=fake_build_recall_query),
            patch("routes.chat.recall_memories", new=AsyncMock(return_value=([], []))),
            patch("routes.chat.stream_ai", new=fake_stream_ai),
            patch("routes.chat.process_schedule_commands", new=AsyncMock(side_effect=lambda text, *a, **k: text)),
            patch("routes.chat._process_home_commands", new=AsyncMock(side_effect=lambda text: text)),
            patch("routes.chat.handle_luckin_commands", new=AsyncMock(side_effect=lambda text: (text, []))),
            patch("routes.chat._process_wish_commands", new=AsyncMock(side_effect=lambda text, **k: text)),
            patch("routes.chat._extract_reply_image_attachments", side_effect=lambda text: (text, [])),
            patch("routes.chat.luckin_payment_attachments", return_value=[]),
            patch("routes.chat.export_conversation", new=AsyncMock()),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch.object(chat_routes.manager, "set_tts_fallback", new=Mock()),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            response = await chat_routes.regenerate_message("conv_test", context_limit=10, history_before=100.0)
            body = ""
            async for chunk in response.body_iterator:
                body += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk

        self.assertLess(timeline.await_args.kwargs["until_ts"], 100.0)
        self.assertFalse(timeline.await_args.kwargs["stable_window"])
        self.assertEqual(captured["query_text"], "latest user prompt")
        self.assertEqual(captured["actual_recent"], rendered_history[-3:])
        self.assertIn('"type": "start"', body)
        self.assertIn("regenerated", body)

    async def test_regenerate_discards_unvalidated_tail_when_stream_breaks(self):
        stream_creations = 0
        lounge_commands = AsyncMock(side_effect=lambda text, **kwargs: (text, []))

        async def interrupted_stream(*args, **kwargs):
            nonlocal stream_creations
            stream_creations += 1
            yield "regenerated partial"
            raise RuntimeError("peer closed connection")

        rendered_history = [
            {"role": "user", "content": "latest user prompt", "attachments": []},
        ]

        patches = [
            patch("routes.chat.get_db", new=fake_get_db),
            patch("routes.chat.resolve_model_key", return_value="unit-model"),
            patch("routes.chat.fetch_merged_timeline", new=AsyncMock(return_value=[])),
            patch("routes.chat.render_merged_timeline", return_value=list(rendered_history)),
            patch("routes.chat.load_worldbook", return_value={}),
            patch("routes.chat._insert_private_ability_block", new=AsyncMock(return_value=0)),
            patch("routes.chat.instant_digest", new=AsyncMock(return_value={
                "keywords": [],
                "topic": "unit topic",
                "is_search_needed": False,
                "status": "ok",
            })),
            patch("routes.chat.build_health_summary", new=AsyncMock(return_value="")),
            patch("routes.chat.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("routes.chat._build_recall_query", return_value="unit recall query"),
            patch("routes.chat.recall_memories", new=AsyncMock(return_value=([], []))),
            patch("routes.chat.stream_ai", new=interrupted_stream),
            patch("routes.chat.process_schedule_commands", new=AsyncMock(side_effect=lambda text, *a, **k: text)),
            patch("routes.chat._process_home_commands", new=AsyncMock(side_effect=lambda text: text)),
            patch("routes.chat.handle_luckin_commands", new=AsyncMock(side_effect=lambda text: (text, []))),
            patch("routes.chat.handle_lounge_visit_commands", new=lounge_commands),
            patch("routes.chat._process_wish_commands", new=AsyncMock(side_effect=lambda text, **k: text)),
            patch("routes.chat._extract_reply_image_attachments", side_effect=lambda text: (text, [])),
            patch("routes.chat.luckin_payment_attachments", return_value=[]),
            patch("routes.chat.with_band_vibration_attachment", new=AsyncMock(side_effect=lambda _id, attachments: attachments)),
            patch("routes.chat.export_conversation", new=AsyncMock()),
            patch.object(chat_routes.manager, "broadcast", new=AsyncMock()),
            patch.object(chat_routes.manager, "set_tts_fallback", new=Mock()),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            response = await chat_routes.regenerate_message("conv_test", context_limit=10)
            body = ""
            async for chunk in response.body_iterator:
                body += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk

        self.assertEqual(stream_creations, 1)
        events = [
            json.loads(block[6:])
            for block in body.split("\n\n")
            if block.startswith("data: ")
        ]
        visible_chunks = [
            event["content"]
            for event in events
            if event.get("type") == "chunk"
        ]
        self.assertEqual(
            visible_chunks,
            ["\n\n[回复失败：连不上线路（中转站或网络连不通），已自动停止生成。]"],
        )
        self.assertNotIn("regenerated partial", "".join(visible_chunks))
        self.assertEqual(lounge_commands.await_count, 0)
        self.assertFalse(any(event.get("type") == "debug" for event in events))
        failures = [event for event in events if event.get("type") == "stream_error"]
        self.assertEqual(len(failures), 1)
        self.assertIn("原消息已保留", failures[0]["content"])
        self.assertNotIn("peer closed connection", failures[0]["content"])


class ChatroomRegenerateRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_connor_regenerate_routes_1v1_and_group_with_cutoff(self):
        from routes import chatroom as cr_routes

        for room_type, expect_1v1 in (("connor_1v1", True), ("group", False)):
            with self.subTest(room_type=room_type):
                row = {"id": "cm_target", "room_id": "r1", "sender": "connor",
                       "content": "old reply", "created_at": 50.0, "attachments": "[]"}
                room = {"id": "r1", "type": room_type, "context_minutes": 20}
                class _Db:
                    row_factory = None
                    async def execute(self, sql, params=()):
                        return FakeCursor(row if "SELECT * FROM chatroom_messages" in sql else None)
                    async def commit(self):
                        return None
                class _Ctx:
                    async def __aenter__(self):
                        return _Db()
                    async def __aexit__(self, *args):
                        return False
                gen_1v1 = AsyncMock()
                reply_grp = AsyncMock()
                with (
                    patch.object(cr_routes, "get_db", return_value=_Ctx()),
                    patch.object(cr_routes, "broadcast_synced", new=AsyncMock()),
                    patch.object(cr_routes, "_load_room_and_messages", new=AsyncMock(return_value=(room, [
                        {"id": "u1", "sender": "user", "content": "hi", "created_at": 10.0, "attachments": []},
                        {"id": "u2", "sender": "user", "content": "later", "created_at": 60.0, "attachments": []},
                    ]))),
                    patch.object(cr_routes, "_room_models", return_value=("m1", "c1")),
                    patch.object(cr_routes, "_generate_connor_reply", new=gen_1v1),
                    patch.object(cr_routes, "_reply_connor", new=reply_grp),
                    patch.object(cr_routes, "spawn_generation_task", side_effect=lambda coro: asyncio.create_task(coro)),
                ):
                    import asyncio
                    body = cr_routes.MsgRegenerate()
                    resp = await cr_routes.regenerate_chatroom_message("cm_target", body)
                    async for _ in resp.body_iterator:
                        pass
                if expect_1v1:
                    self.assertEqual(gen_1v1.await_count, 1)
                    self.assertEqual(reply_grp.await_count, 0)
                    self.assertEqual(gen_1v1.await_args.kwargs["history_before"], 50.0)
                else:
                    self.assertEqual(reply_grp.await_count, 1)
                    self.assertEqual(gen_1v1.await_count, 0)
                    self.assertEqual(reply_grp.await_args.kwargs["history_before"], 50.0)


if __name__ == "__main__":
    unittest.main()
