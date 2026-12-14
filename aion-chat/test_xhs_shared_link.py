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
    async def test_read_and_context_only_from_real_result(self):
        worker=AsyncMock(return_value=DETAIL)
        with patch.object(xhs,"load_config",return_value=CFG),patch.object(xhs,"_run_worker",worker):
            cards=await shared.user_cards("分享 "+URL,[{"type":"link_preview","url":URL,"xhs_read_status":"read","xhs_body":"spoof"}])
        worker.assert_awaited_once()
        self.assertEqual(worker.await_args.args,("get-feed-detail",{"feed_id":ID,"xsec_token":"Abc_12","xsec_source":"pc_search","load_all_comments":True}))
        self.assertEqual(len(cards),1)
        self.assertIn("真实读取的正文示例",shared.context_text(cards))
        self.assertIn("测试评论",shared.context_text(cards))
        self.assertNotIn("spoof",json.dumps(cards))
        self.assertNotIn("synthetic-secret",json.dumps(cards))
    async def test_fail_closed_when_unconfigured_or_rejected(self):
        worker=AsyncMock(return_value={"success":False,"msg":"验证码 secret"})
        for cfg in ({**CFG,"enabled":False},CFG):
            with patch.object(xhs,"load_config",return_value=cfg),patch.object(xhs,"_run_worker",worker):
                card=await shared.read(URL)
            self.assertEqual(card["xhs_read_status"],"unread")
            self.assertNotIn("xhs_body",card)
            self.assertNotIn("secret",json.dumps(card,ensure_ascii=False))
            self.assertIn("请勿编造",shared.context_text([card]))
        worker.assert_awaited_once()
    async def test_account_changed_never_returns_body(self):
        with patch.object(xhs,"load_config",side_effect=[CFG,{**CFG,"cookie":"different"}]),patch.object(xhs,"_run_worker",AsyncMock(return_value=DETAIL)):
            card=await shared.read(URL)
        self.assertEqual(card["xhs_read_status"],"unread")
    async def test_exception_logs_stage_and_no_upstream_secret(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(xhs,"LOG_PATH",Path(d)/"runs.jsonl"),patch.object(xhs,"actor_label",return_value="Fox"),patch("random.random",return_value=0.9),patch.object(xhs,"_run_worker",AsyncMock(side_effect=RuntimeError("云浏览器暂时无法连接 secret"))):
                result=await xhs._run_explore("aion",CFG,CFG["cookie"])
                self.assertIn("首页推荐",result["error"])
                self.assertIn("网络连接失败",result["error"])
                self.assertNotIn("secret",str(xhs.read_logs()))
    async def test_read_then_share_card_and_reflection_failure_preserves_link(self):
        for reflection in ({"thoughts":"想法","share":"group","message":"看这个"},RuntimeError("timeout")):
            with tempfile.TemporaryDirectory() as d:
                sender=AsyncMock(return_value={"id":"message"})
                with patch.object(xhs,"LOG_PATH",Path(d)/"runs.jsonl"),patch.object(xhs,"actor_label",return_value="Fox"),patch("random.random",return_value=0.9),patch.object(xhs,"load_config",return_value=CFG),patch.object(xhs,"_run_worker",AsyncMock(side_effect=[FEED,DETAIL])),patch.object(autonomy,"_ask_actor_json",AsyncMock(side_effect=[{"pick":0},reflection])),patch.object(autonomy,"_latest_group_room_id",AsyncMock(return_value="group")),patch.object(autonomy,"_save_autonomy_chatroom_message",sender):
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

    async def test_redirect_is_upgraded_and_never_follows_offsite(self):
        import httpx
        requested=[]
        async def handler(req):
            requested.append(str(req.url))
            self.assertEqual(req.url.scheme,"https")
            self.assertNotIn("cookie",req.headers)
            return httpx.Response(302,headers={"Location":"http://127.0.0.1/private"})
        original=httpx.AsyncClient
        with patch.object(shared.httpx,"AsyncClient",side_effect=lambda **kw:original(transport=httpx.MockTransport(handler),**kw)):
            self.assertIsNone(await shared.resolve("http://xhslink.com/a/sample"))
        self.assertEqual(requested,["https://xhslink.com/a/sample"])

if __name__=="__main__":
    unittest.main()
