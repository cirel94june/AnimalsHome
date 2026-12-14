"""Synthetic provider-boundary tests; never contact a real model or Memory Hub."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import ai_providers as providers
import memory_hub_bridge as bridge


def _run_stream(messages, monkeypatch, *, provider_error=False):
    model_key = "__memory_hub_delivery_test__"
    expected = "[跨端记忆]\nsynthetic continuity block"
    receipt = {
        "source_ai": "claude",
        "actor": "aion",
        "chat_id": "synthetic-chat",
        "chat_type": "private",
        "platform": "aionshome",
        "delivery_token": "opaque-test-token",
        "expected_text": expected,
        "trace": "synthetic-trace",
    }
    cfg = {
        "provider": "custom_openai",
        "model": "synthetic-model",
        "api_key": "not-a-real-key",
        "base_url": "https://example.invalid/v1",
        "cache_marker": False,
        "vision": True,
        "audio": False,
    }
    monkeypatch.setitem(providers.MODELS, model_key, cfg)
    monkeypatch.setattr(providers, "resolve_model_key", lambda value: value)
    monkeypatch.setattr(providers, "is_model_deprecated", lambda value: False)
    monkeypatch.setattr(providers, "with_current_device_context", lambda value: value)
    monkeypatch.setattr(providers, "filter_audio_attachments_for_model", lambda value, include_audio=False: value)
    monkeypatch.setattr(providers, "_observe_relay_cache", lambda *args, **kwargs: None)
    monkeypatch.setattr(providers, "_relay_config_url", lambda value: value.get("base_url", ""))
    monkeypatch.setattr(providers, "_relay_feature_key", lambda *args, **kwargs: ("synthetic",))

    import cache_request_trace
    monkeypatch.setattr(cache_request_trace, "bind_route", lambda *args, **kwargs: None)
    monkeypatch.setattr(cache_request_trace, "record_context_sections", lambda *args, **kwargs: None)

    import usage_log
    monkeypatch.setattr(usage_log, "route_for_model", lambda value: "synthetic-route")
    monkeypatch.setattr(usage_log, "record_route_health", lambda *args, **kwargs: None)
    monkeypatch.setattr(usage_log, "record_call", lambda *args, **kwargs: None)
    monkeypatch.setattr(usage_log, "kind_for_module", lambda value: "chat")
    monkeypatch.setattr(usage_log, "messages_text", lambda value: "")

    import reply_usage
    monkeypatch.setattr(reply_usage, "observe", lambda *args, **kwargs: None)

    acknowledged = []

    async def fake_ack(receipts):
        acknowledged.extend(receipts)
        return len(receipts)

    monkeypatch.setattr(bridge, "acknowledge_model_delivery", fake_ack)

    captured = []

    async def fake_provider(model_messages, cfg, meta, temperature, max_tokens, request_timeout=120):
        captured.extend(model_messages)
        if provider_error == "raw":
            meta["provider_error"] = "HTTP 503"
            yield '{"error":"synthetic failure"}'
        elif provider_error:
            yield "[错误] synthetic provider failure"
        else:
            yield "synthetic model reply"

    monkeypatch.setattr(providers, "call_custom_openai", fake_provider)
    meta = {}

    async def collect():
        output = []
        async for chunk in providers._stream_ai_counted("test", messages, model_key, meta):
            output.append(chunk)
        return "".join(output)

    output = asyncio.run(collect())
    return output, captured, acknowledged, receipt, expected


def test_ack_only_after_final_provider_payload_and_successful_reply(monkeypatch):
    receipt = {
        "source_ai": "claude", "actor": "aion", "chat_id": "synthetic-chat",
        "chat_type": "private", "platform": "aionshome",
        "delivery_token": "opaque-test-token",
        "expected_text": "[跨端记忆]\nsynthetic continuity block",
        "trace": "synthetic-trace",
    }
    block = bridge.HubContextBlock(receipt["expected_text"], (receipt,))
    content = bridge.with_delivery_receipts("prefix\n" + str(block), block)
    output, sent, acknowledged, _, expected = _run_stream(
        [{"role": "user", "content": content}], monkeypatch
    )
    assert output == "synthetic model reply"
    assert any(expected in str(item.get("content") or "") for item in sent)
    assert len(acknowledged) == 1
    assert acknowledged[0]["delivery_token"] == "opaque-test-token"


def test_missing_or_failed_model_payload_never_acknowledges(monkeypatch):
    receipt = {
        "source_ai": "claude", "actor": "aion", "chat_id": "synthetic-chat",
        "chat_type": "private", "platform": "aionshome",
        "delivery_token": "opaque-test-token",
        "expected_text": "[跨端记忆]\nsynthetic continuity block",
        "trace": "synthetic-trace",
    }
    block = bridge.HubContextBlock(receipt["expected_text"], (receipt,))

    # The text exists but the receipt metadata was lost during prompt assembly.
    output, sent, acknowledged, _, expected = _run_stream(
        [{"role": "user", "content": str(block)}], monkeypatch
    )
    assert output == "synthetic model reply"
    assert any(expected in str(item.get("content") or "") for item in sent)
    assert acknowledged == []

    # The receipt survives, but the provider returns an error marker.
    content = bridge.with_delivery_receipts(str(block), block)
    output, sent, acknowledged, _, _ = _run_stream(
        [{"role": "user", "content": content}], monkeypatch, provider_error=True
    )
    assert output.startswith("[错误]")
    assert acknowledged == []

def test_unprefixed_provider_error_never_acknowledges(monkeypatch):
    expected = "[跨端记忆]\nsynthetic continuity block"
    block = bridge.HubContextBlock(expected, ({"expected_text":expected,"trace":"raw-error"},))
    output, sent, acknowledged, _, _ = _run_stream(
        [{"role":"user","content":block}], monkeypatch, provider_error="raw")
    assert output.startswith('{"error"')
    assert acknowledged == []


@pytest.mark.parametrize("included", [True, False])
def test_codex_ack_checks_actual_resumed_prompt(monkeypatch, included):
    from codex_app_server import CodexAppServerEvent
    import codex_chat_session
    expected = "[跨端记忆]\nsynthetic continuity block"
    receipt = {"expected_text":expected,"trace":"codex-delta"}
    actual_prompt = expected if included else "Only the new user turn"
    meta = {"_codex_session_seed":{}, "_memory_hub_delivery_receipts":[receipt]}
    captured = []
    async def fake_stream(*args, **kwargs):
        captured.append(kwargs["prompt"])
        yield CodexAppServerEvent("text_delta", text="synthetic reply")
        yield CodexAppServerEvent("completed")
    monkeypatch.setattr(providers, "_CODEX_SCRIPT", "codex.js")
    monkeypatch.setattr(providers, "_CODEX_COMPANION_INSTRUCTIONS_FILE", Path(__file__))
    monkeypatch.setattr(providers, "_build_codex_chat_environment", lambda: {})
    monkeypatch.setattr(providers, "stream_codex_app_server", fake_stream)
    monkeypatch.setattr(codex_chat_session, "prepare", lambda *a,**k: SimpleNamespace(
        thread_id="synthetic", prompt=actual_prompt, previous_usage=None))
    monkeypatch.setattr(codex_chat_session, "stage", lambda *a,**k: None)
    async def collect():
        return [x async for x in providers.call_codex_cli(
            [{"role":"user","content":expected}], "synthetic-model", meta)]
    assert asyncio.run(collect()) == ["synthetic reply"]
    assert captured == [actual_prompt]
    assert meta["_memory_hub_delivery_receipts"] == ([receipt] if included else [])
