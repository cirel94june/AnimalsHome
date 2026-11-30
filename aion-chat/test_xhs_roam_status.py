"""Regression tests for actual upstream failure versus empty results."""
import tempfile
import types
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
import xhs_lite as xhs


class XhsRoamStatusTest(unittest.IsolatedAsyncioTestCase):
    async def run_fake(self,responses,asks,random_value=0.9):
        with tempfile.TemporaryDirectory() as tmp:
            ask=AsyncMock(side_effect=asks)
            stub=types.ModuleType("autonomy")
            stub._ask_actor_json=ask
            worker=AsyncMock(side_effect=responses)
            with patch.dict(sys.modules,{"autonomy":stub}),patch.object(xhs,"actor_label",return_value="Test"),patch.object(xhs,"LOG_PATH",Path(tmp)/"log.jsonl"),patch.object(xhs,"_run_worker",worker),patch("random.random",return_value=random_value):
                result=await xhs._run_explore("aion",xhs.DEFAULT_CONFIG,"test")
                return result,xhs.read_logs(),ask.await_count,worker.await_count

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

    async def test_empty_search_falls_back_once_to_feed(self):
        result,logs,asks,calls=await self.run_fake([
            {"success":True,"feeds":[]},
            {"success":True,"feeds":[]}
        ],[{"keyword":"test"}],random_value=0.1)
        self.assertEqual((result["status"],result["source"],result["fallback_from"]),("empty","feed","search"))
        self.assertEqual((asks,calls),(1,2))
        self.assertEqual(len(logs),1)

    async def test_empty_search_fallback_can_offer_a_real_note(self):
        result,logs,asks,calls=await self.run_fake([
            {"success":True,"feeds":[]},
            {"success":True,"feeds":[{"id":"note","title":"title"}]}
        ],[{"keyword":"test"},{"pick":-1}],random_value=0.1)
        self.assertEqual((result["status"],result["source"]),("skipped","feed"))
        self.assertEqual((asks,calls),(2,2))

    async def test_no_retry_on_auth_challenge_or_ambiguous_search(self):
        for listing in ({"success":False,"raw_error":{"code":-100}},{"success":False,"msg":"captcha"}, {"success":True}):
            result,logs,asks,calls=await self.run_fake([listing],[{"keyword":"test"}],random_value=0.1)
            self.assertEqual(result["status"],"failed")
            self.assertEqual((asks,calls),(1,1))
            self.assertNotIn("fallback_from",result)

    async def test_transport_failure_is_logged_without_raw_error(self):
        result,logs,asks,calls=await self.run_fake([RuntimeError("remote secret-example")],[])
        self.assertEqual(result["status"],"failed")
        self.assertEqual((asks,calls),(0,1))
        self.assertNotIn("secret-example",str(logs))

    async def test_detail_transport_failure_stops_without_reflection(self):
        result,logs,asks,calls=await self.run_fake([
            {"success":True,"feeds":[{"id":"note","title":"title"}]},
            RuntimeError("小红书登录已失效 secret-example")
        ],[{"pick":0}])
        self.assertEqual(result["status"],"failed")
        self.assertIn("登录",result["error"])
        self.assertEqual((asks,calls),(1,2))
        self.assertNotIn("secret-example",str(logs))
