import asyncio
import sys
import types

import httpx
import pytest

import mcp_outings


@pytest.fixture
def relay(monkeypatch):
    usage = types.SimpleNamespace(route_for_model=lambda *a: {}, record_json=lambda *a, **k: None, messages_text=lambda *a: '')
    monkeypatch.setitem(sys.modules, 'usage_log', usage)
    monkeypatch.setattr(mcp_outings, '_endpoint', lambda key: ('http://relay.test/chat/completions', {}, 'gemini-test'))
    monkeypatch.setattr(mcp_outings, 'RELAY_RETRY_SECONDS', 0)
    replies, requests = [], []
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, url, **kwargs):
            requests.append(kwargs['json'])
            return replies.pop(0)
    monkeypatch.setattr(mcp_outings.httpx, 'AsyncClient', Client)
    return replies, requests


@pytest.mark.parametrize('first', [
    httpx.Response(466, json={'error': {'type': 'empty_response', 'code': 'empty_response'}}),
    httpx.Response(200, json={'choices': [{'message': {'content': ''}}]}),
    httpx.Response(503, json={'error': {'type': 'unavailable'}}),
])
def test_empty_or_temporary_model_failure_retries_the_model_only(relay, first):
    replies, requests = relay
    replies.extend([first, httpx.Response(200, json={'choices': [{'message': {'content': 'ready'}}]})])
    assert asyncio.run(mcp_outings.call_model('test', [{'role': 'user', 'content': 'hello'}]))['content'] == 'ready'
    assert len(requests) == 2 and requests[0] == requests[1]


def test_invalid_request_is_not_retried(relay):
    replies, requests = relay
    replies.append(httpx.Response(400, json={'error': {'type': 'invalid_request'}}))
    with pytest.raises(RuntimeError, match='模型线路拒绝了工具请求'):
        asyncio.run(mcp_outings.call_model('test', []))
    assert len(requests) == 1


def test_provider_signature_and_tool_call_metadata_are_preserved(relay):
    replies, _ = relay
    msg = {'content': '', 'extra_content': {'google': {'thought_signature': 'TEST_SIGNATURE'}},
           'reasoning_content': 'TEST_REASONING',
           'tool_calls': [{'id': 'test', 'type': 'function', 'function': {'name': 'list_games', 'arguments': '{}'},
                           'extra_content': {'google': {'thought_signature': 'TEST_CALL_SIGNATURE'}}}]}
    replies.append(httpx.Response(200, json={'choices': [{'message': msg}]}))
    result = asyncio.run(mcp_outings.call_model('test', []))
    assert result == msg


@pytest.mark.parametrize("signed", [True, False])
def test_missing_signature_error_is_safe_and_does_not_retry(relay, signed):
    replies, requests = relay
    call = {"id": "test", "type": "function", "function": {"name": "read_posts", "arguments": "{}"}}
    if signed:
        call["extra_content"] = {"google": {"thought_signature": "PRIVATE_SYNTHETIC_SIGNATURE"}}
    messages = [{"role": "assistant", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "test", "content": "ok"}]
    replies.append(httpx.Response(400, json={"error": {"message": "preflight validation failed [missing_thought_signature]: PRIVATE_RESPONSE_DETAIL"}}))
    with pytest.raises(RuntimeError, match="missing_thought_signature") as caught:
        asyncio.run(mcp_outings.call_model("test", messages))
    assert f"标准调用签名 {int(signed)} 个" in str(caught.value)
    assert "PRIVATE_" not in str(caught.value)
    assert len(requests) == 1


from test_mcp_outings import env  # noqa: F401


def test_signed_tool_call_survives_complete_outing_roundtrip(env, relay, monkeypatch):
    replies, requests = relay
    mcp_outings.save_tool({"name": "模拟论坛", "url": "https://forum.example/mcp", "actors": ["ai3"], "allow_unknown": True})
    call = {"id": "synthetic-call", "type": "function", "function": {"name": "read_posts", "arguments": "{}"},
            "extra_content": {"google": {"thought_signature": "SYNTHETIC_CALL_SIGNATURE"}}}
    msg = {"content": "", "tool_calls": [call],
           "extra_content": {"google": {"thought_signature": "SYNTHETIC_MESSAGE_SIGNATURE"}},
           "reasoning_content": "synthetic"}
    executed = []

    class Session:
        def __init__(self, server):
            self.tools = [{"type": "function", "function": {"name": "read_posts", "parameters": {"type": "object"}}}]
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def call_result(self, name, args):
            executed.append((name, args))
            return "synthetic posts", False

    monkeypatch.setattr(mcp_outings, "_Session", Session)
    for response in (msg, {"content": "逛完了"}, {"content": "我回来了"}):
        replies.append(httpx.Response(200, json={"choices": [{"message": response}]}))
    result = asyncio.run(mcp_outings.run_outing("ai3", "模拟论坛", persona_messages=[]))
    assert result["summary"] == "我回来了"
    assert executed == [("read_posts", {})]
    assert len(requests) == 3
    history = requests[1]["messages"]
    assistant = next(m for m in history if m.get("tool_calls"))
    assert assistant["tool_calls"] == msg["tool_calls"]
    assert assistant["extra_content"] == msg["extra_content"]
    assert assistant["reasoning_content"] == msg["reasoning_content"]
    assert history[-1]["tool_call_id"] == call["id"]
