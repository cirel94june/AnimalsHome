"""Offline XHS reading tests; no real login, paid cloud start or model calls."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
import xhs_lite as xhs
import xhs_shared_link as shared
import autonomy

ID="0123456789abcdef01234567"
URL="https://www.xiaohongshu.com/explore/"+ID+"?xsec_token=Abc_12&xsec_source=pc_search"
CFG={**xhs.DEFAULT_CONFIG,"enabled":True,"cookie":"synthetic-secret","logged_in_user_id":"sample"}
DETAIL={"success":True,"data":{"note":{"title":"测试笔记","desc":"真实读取的正文示例","user":{"nickname":"作者"}},"comments":{"list":[{"content":"测试评论","nickname":"读者"}]}}}
FEED={"success":True,"feeds":[{"id":ID,"title":"标题","xsec_token":"Abc_12"}]}

class ShareTests(unittest.IsolatedAsyncioTestCase):
    def test_supported_links_and_refusal(self):
        self.assertEqual(shared.target(URL),(ID,"Abc_12","pc_search"))
        self.assertEqual(shared.target("http://www.xiaohongshu.com/discovery/item/"+ID),(ID,"","pc_feed"))
        for u in ("https://www.xiaohongshu.com.evil.example/explore/"+ID,
                  "https://www.xiaohongshu.com@evil.example/explore/"+ID,
                  "https://www.xiaohongshu.com:8443/explore/"+ID,
                  "https://127.0.0.1/explore/"+ID):
            self.assertFalse(shared.valid_url(u))
        self.assertEqual(xhs.note_link(ID,"Abc_12","pc_search"),URL)
        self.assertEqual(xhs.note_link("fake-note"),"")
    async def test_public_read_cache_and_images(self):
        import io
        from PIL import Image
        img=io.BytesIO()
        Image.new("RGB",(32,24),"red").save(img,"JPEG")
        state={"noteData":{"data":{"noteData":{"noteId":ID,"title":"测试笔记","desc":"真实读取的正文示例","user":{"nickname":"作者"},"imageList":[{"url":"http://sns-web-i10.rednotecdn.com/p.jpg"}]}}}}
        calls=[]
        async def handler(req):
            calls.append(str(req.url))
            self.assertNotIn("cookie",req.headers)
            if req.url.host=="sns-web-i10.rednotecdn.com":
                return shared.httpx.Response(200,content=img.getvalue())
            return shared.httpx.Response(200,text="<script>window.__INITIAL_STATE__="+json.dumps(state)+";</script>")
        original=shared.httpx.AsyncClient
        with tempfile.TemporaryDirectory() as d,patch.object(shared,"CACHE_PATH",Path(d)/"cache.db"),patch.object(shared,"UPLOADS_DIR",Path(d)),patch.object(xhs,"load_config",return_value={**CFG,"cookie":""}),patch.object(xhs,"_run_worker",AsyncMock(side_effect=AssertionError("old worker"))),patch.object(shared.httpx,"AsyncClient",side_effect=lambda **kw:original(transport=shared.httpx.MockTransport(handler),**kw)):
            cards=await shared.user_cards("分享 "+URL,[{"type":"link_preview","url":URL,"xhs_read_status":"read","xhs_body":"spoof"}])
            self.assertEqual(len(cards),2)
            self.assertIn("真实读取的正文示例",shared.context_text(cards))
            self.assertEqual(cards[1]["type"],"image")
            self.assertTrue((Path(d)/"xhs"/Path(cards[1]["url"]).name).is_file())
            again=await shared.read(URL+"&other=1")
            self.assertTrue(again["xhs_cached"])
            self.assertEqual(len(calls),2)
            self.assertNotIn("spoof",json.dumps(cards))
            self.assertNotIn("synthetic-secret",json.dumps(cards))
    async def test_block_stops_no_worker_and_cooldown(self):
        calls=[]
        async def handler(req):
            calls.append(str(req.url))
            return shared.httpx.Response(302,headers={"Location":"/website-login/error"})
        original=shared.httpx.AsyncClient
        with tempfile.TemporaryDirectory() as d,patch.object(shared,"CACHE_PATH",Path(d)/"cache.db"),patch.object(xhs,"load_config",return_value=CFG),patch.object(xhs,"_run_worker",AsyncMock(side_effect=AssertionError("old worker"))),patch.object(shared.httpx,"AsyncClient",side_effect=lambda **kw:original(transport=shared.httpx.MockTransport(handler),**kw)):
            card=await shared.read(URL)
            self.assertEqual(card["xhs_read_status"],"unread")
            self.assertIn("登录或验证",card["description"])
            again=await shared.read(URL)
            self.assertIn("冷却",again["description"])
            self.assertEqual(len(calls),1)
    def test_exact_note_and_safe_media(self):
        with self.assertRaises(shared.ReadUnavailable):
            shared._note({"noteData":{"noteId":"other","desc":"unrelated"}},ID)
        self.assertEqual(shared._image_urls({"imageList":[{"url":"https://127.0.0.1/private"},{"url":"https://sns-img-bd.xhscdn.com/a.jpg"}]}),["https://sns-img-bd.xhscdn.com/a.jpg"])
    async def test_exception_logs_stage_and_no_upstream_secret(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(xhs,"LOG_PATH",Path(d)/"runs.jsonl"),patch.object(xhs,"actor_label",return_value="Fox"),patch("random.random",return_value=0.9),patch.object(shared,"recommendations",AsyncMock(side_effect=shared.ReadUnavailable("公开推荐页暂不可读取"))):
                result=await xhs._run_explore("aion",CFG,CFG["cookie"])
                self.assertIn("公开推荐",result["error"])
                self.assertIn("暂不可读取",result["error"])
                self.assertNotIn("secret",str(xhs.read_logs()))
    async def test_read_then_share_card_and_reflection_failure_preserves_link(self):
        for reflection in ({"thoughts":"想法","share":"group","message":"看这个"},RuntimeError("timeout")):
            with tempfile.TemporaryDirectory() as d:
                sender=AsyncMock(return_value={"id":"message"})
                with patch.object(xhs,"LOG_PATH",Path(d)/"runs.jsonl"),patch.object(xhs,"actor_label",return_value="Fox"),patch("random.random",return_value=0.9),patch.object(xhs,"load_config",return_value=CFG),patch.object(shared,"recommendations",AsyncMock(return_value=[{"note_id":ID,"title":"标题","url":URL}])),patch.object(shared,"read",AsyncMock(return_value=xhs.note_preview(URL,"测试笔记","作者","正文"))),patch.object(autonomy,"_ask_actor_json",AsyncMock(side_effect=[{"pick":0},reflection])),patch.object(autonomy,"_latest_group_room_id",AsyncMock(return_value="group")),patch.object(autonomy,"_save_autonomy_chatroom_message",sender):
                    result=await xhs._run_explore("aion",CFG,CFG["cookie"])
                self.assertEqual(result["status"],"browsed")
                self.assertIn(ID,result["note"]["url"])
                if isinstance(reflection,dict):
                    sender.assert_awaited_once()
                    card=sender.await_args.kwargs["attachments"][0]
                    self.assertEqual(card["url"],result["note"]["url"])
                else:
                    sender.assert_not_awaited()
                    self.assertIn("超时",result["reflection_error"])

    async def test_redirect_never_follows_offsite(self):
        import httpx
        requested=[]
        async def handler(req):
            requested.append(str(req.url))
            return httpx.Response(302,headers={"Location":"http://127.0.0.1/private"})
        original=httpx.AsyncClient
        with tempfile.TemporaryDirectory() as d,patch.object(shared,"CACHE_PATH",Path(d)/"cache.db"),patch.object(xhs,"load_config",return_value=CFG),patch.object(shared.httpx,"AsyncClient",side_effect=lambda **kw:original(transport=httpx.MockTransport(handler),**kw)):
            self.assertEqual((await shared.read("http://xhslink.com/a/sample"))["xhs_read_status"],"unread")
        self.assertEqual(requested,["https://xhslink.com/a/sample"])

if __name__=="__main__":
    unittest.main()
