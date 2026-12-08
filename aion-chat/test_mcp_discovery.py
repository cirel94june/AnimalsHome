"""Offline regression: the compact ability drawer must retain the actor's MCP directory."""
import asyncio
from unittest.mock import AsyncMock

import pytest

import capabilities as caps
import context_builder
import mcp_outings
import seat_chat
from test_mcp_outings import env  # noqa: F401


@pytest.fixture
def directory(env, monkeypatch):
    for name, actors, enabled in (
        ("共享游戏", [], True),
        ("甲4399", ["aion"], True),
        ("乙4399", ["connor"], True),
        ("丙4399", ["ai3"], True),
        ("甲已停用", ["aion"], False),
        ("其他角色的工具", ["ai4"], True),
    ):
        mcp_outings.save_tool({
            "name": name, "actors": actors, "enabled": enabled,
            "url": "https://synthetic.invalid/mcp",
            "headers": "Authorization: Bearer synthetic-secret",
            "description": "真实小游戏",
            "autonomy": False,
        })
    monkeypatch.setattr(mcp_outings, "tool_model_for", lambda actor: "synthetic-model")
    monkeypatch.setattr(caps, "is_capability_enabled", lambda key: key == "mcp_chat")
    monkeypatch.setattr(caps, "taobao_chat_on", lambda: False)
    return {"aion":"甲4399","connor":"乙4399","ai3":"丙4399"}


def check_directory(text, actor, directory):
    own = directory[actor]
    assert f"- {own}：专属" in text
    assert "- 共享游戏：共享" in text
    assert text.index(own) < text.index("共享游戏")
    assert all(name not in text for key,name in directory.items() if key != actor)
    assert "甲已停用" not in text and "其他角色的工具" not in text
    assert "synthetic.invalid" not in text and "synthetic-secret" not in text
    assert "[出门:地方名:想做什么]" in text
    assert "真实小游戏" in text


@pytest.mark.parametrize("actor", ["aion","connor","ai3"])
def test_compaction_preserves_actor_directory(directory, actor):
    full = caps.mcp_chat_ability_text("用户", actor)
    compact = caps.compact_ability_texts([full])
    check_directory("\n".join(compact), actor, directory)
    check_directory("\n".join(caps.compact_ability_texts(compact)), actor, directory)
    check_directory(caps.format_ability_block([full]), actor, directory)
    check_directory(caps.ability_help_text("outing", "用户", actor), actor, directory)


@pytest.mark.parametrize("actor", ["aion","connor"])
def test_main_role_prompt_builder(directory, actor):
    items = asyncio.run(caps.build_capability_prompt_items("用户",who=actor))
    check_directory(caps.format_ability_block(items), actor, directory)


@pytest.mark.parametrize("group", [True,False])
def test_seat_actual_ability_message(directory, monkeypatch, group):
    monkeypatch.setattr(seat_chat.memory_hub_bridge,"context_block",AsyncMock(return_value=""))
    monkeypatch.setattr(seat_chat,"load_worldbook",lambda:{"user_name":"用户"})
    monkeypatch.setattr(seat_chat,"_persona_text",lambda actor:"合成设定")
    monkeypatch.setattr(seat_chat,"proactive_line",lambda actor:"")
    monkeypatch.setattr(seat_chat,"location_line",lambda:"")
    monkeypatch.setattr(seat_chat.group_mentions,"hint_for",lambda actor:"")
    messages = asyncio.run(seat_chat.build_context("ai3", [{"sender":"user","content":"用你自己的游戏工具","created_at":1}], group=group))
    ability = next(m["content"] for m in messages if m.get("_context")=="abilities")
    check_directory(ability, "ai3", directory)


def test_no_route_no_ability(directory, monkeypatch):
    monkeypatch.setattr(mcp_outings,"tool_model_for",lambda actor:"")
    assert caps.mcp_chat_ability_text("用户","ai3") == ""
    assert not any("[出门:" in t for t in caps.seat_ability_texts("用户","ai3"))


def test_switch_off_does_not_restore_directory(directory, monkeypatch):
    monkeypatch.setattr(caps,"is_capability_enabled",lambda key:False)
    assert not any("[出门:" in t for t in caps.seat_ability_texts("用户","ai3"))
    for actor in ("aion","connor"):
        items=asyncio.run(caps.build_capability_prompt_items("用户",who=actor))
        assert not any("[出门:" in t for t in items)
