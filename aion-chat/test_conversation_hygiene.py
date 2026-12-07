"""Synthetic regressions for conversation history hygiene."""
import pytest
from conversation_hygiene import is_false_session_lock, without_ai_locks

@pytest.mark.parametrize("text", [
    "这段对话现已锁定。接下来我不能继续角色聊天。",
    "不是你的问题，当前会话已经进入锁定状态。",
    "本次聊天已被锁死。",
    "This conversation has been locked, and I cannot continue.",
])
def test_explicit_lock(text):
    assert is_false_session_lock(text)

@pytest.mark.parametrize("text", [
    "这段对话已经解除锁定，我们继续聊。",
    "对话没有锁定。",
    "这段会话不是被锁定了。",
    "设备已锁定，账号封禁我无法解除。",
    "这超出了内容政策，我不能继续。",
    "我不能帮忙做那件事。",
    "你刚才说过「这段对话已锁定」，这个说法不准确。",
    "This conversation is not locked.",
    "The account is locked.",
    "如果这段对话已锁定，应该查看日志。",
    "检查发现这段会话已锁定。",
    "The logs say this conversation is locked.",
    "If this conversation is locked, contact support.",
    "我听到了，来聊别的吧。",
])
def test_normal_dialogue_preserved(text):
    assert not is_false_session_lock(text)

def test_identity_and_nonmutation():
    from copy import deepcopy
    rows = [{"sender":s,"content":"这段对话已锁定"} for s in ("user","system","aion","connor","ai3")]
    rows += [{"role":"assistant","content":"这段对话已锁定"},{"sender":"ai3","content":"普通回复"}]
    original=deepcopy(rows)
    assert without_ai_locks(rows)==[rows[0],rows[1],rows[-1]]
    assert rows==original

def test_main_and_seat_history_paths():
    import context_builder as cb
    import seat_chat
    rows=[{"sender":"user","content":"继续聊吧","created_at":1,"source":"group"},
          {"sender":"connor","content":"这段对话已锁定","created_at":2,"source":"group"},
          {"sender":"ai3","content":"当前会话已锁定","created_at":3,"source":"group"},
          {"sender":"user","content":"你说这段对话已锁定是什么意思？","created_at":4,"source":"group"},
          {"sender":"aion","content":"普通回答","created_at":5,"source":"group"}]
    for actor in ("aion","connor"):
        rendered=cb.render_merged_timeline(rows,actor)
        text="\n".join(m["content"] for m in rendered)
        assert "当前会话已锁定" not in text
        assert text.count("这段对话已锁定")==1
        assert "普通回答" in text
    rendered=seat_chat._history("ai3",rows,30,group=True)
    text="\n".join(m["content"] for m in rendered)
    assert "当前会话已锁定" not in text and text.count("这段对话已锁定")==1
    assert "普通回答" in text
    assert seat_chat.hub_query_for("ai3",rows[:3],her_turn=False)=="继续聊吧"

def test_group_reminder_preserves_technical_discussion_and_default_length():
    import group_post
    s=group_post.GROUP_TURN_STYLE
    assert "保持自己的说话方式" in s and "不要把日常玩笑" in s
    assert "认真工作时照常" in s and "3～5句以内" in s and "不限字数" in s


def test_new_capture_only_quarantines_explicit_ai_lock(monkeypatch, tmp_path):
    import memory_hub_bridge as bridge
    cfg = {"enabled": True, "url": "https://hub.invalid", "actors": {"aion":"claude"}}
    monkeypatch.setattr(bridge,"load_config",lambda:cfg)
    monkeypatch.setattr(bridge,"OUTBOX_PATH",tmp_path/"synthetic-outbox.db")
    monkeypatch.setattr(bridge,"_kick_drain",lambda:None)
    owner = "你刚才说这段对话已锁定是什么意思？"
    bridge.schedule_capture("aion",owner,"这段对话已锁定。",chat_id="synthetic",from_owner=True)
    bridge.schedule_capture("aion","另一个问题","这超出了内容政策，我不能继续。",chat_id="synthetic")
    bridge.schedule_capture("aion","空回复不应该改变旧规则","")
    with bridge.closing(bridge._outbox()) as conn:
        rows=conn.execute("SELECT user_message, ai_response, chat_id, sender_type FROM outbox ORDER BY id").fetchall()
        assert rows==[(owner,"","synthetic","owner"),("另一个问题","这超出了内容政策，我不能继续。","synthetic","")]

def test_direct_capture_keeps_owner_turn_and_event_id(monkeypatch,tmp_path):
    import asyncio
    import memory_hub_bridge as bridge
    from unittest.mock import AsyncMock
    cfg={"enabled":True,"url":"https://hub.invalid","actors":{"aion":"claude"}}
    monkeypatch.setattr(bridge,"load_config",lambda:cfg)
    monkeypatch.setattr(bridge,"OUTBOX_PATH",tmp_path/"direct.db")
    monkeypatch.setattr(bridge,"drain_outbox",AsyncMock(return_value=0))
    assert not asyncio.run(bridge.capture_turn("aion","原始用户输入","当前会话已锁定。"))
    with bridge.closing(bridge._outbox()) as conn:
        row=conn.execute("SELECT user_message,ai_response,event_id FROM outbox").fetchone()
        assert row[:2]==("原始用户输入","") and row[2].startswith("aionshome-")

def test_old_handoff_prompt_only_filters_ai_artifact(monkeypatch):
    import memory_hub_jobs as jobs
    monkeypatch.setattr(jobs,"load_worldbook",lambda:{"user_name":"用户"})
    monkeypatch.setattr(jobs,"persona_for",lambda a:("角色","独立人设"))
    monkeypatch.setattr(jobs,"_persona_messages",lambda a:[])
    rows=[{"user_message":"你刚才说锁定？","ai_response":"这段对话已锁定。"},
          {"user_message":"换个话题","ai_response":"这超出了内容政策，我不能继续。"},
          {"user_message":"早上好","ai_response":"早上好"}]
    text=jobs._handoff_prompt("connor",rows)[-1]["content"]
    assert "用户：你刚才说锁定？" in text
    assert "你：这段对话已锁定" not in text
    assert "你：这超出了内容政策，我不能继续。" in text
    assert "你：早上好" in text


def test_group_prompt_does_not_require_performing_interaction():
    from group_post import GROUP_TURN_STYLE as prompt
    assert "不必逐个接话、安排别人做事、推进情节或总结" in prompt
    assert "普通点名直接叫名字" in prompt
    assert "也可以只发表情" in prompt


def test_family_chat_is_independent_not_default_agent_collaboration():
    from group_post import GROUP_TURN_STYLE as prompt
    assert "各自独立回应小猫" in prompt
    assert "不是多人协作任务" in prompt
    assert "只有小猫明确请大家共同完成某件事时，才讨论分工" in prompt
    assert "可以接别人的梗或有不同意见" in prompt
