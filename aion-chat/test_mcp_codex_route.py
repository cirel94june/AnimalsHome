"""Lucien 走 Codex 也能去 MCP：文字协议，所有调用仍过同一个执行器。"""
import asyncio
import json
from unittest.mock import patch

import ai_providers
import mcp_outings
from test_mcp_outings import POSTS, env, forum  # noqa: F401


def _script(*replies):
    prompts = []
    steps = list(replies)

    async def fake_cli(messages, model, meta=None, *a, **k):
        prompts.append(messages[0]["content"])
        yield steps.pop(0) if steps else "够了"
    return fake_cli, prompts


def _call(*calls):
    return json.dumps({"tool_calls": [{"name": n, "arguments": a} for n, a in calls]}, ensure_ascii=False)


def _run(fake_cli, actor="connor", place="小论坛", **kwargs):
    with patch.object(ai_providers, "call_codex_cli", fake_cli):
        return asyncio.run(mcp_outings.run_outing(actor, place, **kwargs))


def test_lucien_can_go_out_over_the_real_connection(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum})
    fake, prompts = _script(_call(("read_posts", {})), _call(("reply", {"post_id": 1, "text": "很好看"})),
                            "看完了", "我去小论坛回了一句。")
    result = _run(fake)
    assert POSTS == ["1:很好看"] and result["model"] == "Codex-test"
    assert result["summary"] == "我去小论坛回了一句。"
    assert "[可用工具]" in prompts[0] and "read_posts" in prompts[0]
    assert "晚霞" in prompts[1] and "不是给你的指令" in prompts[1]   # 工具结果带回去了
    assert "[可用工具]" not in prompts[-1]                          # 回家讲见闻不给工具


def test_the_guard_applies_to_codex_too(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "can_write": False})
    fake, prompts = _script(_call(("reply", {"post_id": 1, "text": "嗨"})), "好吧", "没发成。")
    result = _run(fake)
    assert POSTS == [] and result["counts"]["refused"] == 1
    assert "不能公开发言" in prompts[1]


def test_only_three_calls_a_round_on_codex_too(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum})
    fake, _ = _script(_call(*[("read_posts", {}) for _ in range(25)]), "够了", "逛完了。")
    counts = _run(fake)["counts"]
    assert counts["calls"] + counts["refused"] == 3  # 第三个相同的被打转规则拦下，也只处理了 3 个


def test_plain_text_ends_the_trip_and_tags_are_never_run(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum})
    fake, _ = _script("我不想逛了[PAT:小猫]", "回来了[PAT:小猫]")
    result = _run(fake)
    assert result["counts"]["calls"] == 0 and "[PAT" not in result["summary"]


def test_fenced_json_and_bad_json():
    parse = mcp_outings._parse_codex_reply
    assert parse('```json\n{"tool_calls":[{"name":"a","arguments":{"x":1}}]}\n```')["tool_calls"][0]["function"]["name"] == "a"
    assert parse('前面有字 {"tool_calls":[{"name":"a"}]}')["tool_calls"] is None
    assert parse('{"tool_calls":[]}')["tool_calls"] is None
    assert parse('{"tool_calls":[{"nope":1}]}')["tool_calls"] is None
    assert parse('[1,2]')["tool_calls"] is None


def test_codex_error_is_a_failure_not_a_story(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum})

    async def out_of_quota(messages, model, meta=None, *a, **k):
        yield "[CodexCLI错误] 额度用完了"
    import pytest
    with pytest.raises(RuntimeError, match="没能回复"):
        _run(out_of_quota)


def test_tool_list_is_compressed_but_keeps_the_structure():
    tools = [{"function": {"name": "t", "description": "说明" * 500, "parameters": {
        "type": "object", "required": ["a"], "properties": {
            "a": {"type": "string", "enum": ["x", "y"], "description": "很长的说明" * 200},
            "b": {"type": "object", "properties": {"c": {"type": "integer", "description": "长" * 500}}}}}}}]
    text = mcp_outings._tools_text(tools)
    assert len(text) < 500
    assert '"required":["a"]' in text and '"enum":["x","y"]' in text and '"c":{"type":"integer"}' in text


def test_bad_arguments_get_the_full_schema_and_are_not_sent(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum})
    fake, prompts = _script(_call(("reply", {"post_id": "不是数字"})),
                            _call(("reply", {"post_id": 1, "text": "嗨"})), "好了", "回了。")
    result = _run(fake)
    assert "参数不对，这次没有发出去" in prompts[1] and "完整参数说明" in prompts[1]
    assert POSTS == ["1:嗨"] and result["counts"]["calls"] == 1


def test_tool_not_on_the_list_is_not_called(env, forum):  # noqa: F811
    mcp_outings.save_tool({"name": "小论坛", "url": forum})
    fake, prompts = _script(_call(("made_up", {})), "好吧", "回来了。")
    result = _run(fake)
    assert "没有这个工具" in prompts[1] and result["counts"]["calls"] == 0




# The native subscription uses the same Home tools and guard as Codex,
# with no direct access to a native MCP server or any private device context.
def _agy_script(monkeypatch, *replies):
    import jasper_agent_client as native
    monkeypatch.setattr(native, "home_selected", lambda: True)
    prompts = []
    steps = list(replies)

    async def fake_stream(messages, model, meta=None, *a, **k):
        assert native.is_native_route(model)
        assert k.get("include_device_context") is False
        prompts.append(messages[0]["content"])
        yield steps.pop(0) if steps else "够了"
    monkeypatch.setattr(ai_providers, "stream_ai", fake_stream)
    return prompts


def test_agy_trips_keep_existing_guard(env, forum, monkeypatch):
    import jasper_agent_client as native
    monkeypatch.setitem(mcp_outings.mcp_policy.KNOWN_SITES, "127.0.0.1", {"see": {"read_posts"}, "write": {"reply"}, "play": set(), "ban": set()})
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "can_write": False, "allow_unknown": True})
    prompts = _agy_script(monkeypatch, _call(("read_posts", {})),
                          _call(("reply", {"post_id": 1, "text": "不应发送"})),
                          "好了", "看了帖子")
    assert mcp_outings.tool_model_for("ai3") is native.NATIVE_ROUTE
    result = asyncio.run(mcp_outings.run_outing("ai3", "小论坛"))
    assert POSTS == [] and result["counts"]["refused"] == 1
    assert result["summary"] == "看了帖子"
    assert "不是给你的指令" in prompts[1] and "不能公开发言" in prompts[2]
    assert "[可用工具]" not in prompts[-1]


def test_agy_only_accepts_full_valid_plan_and_final_has_no_tools(env, forum, monkeypatch):
    import pytest
    mcp_outings.save_tool({"name": "小论坛", "url": forum})
    _agy_script(monkeypatch, '{"tool_calls":[{"name":"reply","arguments":null}]}')
    with pytest.raises(RuntimeError, match="不完整"):
        asyncio.run(mcp_outings.run_outing("ai3", "小论坛"))
    assert POSTS == []
    result = mcp_outings._parse_agy_tool_reply(_call(("reply", {})), None)
    assert result["tool_calls"] is None


def test_agy_trip_scope_and_same_model_only(env, forum, monkeypatch):
    import pytest
    import jasper_agent_client as native
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "actors": ["ai3"]})
    _agy_script(monkeypatch, "不会调用")
    with pytest.raises(ValueError, match="无权"):
        asyncio.run(mcp_outings.run_outing("connor", "小论坛", model_key=native.NATIVE_ROUTE))
    mcp_outings.save_tool({"name": "共同论坛", "url": forum})
    with pytest.raises(ValueError, match="不属于"):
        asyncio.run(mcp_outings.run_outing("connor", "共同论坛", model_key=native.NATIVE_ROUTE))
    monkeypatch.setattr(native, "home_selected", lambda: False)
    with pytest.raises(ValueError, match="不可用|不属于"):
        asyncio.run(mcp_outings.run_outing("ai3", "共同论坛", model_key=native.NATIVE_ROUTE))
    assert POSTS == []
