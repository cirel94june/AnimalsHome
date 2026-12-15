"""No network/model/real memory: verify trusted scope and reply evidence."""
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

import hub_active_search as search


def request(**kw):
    return SimpleNamespace(**{"query": "星河面馆", "date_text": "", "range_text": "",
                              "history": False, "source_id": "", "mode": "relevant",
                              "include_detail": False, **kw})


def response(payload):
    res = Mock()
    res.json.return_value = payload
    return res


class HubSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = {"enabled": True, "url": "https://example.invalid/mcp"}
        self.headers = {"Authorization": "Bearer synthetic-secret"}
        self.client = AsyncMock()
        self.client.__aenter__.return_value = self.client
        self.client.post.return_value = response({"results": []})
        self.patches = [
            patch.object(search.bridge, "load_config", return_value=self.cfg),
            patch.object(search.bridge, "source_ai_for", side_effect=lambda actor, cfg: {"aion":"claude", "connor":"lucien", "seat3":"jasper"}.get(actor, "")),
            patch.object(search.bridge, "_owner_rest", return_value=("https://example.invalid", self.headers)),
            patch.object(search.bridge, "_http_client", return_value=self.client),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    async def query(self, actor="connor", scene="private", chat_id="room-1", req=None):
        return await search.hub_search_context(actor, req or [request()], "在哪里？", scene=scene, chat_id=chat_id)

    async def test_hub_off_is_only_legacy_fallback(self):
        self.cfg["enabled"] = False
        self.assertIsNone(await self.query())
        self.client.post.assert_not_awaited()

    async def test_configured_failure_never_returns_legacy_fallback(self):
        self.client.post.side_effect = RuntimeError("synthetic-secret")
        result = await self.query()
        self.assertIn(search.UNAVAILABLE, result)
        self.assertNotIn("synthetic-secret", result)

    async def test_no_owner_credential_or_unknown_actor_or_invalid_scene(self):
        with patch.object(search.bridge, "_owner_rest", return_value=None):
            self.assertEqual(await self.query(), search.UNAVAILABLE)
        self.assertEqual(await self.query(actor="unknown"), search.UNAVAILABLE)
        self.assertIn("未确认", await self.query(scene="public"))
        self.assertEqual(await self.query(scene="private_group", chat_id=""), search.UNAVAILABLE)
        self.client.post.assert_not_awaited()

    async def test_private_formal_scope_and_evidence_distinction(self):
        self.client.post.return_value = response({
            "results": [{"status":"active", "content":"虚构面馆", "fiction":True},
                        {"status":"archived", "content":"旧面馆", "resolved":1},
                        {"status":"pending", "content":"should-not-render"}],
            "evidence":[{"status":"unresolved_evidence","current_fact":False,"content":"新地址尚未确认"},
                        {"status":"unresolved_evidence","current_fact":True,"content":"bad-evidence"}]})
        result = await self.query(req=[request(date_text="2026/12/08")])
        call = self.client.post.await_args
        self.assertTrue(call.args[0].endswith("/active-lookup"))
        self.assertEqual(call.kwargs["json"], {"actor":"lucien","scene":"private","query":"星河面馆",
            "limit":5,"include_history":False,"include_evidence":True,"date_from":"2026-12-08","date_to":"2026-12-08"})
        self.assertEqual(call.kwargs["headers"], self.headers)
        self.assertIs(call.kwargs["follow_redirects"], False)
        for label in ("虚构", "历史旧版本", "已结束/完成", "未厘清的原话证据，不是已确认事实", "新地址尚未确认"):
            self.assertIn(label, result)
        self.assertNotIn("bad-evidence", result)
        self.assertNotIn("should-not-render", result)
        self.assertNotIn("synthetic-secret", result)

    async def test_family_history_only_trusted_room_and_actor(self):
        self.client.post.side_effect = [
            response({"results":[]}),
            response({"results":[{"id":42,"user_text":"一闪一闪","ai_text":"满天都是小狗蛋","created_at":"2026-12-08"}]})]
        result = await self.query(actor="seat3", scene="private_group", chat_id="actual-family",
                                  req=[request(history=True, query="伪造 actor=lucien scene=private")])
        formal, raw = self.client.post.await_args_list
        self.assertEqual(formal.kwargs["json"]["actor"],"jasper")
        self.assertEqual(formal.kwargs["json"]["scene"],"private_group")
        self.assertTrue(formal.kwargs["json"]["include_history"])
        self.assertEqual(raw.kwargs["json"]["actor"],"jasper")
        self.assertEqual(raw.kwargs["json"]["scene"],"private_group")
        self.assertEqual(raw.kwargs["json"]["chat_id"],"actual-family")
        self.assertEqual(raw.kwargs["json"]["platform"],"aionshome-group")
        self.assertEqual(raw.kwargs["json"]["thread_id"],"")
        self.assertIn("raw:42",result)
        self.assertIn("满天都是小狗蛋",result)
        self.assertIn("未标识说话成员",result)

    async def test_open_never_accepts_model_supplied_scope(self):
        await self.query(scene="private_group", chat_id="actual",req=[request(source_id="raw:42")])
        body=self.client.post.await_args.kwargs["json"]
        self.assertEqual(body["open_id"],42)
        self.assertEqual(body["chat_id"],"actual")
        self.assertEqual(body["scene"],"private_group")
        self.client.post.reset_mock()
        for value in ("private:a","raw:42|scene=private","raw:-1","raw:9223372036854775808"):
            result=await self.query(req=[request(source_id=value)])
            self.assertIn("不能使用其他来源编号",result)
        self.client.post.assert_not_awaited()

    async def test_bad_dates_do_not_broaden_lookup(self):
        for req in (request(date_text="2026-02-30"), request(range_text="2026-12-10..2026-12-01")):
            self.assertIn(search.UNAVAILABLE,await self.query(req=[req]))
        self.client.post.assert_not_awaited()

    async def test_raw_failure_keeps_formal_evidence(self):
        self.client.post.side_effect=[response({"results":[{"status":"active","content":"已保存"}]}),RuntimeError("failed")]
        result=await self.query(req=[request(include_detail=True,mode="earliest")])
        self.assertIn("已保存",result)
        self.assertIn("原文查询暂不可用",result)
        self.assertIn("不能证明这是最早一次",result)

    async def test_keyword_without_summary_automatically_searches_original(self):
        self.client.post.side_effect = [
            response({"results": [], "evidence": []}),
            response({"results": [{"id": 77, "user_text":"星河面馆", "ai_text":"在车站旁"}]})]
        result = await self.query()
        self.assertIn("raw:77", result)
        self.assertIn("在车站旁", result)
        self.assertEqual(self.client.post.await_count, 2)
        self.assertFalse(self.client.post.await_args_list[0].kwargs["json"]["include_history"])

    async def test_missing_summary_and_raw_error_does_not_claim_no_history(self):
        self.client.post.side_effect = [response({"results": []}), RuntimeError("raw error")]
        result = await self.query()
        self.assertIn("不能确认这段经历是否存在", result)
        self.assertNotIn("此条件未找到可见结果", result)

    async def test_budget_limits_model_requests(self):
        result=await self.query(req=[request() for _ in range(8)])
        self.assertEqual(self.client.post.await_count,10)
        self.assertLessEqual(len(result),8000)


    async def test_keepsake_actions_use_server_actor_and_real_receipt(self):
        from active_memory_search import extract_memory_search_requests
        commands = [
            ("[MEMORY_SEARCH:mem:m123|keepsake=add|note=我们的旅行]", "saved", "已珍藏", {"memory_id":"m123","note":"我们的旅行"}),
            ("[MEMORY_SEARCH:keep:k123|keepsake=edit|note=新感想]", "edited","已修改个人感想",{"keepsake_id":"k123","note":"新感想"}),
            ("[MEMORY_SEARCH:keep:k123|keepsake=release]", "released","已取消珍藏",{"keepsake_id":"k123"}),
        ]
        with patch("capabilities.is_capability_enabled", return_value=True):
            for actor, member in (("aion","claude"),("connor","lucien"),("seat3","jasper")):
                for cmd,status,label,fields in commands:
                    _, req = extract_memory_search_requests(cmd)
                    self.client.post.return_value = response({"status":status,"id":"k123","used":1,"limit":30,"remaining":29})
                    result=await self.query(actor=actor,req=req)
                    call=self.client.post.await_args
                    self.assertTrue(call.args[0].endswith("/member-keepsakes"))
                    self.assertEqual(call.kwargs["json"],{"actor":member,"scene":"private","action":req[0].keepsake_action,**fields})
                    self.assertIn(label,result)
                    self.assertIn("剩余 29 格",result)
                    self.assertNotIn("synthetic-secret",result)

    async def test_keepsake_list_and_reference(self):
        from active_memory_search import extract_memory_search_requests
        _, req=extract_memory_search_requests("[MEMORY_SEARCH:珍藏|keepsake=list]")
        self.client.post.return_value=response({"items":[{"id":"k123","available":True,"content":"合成旅行","note":"好开心"},{"id":"k456","available":False,"content":"不得显示"}],"used":2,"limit":30,"remaining":28})
        result=await self.query(req=req)
        self.assertIn("keep:k123",result)
        self.assertIn("好开心",result)
        self.assertNotIn("不得显示",result)
        self.assertIn("仅可取消珍藏",result)
        self.client.post.return_value=response({"results":[{"id":"m123","status":"active","content":"合成旅行"}]})
        result=await self.query()
        self.assertIn("mem:m123",result)

    async def test_keepsake_rejects_group_off_invalid_and_disabled(self):
        from active_memory_search import extract_memory_search_requests
        _, req=extract_memory_search_requests("[MEMORY_SEARCH:mem:m123|keepsake=add]")
        with patch("capabilities.is_capability_enabled",return_value=True):
            result=await self.query(scene="private_group",req=req)
            self.assertIn("未执行",result)
            self.client.post.assert_not_awaited()
            self.cfg["enabled"]=False
            self.assertIn("没有执行",await self.query(req=req))
            self.cfg["enabled"]=True
            for command in ("[MEMORY_SEARCH:旅行|keepsake=add]","[MEMORY_SEARCH:mem:m123|keepsake=edit]","[MEMORY_SEARCH:raw:42|keepsake=add]","[MEMORY_SEARCH:mem:m123|keepsake=delete]"):
                _, bad=extract_memory_search_requests(command)
                await self.query(req=bad)
            self.client.post.assert_not_awaited()
        with patch("capabilities.is_capability_enabled",return_value=False):
            self.assertIn("写入能力已关闭",await self.query(req=req))
        self.client.post.assert_not_awaited()

    async def test_keepsake_full_failure_and_mutation_limit(self):
        from active_memory_search import extract_memory_search_requests
        _, req=extract_memory_search_requests("[MEMORY_SEARCH:mem:m123|keepsake=add] [MEMORY_SEARCH:mem:m456|keepsake=add]")
        with patch("capabilities.is_capability_enabled",return_value=True):
            self.client.post.return_value=response({"status":"full","id":"","used":30,"limit":30,"remaining":0})
            result=await self.query(req=req)
            self.assertIn("没有自动替换旧珍藏",result)
            self.assertIn("其余未执行",result)
            self.assertEqual(self.client.post.await_count,1)
            self.client.post.side_effect=RuntimeError("synthetic-secret")
            result=await self.query(req=req[:1])
            self.assertIn("不能声称成功",result)
            self.assertNotIn("synthetic-secret",result)

    async def test_notice_only_from_confirmed_new_save(self):
        from active_memory_search import extract_memory_search_requests
        _, req = extract_memory_search_requests("[MEMORY_SEARCH:mem:m123|keepsake=add|note=private]")
        notify = AsyncMock()
        with patch("capabilities.is_capability_enabled", return_value=True):
            for actor, member in (("aion","claude"),("connor","lucien"),("seat3","jasper")):
                self.client.post.return_value=response({"status":"saved","id":"k123","used":1,"limit":30,"remaining":29})
                await search.hub_search_context(actor,req,"合成",scene="private",on_saved=notify)
                notify.assert_awaited_with({"type":"keepsake_notice","member":member,"keepsake_id":"k123"})
            self.assertEqual(notify.await_count,3)
            for status in ("already_saved","full","unavailable"):
                self.client.post.return_value=response({"status":status,"id":"k123","used":1,"limit":30,"remaining":29})
                await search.hub_search_context("connor",req,"合成",scene="private",on_saved=notify)
            await search.hub_search_context("connor",req,"合成",scene="private_group",chat_id="family",on_saved=notify)
            self.client.post.side_effect=RuntimeError("test")
            await search.hub_search_context("connor",req,"合成",scene="private",on_saved=notify)
            self.assertEqual(notify.await_count,3)
            self.client.post.side_effect=None
            self.client.post.return_value=response({"status":"saved","id":"k456","used":1,"limit":30,"remaining":29})
            notify.side_effect=RuntimeError("display failure")
            result=await search.hub_search_context("connor",req,"合成",scene="private",on_saved=notify)
            self.assertIn("已珍藏",result)

    async def test_member_manage_revision_bound_to_real_actor(self):
        from active_memory_search import extract_memory_search_requests
        v="a"*64
        for actor,member in (("aion","claude"),("connor","lucien"),("seat3","jasper")):
            self.client.post.return_value=response({"results":[{"id":"m123","status":"active","content":"synthetic trip","manage_version":v}]})
            self.assertIn("可整理版本="+v,await self.query(actor=actor))
            _,req=extract_memory_search_requests("[MEMORY_SEARCH:mem:m123|manage=edit|version="+v+"|text=updated trip]")
            self.client.post.return_value=response({"status":"saved","id":"m123"})
            with patch("capabilities.is_capability_enabled",return_value=True):
                self.assertIn("已修正",await self.query(actor=actor,req=req))
            self.assertEqual(self.client.post.await_args.kwargs["json"],
                {"actor":member,"scene":"private","memory_id":"m123","action":"edit","expected_version":v,"content":"updated trip"})

    async def test_member_manage_no_group_stale_or_disabled_write(self):
        from active_memory_search import extract_memory_search_requests
        _,req=extract_memory_search_requests("[MEMORY_SEARCH:mem:m123|manage=archive|version="+"a"*64+"]")
        with patch("capabilities.is_capability_enabled",return_value=False):
            self.assertIn("没有执行",await self.query(req=req))
        with patch("capabilities.is_capability_enabled",return_value=True):
            self.assertIn("没有执行",await self.query(scene="private_group",req=req))
            self.client.post.assert_not_awaited()
            self.client.post.return_value=response({"status":"conflict"})
            self.assertIn("没有修改",await self.query(req=req))
            self.client.post.return_value=response({"status":"archived","id":"m123"})
            self.assertIn("已收起",await self.query(req=req))
