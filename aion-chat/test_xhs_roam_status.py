"""Regression tests for actual upstream failure versus empty results."""
import tempfile
import types
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
import xhs_lite as xhs
import xhs_shared_link as shared


class XhsRoamStatusTest(unittest.IsolatedAsyncioTestCase):
    async def run_fake(self,responses,asks):
        with tempfile.TemporaryDirectory() as tmp:
            ask=AsyncMock(side_effect=asks)
            stub=types.ModuleType("autonomy")
            stub._ask_actor_json=ask
            listing=responses[0]
            if listing.get("success") is False:
                recommend=AsyncMock(side_effect=shared.ReadUnavailable("平台要求登录"))
            else:
                recommend=AsyncMock(return_value=[{"note_id":n["id"],"url":"https://example.invalid/n","title":n.get("title","title")} for n in listing["feeds"]])
            reader=AsyncMock(return_value={"xhs_read_status":"unread","description":"未取得正文"})
            with patch.dict(sys.modules,{"autonomy":stub}),patch.object(xhs,"actor_label",return_value="Test"),patch.object(xhs,"LOG_PATH",Path(tmp)/"log.jsonl"),patch.object(shared,"recommendations",recommend),patch.object(shared,"read",reader),patch("random.random",return_value=0.9):
                result=await xhs._run_explore("aion",xhs.DEFAULT_CONFIG,"test")
                return result,xhs.read_logs(),ask.await_count,recommend.await_count+reader.await_count

    async def test_empty_success_is_not_error(self):
        result,logs,asks,calls=await self.run_fake([{"success":True,"feeds":[]}],[])
        self.assertEqual(result["status"],"empty")
        self.assertNotIn("error",result)
        self.assertEqual(logs[0]["status"],"empty")
        self.assertEqual((asks,calls),(0,1))

    async def test_platform_failure_is_logged_without_raw_response(self):
        result,logs,asks,calls=await self.run_fake([{"success":False,"feeds":[],"msg":"请登录 secret-example","raw_error":{"code":-100,"secret":"secret-example"}}],[])
        self.assertEqual(result["status"],"failed")
        self.assertIn("登录",result["error"])
        self.assertNotIn("secret-example",str(logs))
        self.assertEqual((asks,calls),(0,1))

    async def test_failed_or_empty_detail_never_claims_read(self):
        for detail in ({"success":False,"msg":"验证码"},{"success":True,"data":{"note":{}}}):
            result,logs,asks,calls=await self.run_fake([{"success":True,"feeds":[{"id":"note","title":"title","desc":"preview"}]},detail],[{"pick":0}])
            self.assertEqual(result["status"],"failed")
            self.assertEqual(logs[0]["status"],"failed")
            self.assertEqual((asks,calls),(1,2))

    def test_diagnostics_do_not_expose_remote_message(self):
        self.assertIn("安全验证",xhs.explore_failure({"success":False,"msg":"captcha secret"}, "listing"))
        self.assertNotIn("secret",xhs.explore_failure({"success":False,"msg":"secret"}, "listing"))
        self.assertIn("平台错误码 -123",xhs.explore_failure({"success":False,"raw_error":{"code":-123}},"listing"))
