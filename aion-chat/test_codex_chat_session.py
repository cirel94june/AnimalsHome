import unittest
from unittest.mock import patch
import codex_chat_session as s

def m(text, role="user", tag=None):
    x={"role":role,"content":text}
    if tag:x["_context"]=tag
    return x

def context(*rows, clock="today", persona="fox", memory="old memory"):
    return [m(persona),m(memory,tag="memory"),m(clock,tag="live"),
            m("[历史记录说明]",tag="history")]+[m(x) for x in rows]

def row(text):
    return "历史消息 - speaker："+text

def plan(meta, messages, model="model"):
    s.attach(meta,messages)
    return s.prepare(meta,model=model,command=["codex"],instruction_revision="base",
                     full_prompt="full prompt",live_heading="LIVE")

class SessionTests(unittest.TestCase):
    def setUp(self):
        s._states.clear();s._generations.clear()
    def first(self, room="a", kind="private", **kw):
        meta={}
        s.begin(meta,room,kind,30)
        p=plan(meta,context(row("first"),**kw))
        self.assertIsNotNone(p);self.assertEqual(p.thread_id,"")
        s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"answer")
        self.assertTrue(s.confirm(meta,{"sender":"connor","room_id":room,"content":"answer"},m(row("answer"))))
    def test_delta_uses_confirmed_reply_and_new_context(self):
        self.first()
        meta={};s.begin(meta,"a","private",30)
        p=plan(meta,context(row("first"),row("answer"),row("next"),clock="now",memory="new memory"))
        self.assertEqual(p.thread_id,"tid")
        self.assertIn("new memory",p.prompt);self.assertIn(row("next"),p.prompt)
        self.assertNotIn(row("first"),p.prompt);self.assertNotIn(row("answer"),p.prompt)
        self.assertEqual(p.previous_usage["inputTokens"],100)
    def test_interleaved_history_before_confirmed_reply_restarts(self):
        self.first();meta={};s.begin(meta,"a","private",30)
        self.assertEqual(plan(meta,context(row("first"),row("interleaved"),row("answer"),row("next"))).thread_id,"")
    def test_non_codex_debug_does_not_leak_internal_state(self):
        import json
        from routes.chatroom import _chatroom_debug_payload
        meta={};s.begin(meta,"a","private",30)
        s.attach(meta,context(row("secret")))
        payload=_chatroom_debug_payload(room_id="a",model_key="other",msg_id="x",
            history=[],digest_result={},usage_meta=meta)
        self.assertNotIn("_codex_session_",json.dumps(payload))
        self.assertNotIn("secret",json.dumps(payload))
    def test_edit_trim_or_missing_reply_restarts(self):
        for rows in [(row("edited"),row("answer"),row("next")),
                     (row("answer"),row("next")),
                     (row("first"),row("different"),row("next"))]:
            self.first();meta={};s.begin(meta,"a","private",30)
            self.assertEqual(plan(meta,context(*rows)).thread_id,"")
    def test_model_persona_scope_and_limit_reset(self):
        for room,kind,limit,model,persona in [
            ("b","private",30,"model","fox"),("a","group",30,"model","fox"),
            ("a","private",40,"model","fox"),("a","private",30,"new","fox"),
            ("a","private",30,"model","new fox")]:
            self.first();meta={};s.begin(meta,room,kind,limit)
            self.assertEqual(plan(meta,context(row("first"),row("answer"),row("next"),persona=persona),model).thread_id,"")
    def test_unconfirmed_and_disabled_scope(self):
        self.first();meta={};s.begin(meta,"a","private",30,allowed=False)
        self.assertIsNone(plan(meta,context(row("first"))))
        meta={};s.begin(meta,"a","private",30)
        self.assertEqual(plan(meta,context(row("first"),row("answer"),row("next"))).thread_id,"")
    def test_real_renderer_matches_saved_reply(self):
        from context_builder import render_merged_timeline
        a={"id":"a","source":"private","sender":"user","content":"hello","created_at":100}
        saved={"id":"b","room_id":"a","source":"private","sender":"connor","content":"answer",
               "created_at":101,"attachments":[{"type":"reply_usage"}]}
        c={"id":"c","source":"private","sender":"user","content":"next","created_at":102}
        def build(rows,clock):
            return [m("fox"),m(clock,tag="live")]+render_merged_timeline(rows,"connor")
        meta={};s.begin(meta,"a","private",30);p=plan(meta,build([a],"today"))
        s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"answer")
        self.assertTrue(s.confirm_saved(meta,saved,"private"))
        meta={};s.begin(meta,"a","private",30);p=plan(meta,build([a,saved,c],"later"))
        self.assertEqual(p.thread_id,"tid")
        self.assertIn("next",p.prompt)
    def test_confirmed_pat_matches_real_folded_transcript(self):
        from context_builder import render_merged_timeline
        a={"id":"a","source":"private","sender":"user","content":"hello","created_at":100}
        saved={"id":"b","room_id":"a","source":"private","sender":"connor","content":"answer next","created_at":102}
        event={"id":"pat_x","room_id":"a","source":"private","sender":"system","content":"notice",
               "created_at":101,"attachments":[{"type":"pat","actor":"connor","text":"摸摸猫"},
               {"type":"system_model_context"},{"type":"system_notice_order","after_msg_id":"b","inline_offset":6}]}
        c={"id":"c","source":"private","sender":"user","content":"next question","created_at":103}
        def build(rows, clock):
            return [m("fox"),m(clock,tag="live")]+render_merged_timeline(rows,"connor")
        for notices, expected in [((),False),([event],True)]:
            meta={};s.begin(meta,"a","private",30);p=plan(meta,build([a],"today"))
            s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"answer[PAT:摸摸猫] next")
            self.assertEqual(s.confirm_saved(meta,saved,"private",notices=notices),expected)
        meta={};s.begin(meta,"a","private",30)
        p=plan(meta,build([a,event,saved,c],"later"))
        self.assertEqual(p.thread_id,"tid")
        self.assertIn("next question",p.prompt)
        self.assertIn("上一条回复的实际保存记录",p.prompt)
        self.assertIn("[PAT:摸摸猫]",p.prompt)  # historical receipt, not a new action
        self.assertEqual(meta["codex_session_reason"],"validated_continuation")
    def test_wrong_pat_or_other_changed_text_never_confirms(self):
        saved={"id":"b","room_id":"a","source":"private","sender":"connor","content":"answer","created_at":102}
        event={"id":"pat_x","room_id":"a","source":"private","sender":"system","content":"notice",
               "created_at":101,"attachments":[{"type":"pat","actor":"connor","text":"wrong action"},
               {"type":"system_model_context"},{"type":"system_notice_order","after_msg_id":"b","inline_offset":6}]}
        for raw in ("answer[PAT:other action]","answer[PAT:wrong action][WEB_SEARCH:x]"):
            meta={};s.begin(meta,"a","private",30);p=plan(meta,context(row("first")))
            s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},raw)
            self.assertFalse(s.confirm_saved(meta,saved,"private",notices=[event]))
    def test_live_profile_updates_without_changing_fixed_permissions(self):
        import asyncio
        from unittest.mock import AsyncMock
        import context_builder as cb
        import post_sentinel
        with patch.object(cb,"build_capability_prompt_items",AsyncMock(return_value=["fixed ability"])), \
             patch.object(cb,"is_capability_enabled",return_value=False), \
             patch.object(cb,"get_device_context_for_prompt",return_value=""), \
             patch.object(cb,"build_cli_file_storage_text",return_value=""), \
             patch.object(post_sentinel,"build_context_parts",AsyncMock(side_effect=[("profile A","state A"),("profile B","state B")])):
            first=asyncio.run(cb.build_ability_block("cat",who="connor"))
            second=asyncio.run(cb.build_ability_block("cat",who="connor"))
        self.assertEqual(first.split(cb.LIVE_STATE_HEADING)[0],second.split(cb.LIVE_STATE_HEADING)[0])
        self.assertIn("profile B",second.split(cb.LIVE_STATE_HEADING)[1])
    def test_real_post_broadcast_receipt_with_next_chat(self):
        import asyncio, json, sqlite3, tempfile
        from pathlib import Path
        from contextlib import asynccontextmanager
        import aiosqlite, database
        from context_builder import render_merged_timeline
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"chat.db"
            with sqlite3.connect(db) as conn:
                conn.execute("create table chatroom_messages(id text,room_id text,sender text,content text,created_at real,attachments text)")
                conn.execute("insert into chatroom_messages values(?,?,?,?,?,?)",("b","a","connor","hello answer",101,"[]"))
            @asynccontextmanager
            async def get_test_db():
                async with aiosqlite.connect(db) as c:
                    yield c
            original={"id":"a","source":"group","sender":"user","content":"hello","created_at":100}
            # _save_msg returns pre-broadcast content. DB holds post-hook content.
            raw="hello  answer\\n[NEXT_CHAT:NONE]".replace("\\n","\n")
            saved={"id":"b","room_id":"a","source":"group","sender":"connor","content":"hello answer\n[NEXT_CHAT:NONE]","created_at":101}
            def build(rows, clock):
                return [m("fox"),m(clock,tag="live")]+render_merged_timeline(rows,"connor")
            meta={};s.begin(meta,"a","group",30);p=plan(meta,build([original],"today"))
            s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},raw)
            self.assertTrue(s.bind_processed(meta,raw_text=raw,processed_text=raw,message_id="b"))
            with patch.object(database,"get_db",get_test_db):
                self.assertTrue(asyncio.run(s.confirm_room_saved(meta,saved,"group")))
            self.assertEqual(meta["codex_confirmation_reason"],"saved")
            self.assertTrue(s._states[("a","group")].reply_changed)
            meta={};s.begin(meta,"a","group",30)
            actual={**saved,"content":"hello answer"}
            new={"id":"c","source":"group","sender":"user","content":"next","created_at":102}
            p=plan(meta,build([original,actual,new],"later"))
            self.assertEqual(p.thread_id,"tid")
            self.assertIn("hello answer",p.prompt)
            self.assertNotIn("[NEXT_CHAT:NONE]",p.prompt)
    def test_processed_binding_rejects_unrelated_or_edited_reply(self):
        import asyncio, sqlite3, tempfile
        from contextlib import asynccontextmanager
        import aiosqlite, database
        with tempfile.TemporaryDirectory() as d:
            db=d+"/test.db"
            with sqlite3.connect(db) as c:
                c.execute("create table chatroom_messages(id text,room_id text,sender text,content text,created_at real,attachments text)")
                c.execute("insert into chatroom_messages values(?,?,?,?,?,?)",("b","a","connor","edited",101,"[]"))
            @asynccontextmanager
            async def get_test_db():
                async with aiosqlite.connect(db) as c: yield c
            meta={};s.begin(meta,"a","private",30);p=plan(meta,context(row("first")))
            s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"raw")
            self.assertFalse(s.bind_processed(meta,raw_text="another",processed_text="clean",message_id="b"))
            self.assertTrue(s.bind_processed(meta,raw_text="raw",processed_text="clean",message_id="b"))
            with patch.object(database,"get_db",get_test_db):
                self.assertFalse(asyncio.run(s.confirm_room_saved(meta,{"id":"b","room_id":"a"},"private")))
            self.assertEqual(meta["codex_confirmation_reason"],"committed_row_changed")
            self.assertFalse(s._states)
    def test_attachments_fall_back(self):
        self.first();meta={};s.begin(meta,"a","private",30)
        messages=context(row("first"),row("answer"),row("next"))
        messages[-1]["attachments"]=["a.png"]
        self.assertIsNone(plan(meta,messages))
        self.assertEqual(meta["codex_ephemeral_reason"],"attachments")
    def test_reaction_metadata_does_not_break_text_continuation(self):
        self.first();meta={};s.begin(meta,"a","private",30)
        messages=context(row("first"),row("answer"),row("next"))
        messages[4]["attachments"]=[{"type":"group_reactions","items":[{"actor":"aion","emoji":"x"}]}]
        messages[-1]["attachments"]=[{"type":"group_likes","actors":["aion"]}]
        p=plan(meta,messages)
        self.assertEqual(p.thread_id,"tid")
        self.assertIn(row("next"),p.prompt)
    def test_reaction_metadata_does_not_hide_real_or_unknown_attachments(self):
        reaction={"type":"group_reactions","items":[]}
        for extra in ("a.png", {"type":"voice","url":"a.wav"}, {"type":"unknown"},
                      {"type":"group_reactions","items":[],"url":"a.png"}):
            self.first();meta={};s.begin(meta,"a","private",30)
            messages=context(row("first"),row("answer"),row("next"))
            messages[-1]["attachments"]=[reaction,extra]
            self.assertIsNone(plan(meta,messages))
            self.assertEqual(meta["codex_ephemeral_reason"],"attachments")
    def test_ephemeral_reason_does_not_leak_context(self):
        meta={};s.begin(meta,"a","private",30,allowed=False)
        self.assertIsNone(plan(meta,context(row("first"))))
        self.assertEqual(meta["codex_ephemeral_reason"],"route_disallowed")
        meta={};s.begin(meta,"a","private",30)
        self.assertIsNone(plan(meta,[m("bad shape")]))
        self.assertEqual(meta["codex_ephemeral_reason"],"context_shape")
    def test_mismatched_save_never_confirms(self):
        meta={};s.begin(meta,"a","private",30);p=plan(meta,context(row("first")))
        s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"raw")
        self.assertFalse(s.confirm(meta,{"sender":"connor","room_id":"a","content":"clean"},m(row("clean"))))
        self.assertFalse(s._states)
    def test_concurrent_newer_attempt_invalidates_old(self):
        meta={};s.begin(meta,"a","private",30);p=plan(meta,context(row("first")))
        other={};s.begin(other,"a","private",30)
        s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"answer")
        self.assertFalse(s.confirm(meta,{"sender":"connor","room_id":"a","content":"answer"},m(row("answer"))))
    def test_expired_and_bounded(self):
        self.first()
        with patch.object(s.time,"monotonic",return_value=s._states[("a","private")].saved_at+s.IDLE_SECONDS+1):
            meta={};s.begin(meta,"a","private",30)
            self.assertEqual(plan(meta,context(row("first"),row("answer"),row("next"))).thread_id,"")
        self.first();s._states[("a","private")].turns=s.MAX_TURNS
        meta={};s.begin(meta,"a","private",30)
        self.assertEqual(plan(meta,context(row("first"),row("answer"),row("next"))).thread_id,"")


class GroupStyleSessionTests(unittest.TestCase):
    def setUp(self):
        s._states.clear()
        s._generations.clear()

    def test_resume_keeps_style_out_of_transcript_and_at_end(self):
        from group_post import append_group_turn_style, GROUP_TURN_STYLE
        first = context(row("first"))
        append_group_turn_style(first)
        meta = {}
        s.begin(meta, "group-room", "group", 30)
        p = plan(meta, first)
        self.assertIsNotNone(p)
        self.assertEqual(len(p.history), 1)
        s.stage(meta,p,"tid",{"inputTokens":100,"outputTokens":5},"answer")
        self.assertTrue(s.confirm(meta,{"sender":"connor","room_id":"group-room","content":"answer"},m(row("answer"))))
        second = context(row("first"),row("answer"),row("next"))
        append_group_turn_style(second)
        meta = {}
        s.begin(meta, "group-room", "group", 30)
        p = plan(meta, second)
        self.assertEqual(p.thread_id, "tid")
        self.assertTrue(p.prompt.endswith(GROUP_TURN_STYLE))
        self.assertEqual(len(p.history), 3)

    def test_resume_allows_dynamic_reaction_index_refresh(self):
        from group_post import append_group_turn_style, GROUP_TURN_STYLE
        first = context(row("first"))
        old_index = "\n近期群消息表情索引（只供定位，不是新发言）：\n#1 小猫：旧消息"
        append_group_turn_style(first, old_index)
        meta = {}
        s.begin(meta, "group-room", "group", 30)
        p = plan(meta, first)
        self.assertIsNotNone(p)
        s.stage(meta, p, "tid", {"inputTokens":100,"outputTokens":5}, "answer")
        self.assertTrue(s.confirm(meta, {"sender":"connor","room_id":"group-room","content":"answer"}, m(row("answer"))))

        second = context(row("first"), row("answer"), row("next"))
        new_index = "\n近期群消息表情索引（只供定位，不是新发言）：\n#1 小猫：更新后的消息"
        append_group_turn_style(second, new_index)
        meta = {}
        s.begin(meta, "group-room", "group", 30)
        p = plan(meta, second)

        self.assertEqual(p.thread_id, "tid")
        self.assertTrue(p.prompt.endswith(GROUP_TURN_STYLE + new_index))
        self.assertEqual(len(p.history), 3)

    def test_static_group_style_change_still_resets_thread(self):
        import group_post
        from group_post import append_group_turn_style
        first = context(row("first"))
        append_group_turn_style(first)
        meta = {}
        s.begin(meta, "group-room", "group", 30)
        p = plan(meta, first)
        s.stage(meta, p, "tid", {"inputTokens":100,"outputTokens":5}, "answer")
        self.assertTrue(s.confirm(meta, {"sender":"connor","room_id":"group-room","content":"answer"}, m(row("answer"))))

        second = context(row("first"), row("answer"), row("next"))
        with patch.object(group_post, "GROUP_TURN_STYLE", group_post.GROUP_TURN_STYLE + " revised"):
            append_group_turn_style(second)
            meta = {}
            s.begin(meta, "group-room", "group", 30)
            p = plan(meta, second)

        self.assertEqual(p.thread_id, "")
        self.assertEqual(meta.get("codex_session_reason"), "fixed_context_changed")
        self.assertNotIn(row("first"), p.prompt)

    def test_private_dialogue_roles_continue_and_preserve_pat_receipt(self):
        from context_builder import render_merged_timeline
        a = {"id": "a", "source": "private", "sender": "user", "content": "hello", "created_at": 100}
        saved = {"id": "b", "room_id": "a", "source": "private", "sender": "connor", "content": "answer next", "created_at": 102}
        event = {"id": "pat_x", "room_id": "a", "source": "private", "sender": "system", "content": "notice",
                 "created_at": 101, "attachments": [{"type": "pat", "actor": "connor", "text": "摸摸猫"},
                 {"type": "system_model_context"}, {"type": "system_notice_order", "after_msg_id": "b", "inline_offset": 6}]}
        c = {"id": "c", "source": "private", "sender": "user", "content": "next question", "created_at": 103}
        def build(rows, clock):
            return [m("fox"), m(clock, tag="live")] + render_merged_timeline(rows, "connor", private_dialogue_roles=True)
        meta = {}; s.begin(meta, "a", "private", 30); p = plan(meta, build([a], "today"))
        self.assertIsNotNone(p)
        s.stage(meta, p, "tid", {"inputTokens": 100, "outputTokens": 5}, "answer[PAT:摸摸猫] next")
        self.assertTrue(s.confirm_saved(meta, saved, "private", notices=[event]))
        meta = {}; s.begin(meta, "a", "private", 30)
        p = plan(meta, build([a, event, saved, c], "later"))
        self.assertEqual(p.thread_id, "tid")
        self.assertIn("next question", p.prompt)
        self.assertIn("上一条回复的实际保存记录", p.prompt)
        self.assertEqual(meta["codex_session_reason"], "validated_continuation")

    def test_private_dialogue_roles_fail_closed_on_interleaved_assistant_turn(self):
        from context_builder import render_merged_timeline
        a = {"id": "a", "source": "private", "sender": "user", "content": "hello", "created_at": 100}
        saved = {"id": "b", "room_id": "a", "source": "private", "sender": "connor", "content": "answer", "created_at": 101}
        extra = {"id": "b2", "room_id": "a", "source": "private", "sender": "connor", "content": "extra assistant", "created_at": 102}
        c = {"id": "c", "source": "private", "sender": "user", "content": "next", "created_at": 103}
        def build(rows, clock):
            return [m("fox"), m(clock, tag="live")] + render_merged_timeline(rows, "connor", private_dialogue_roles=True)
        meta = {}; s.begin(meta, "a", "private", 30); p = plan(meta, build([a], "today"))
        s.stage(meta, p, "tid", {"inputTokens": 100, "outputTokens": 5}, "answer")
        self.assertTrue(s.confirm_saved(meta, saved, "private"))
        meta = {}; s.begin(meta, "a", "private", 30)
        p = plan(meta, build([a, saved, extra, c], "later"))
        self.assertEqual(p.thread_id, "")
        self.assertEqual(meta["codex_session_reason"], "interleaved_assistant_turn")
