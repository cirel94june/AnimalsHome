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
