import json
import unittest
from rich_ui_stream import RichUIStream, EMPTY_TEXT, validated_attachment
from rich_ui_protocol import FALLBACK

SPEC={"v":1,"title":"Test","children":[{"type":"text","text":"[MUSIC:test] [ALARM:inside] [转账:20元] https://example.invalid"}]}
FENCE="```aion-ui\n"+json.dumps(SPEC,ensure_ascii=False)+"\n```"

def collect(chunks, success=True):
    f=RichUIStream()
    out="".join(f.feed(c) for c in chunks)+f.finish(success=success)
    return out, f.attachments()

class StreamTests(unittest.TestCase):
    def test_all_two_chunk_boundaries(self):
        source="Hello\n"+FENCE+"\nWorld"
        for split in range(len(source)+1):
            with self.subTest(split=split):
                out,atts=collect([source[:split],source[split:]])
                self.assertEqual(out,"Hello\nWorld")
                self.assertEqual(json.loads(atts[0]["spec"]),SPEC)

    def test_character_at_a_time_crlf(self):
        source=("Hello\n"+FENCE+"\nWorld").replace("\n","\r\n")
        out,atts=collect(source)
        self.assertEqual(out,"Hello\nWorld")
        self.assertEqual(json.loads(atts[0]["spec"]),SPEC)

    def test_normal_text_is_immediate(self):
        f=RichUIStream()
        self.assertEqual(f.feed("普通聊天"),"普通聊天")
        self.assertEqual(f.feed("继续"),"继续")
        self.assertEqual(f.finish(),"")
        self.assertEqual(f.attachments(),[])

    def test_non_ui_fences_and_examples(self):
        for text in ("hi\n```python\nprint(1)\n```\nend", "````markdown\n"+FENCE+"\n````", "> "+FENCE.replace("\n","\n> "), "hi ```aion-ui"):
            with self.subTest(text=text):
                self.assertEqual(collect(text),(text,[]))

    def test_incomplete_bad_multiple_case_variants(self):
        for source in (FENCE[:-3],FENCE+"\n"+FENCE,FENCE.replace("aion-ui","AION-UI"),FENCE.replace("aion-ui","aion-ui extra"),"```aion-ui\n[ALARM:bad]"):
            out,atts=collect(source)
            self.assertEqual(out,FALLBACK)
            self.assertEqual(atts,[])

    def test_ui_only_and_completed_attachment(self):
        out,atts=collect(FENCE)
        self.assertEqual(out,EMPTY_TEXT)
        self.assertEqual(len(atts),1)
        self.assertEqual(validated_attachment(atts),atts[0])

    def test_cancellation_even_after_valid_close_never_attaches(self):
        f=RichUIStream()
        self.assertEqual(f.feed(FENCE+"\n"),"")
        self.assertEqual(f.attachments(),[])
        self.assertEqual(f.finish(success=False),"")
        self.assertEqual(f.attachments(),[])

    def test_oversize_payload_and_header_fail_closed(self):
        for source in ("```aion-ui\n"+"x"*20000+"[ALARM:bad]\n```\n", "```"+" "*300+"aion-ui\n[ALARM:bad]\n```\n"):
            out,atts=collect(source)
            self.assertEqual(out,FALLBACK)
            self.assertFalse(atts)

    def test_one_attachment_and_strict_shape(self):
        atts=collect(FENCE)[1]
        for items in (atts*2,[dict(atts[0],v=True)],[dict(atts[0],url="https://invalid")],[dict(atts[0],spec="{}")]):
            self.assertIsNone(validated_attachment(items))
        self.assertIsNone(validated_attachment(None))


class WrapperTests(unittest.IsolatedAsyncioTestCase):
    async def test_attempt_preserves_status_and_hides_payload(self):
        from rich_ui_stream import isolate_model_stream, take_ui_attachments, ui_seen
        from stream_safety import StreamActivity
        meta={"prompt_tokens":12}
        async def source():
            yield "Hello\n"
            yield "STATUS:thinking"
            for c in FENCE:
                yield c
            yield "\nWorld"
        chunks=[c async for c in isolate_model_stream(source(),meta,status_prefix="STATUS:")]
        self.assertIn("STATUS:thinking",chunks)
        self.assertTrue(any(isinstance(c,StreamActivity) for c in chunks))
        self.assertEqual("".join(c for c in chunks if not c.startswith("STATUS:")),"Hello\nWorld")
        self.assertTrue(ui_seen(meta))
        self.assertEqual(meta["prompt_tokens"],12)
        self.assertEqual(json.loads(take_ui_attachments(meta)[0]["spec"]),SPEC)
        self.assertFalse(take_ui_attachments(meta))

    async def test_retry_cancellation_and_provider_failure_do_not_reuse(self):
        import asyncio
        from rich_ui_stream import isolate_model_stream, take_ui_attachments
        meta={}
        async def source():
            yield FENCE
        async def failure():
            yield FENCE+"\n"
            raise RuntimeError("offline")
        await self._consume(isolate_model_stream(source(),meta,status_prefix="STATUS:"))
        with self.assertRaises(RuntimeError):
            await self._consume(isolate_model_stream(failure(),meta,status_prefix="STATUS:"))
        self.assertFalse(take_ui_attachments(meta))
        cancel=asyncio.Event();cancel.set()
        await self._consume(isolate_model_stream(source(),meta,status_prefix="STATUS:",cancel_event=cancel))
        self.assertFalse(take_ui_attachments(meta))
        meta["provider_error"]="offline"
        await self._consume(isolate_model_stream(source(),meta,status_prefix="STATUS:"))
        self.assertFalse(take_ui_attachments(meta))

    async def test_stop_after_first_chunk_discards(self):
        from rich_ui_stream import isolate_model_stream,take_ui_attachments
        meta={}
        async def source():
            yield FENCE+"\n"
            yield "end"
        it=isolate_model_stream(source(),meta,status_prefix="STATUS:")
        await anext(it)
        await it.aclose()
        self.assertFalse(take_ui_attachments(meta))

    async def test_error_marker_and_final_save_gate(self):
        from rich_ui_stream import isolate_model_stream,take_ui_attachments
        meta={}
        async def source():
            yield FENCE+"\n"
            yield "[Gemini"
            yield "错误] offline"
        await self._consume(isolate_model_stream(source(),meta,status_prefix="STATUS:"))
        self.assertFalse(take_ui_attachments(meta))
        async def good():
            yield FENCE
        await self._consume(isolate_model_stream(good(),meta,status_prefix="STATUS:"))
        self.assertFalse(take_ui_attachments(meta,success=False))

    async def test_total_hidden_budget(self):
        from rich_ui_stream import isolate_model_stream,take_ui_attachments
        meta={}
        async def source():
            yield "```aion-ui\n"
            yield "x"*40000
        with self.assertRaisesRegex(ValueError,"stream limit"):
            await self._consume(isolate_model_stream(source(),meta,status_prefix="STATUS:"))
        self.assertFalse(take_ui_attachments(meta))

    async def _consume(self,source):
        return [c async for c in source]

if __name__=="__main__":unittest.main()
