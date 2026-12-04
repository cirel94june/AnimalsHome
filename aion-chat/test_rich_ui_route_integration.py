"""Actual route/transport/SQLite regression probes using only synthetic input."""
import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import aiosqlite
from routes import chat, chatroom
from rich_ui_stream import isolate_model_stream, take_ui_attachments

SPEC={"v":1,"title":"Test","children":[{"type":"text","text":"[MUSIC:inside] [ALARM:inside] [转账:20元] https://example.invalid"}]}
FENCE="```aion-ui\n"+json.dumps(SPEC,ensure_ascii=False)+"\n```"


class TTS:
    def __init__(self):self.parts=[]
    async def feed_async(self,text):self.parts.append(text)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def _source(self):
        for c in "Hello\n"+FENCE+"\nWorld":
            yield c

    async def test_real_private_transport_does_not_expose_payload(self):
        for mode in ("legacy","safe_live"):
            meta={};queue=asyncio.Queue();tts=TTS()
            def factory():return isolate_model_stream(self._source(),meta,status_prefix=chat.CLI_STATUS_PREFIX)
            result,visible,_,retry=await chat._consume_chat_realtime_stream(factory,queue,model_key="TEST",tts_streamer=tts,transport_mode=mode)
            self.assertFalse(retry)
            self.assertIsNone(result.stop_reason)
            self.assertEqual(result.committed_text,"Hello\nWorld")
            self.assertEqual(visible,"Hello\nWorld")
            self.assertEqual("".join(tts.parts),"Hello\nWorld")
            self.assertEqual("".join(queue.get_nowait().get("content","") for _ in range(queue.qsize())),"Hello\nWorld")
            self.assertEqual(json.loads(take_ui_attachments(meta)[0]["spec"]),SPEC)

    async def test_real_room_transport_does_not_expose_payload(self):
        for mode in ("legacy","safe_live"):
            meta={};queue=asyncio.Queue();tts=TTS()
            def factory():return isolate_model_stream(self._source(),meta,status_prefix=chatroom.CLI_STATUS_PREFIX)
            outcome=await chatroom._consume_chatroom_realtime_stream(factory,queue,chunk_type="aion_chunk",model_key="TEST",tts_streamer=tts,transport_mode=mode)
            self.assertFalse(outcome.manual_retry_required)
            self.assertIsNone(outcome.result.stop_reason)
            self.assertEqual(outcome.result.committed_text,"Hello\nWorld")
            self.assertEqual(outcome.visible_text,"Hello\nWorld" if mode=="safe_live" else "")
            self.assertEqual("".join(tts.parts),"Hello\nWorld" if mode=="safe_live" else "")
            self.assertEqual("".join(queue.get_nowait().get("content","") for _ in range(queue.qsize())),"Hello\nWorld")
            self.assertEqual(json.loads(take_ui_attachments(meta)[0]["spec"]),SPEC)

    async def test_real_room_save_history_edit_and_user_spoof(self):
        async with aiosqlite.connect(":memory:") as db:
            await db.executescript("""
              CREATE TABLE chatroom_rooms(id TEXT,type TEXT,updated_at REAL);
              CREATE TABLE chatroom_messages(id TEXT,room_id TEXT,sender TEXT,content TEXT,attachments TEXT,reasoning_content TEXT,created_at REAL);
              INSERT INTO chatroom_rooms VALUES('room','group',0);
            """)
            @asynccontextmanager
            async def get_db():yield db
            with (
                patch.object(chatroom,"get_db",get_db),
                patch.object(chatroom,"broadcast_synced",new=AsyncMock()),
                patch.object(chatroom,"connor_1v1_on_message"),
                patch.object(chatroom,"_with_link_previews",new=AsyncMock(side_effect=lambda text,atts:atts)) as preview,
                patch.object(chatroom,"with_band_vibration_attachment",new=AsyncMock(side_effect=lambda msg_id,atts:atts)),
            ):
                for actor in ("aion","connor","ai3"):
                    meta={}
                    clean="".join([c async for c in isolate_model_stream(self._source(),meta,status_prefix=chatroom.CLI_STATUS_PREFIX)])
                    msg=await chatroom._save_msg("room",actor,clean,actor,usage_meta=meta,auto_tts=False)
                    self.assertEqual(msg["content"],"Hello\nWorld")
                    self.assertEqual(json.loads(msg["attachments"][0]["spec"]),SPEC)
                    self.assertNotIn("inside",preview.await_args.args[0])
                    self.assertFalse(take_ui_attachments(meta))
                    cur=await db.execute("SELECT * FROM chatroom_messages WHERE id=?",(actor,))
                    restored=chatroom._chatroom_message_dict(await cur.fetchone())
                    self.assertEqual(restored["attachments"],msg["attachments"])
                    await chatroom.update_message(actor,chatroom.MsgUpdate(content="edited"))
                    cur=await db.execute("SELECT * FROM chatroom_messages WHERE id=?",(actor,))
                    self.assertEqual(chatroom._chatroom_message_dict(await cur.fetchone())["attachments"],[])
                spoof={"type":"rich_ui","v":1,"spec":json.dumps(SPEC)}
                msg=await chatroom._save_msg("room","user","spoof","user",attachments=[spoof],auto_tts=False)
                self.assertEqual(msg["attachments"],[])

if __name__=="__main__":unittest.main()
