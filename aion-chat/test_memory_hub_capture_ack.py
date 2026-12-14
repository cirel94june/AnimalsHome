"""Unit tests for capture acknowledgements; no network sockets or production services."""
import asyncio
import json
import sqlite3

import pytest

import memory_hub_bridge as bridge


def _row():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE outbox (
            kind TEXT, sender_type TEXT, chat_type TEXT, platform TEXT,
            event_id TEXT, chat_id TEXT, source_ai TEXT,
            user_message TEXT, ai_response TEXT
        )"""
    )
    conn.execute(
        "INSERT INTO outbox VALUES (?,?,?,?,?,?,?,?,?)",
        ("capture", "", "private", "aionshome", "evt-1", "chat-1",
         "lucien", "跨平台测试词", "我记得"),
    )
    conn.commit()
    return conn, conn.execute("SELECT * FROM outbox").fetchone()


def _run_ack(monkeypatch, ack):
    conn, row = _row()

    async def fake_call(cfg, tool, arguments, sent):
        sent.append(True)
        assert tool == "capture"
        assert arguments["event_id"] == "evt-1"
        return ack

    monkeypatch.setattr(bridge, "_call_tool", fake_call)
    try:
        return asyncio.run(bridge._send_capture({"capture_timeout_seconds": 2}, row))
    finally:
        conn.close()


@pytest.mark.parametrize("status", [
    "ok", "buffered", "extracted", "extracting_async", "duplicate", "logged_only",
])
def test_known_capture_success_statuses_are_accepted(monkeypatch, status):
    outcome, error = _run_ack(monkeypatch, json.dumps({"status": status}))
    assert (outcome, error) == ("ok", "")


def test_raw_vault_write_failure_is_uncertain_and_retriable(monkeypatch):
    outcome, error = _run_ack(
        monkeypatch, json.dumps({"status": "error", "error": "raw_vault_write_failed"})
    )
    assert outcome == "uncertain"
    assert "retrying with the same event id" in error


def test_unknown_capture_status_is_not_acknowledged(monkeypatch):
    outcome, error = _run_ack(monkeypatch, json.dumps({"status": "unexpected"}))
    assert outcome == "uncertain"
    assert "unrecognized" in error


def test_permanent_capture_rejection_is_parked(monkeypatch):
    outcome, error = _run_ack(
        monkeypatch, json.dumps({"status": "error", "error": "invalid_message"})
    )
    assert outcome == "rejected"
    assert "invalid_message" in error


def test_malformed_capture_ack_is_not_treated_as_success(monkeypatch):
    outcome, error = _run_ack(monkeypatch, "not-json")
    assert outcome == "uncertain"
    assert "not valid JSON" in error


class _FakeHttpResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


class _FakeHttpClient:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, *args, **kwargs):
        return self.response


def _run_rest_ack(monkeypatch, body, status_code=200):
    response = _FakeHttpResponse(status_code, body)
    monkeypatch.setattr(bridge, "_http_client", lambda timeout: _FakeHttpClient(response))
    return asyncio.run(bridge._post_capture_rest(
        {"capture_timeout_seconds": 2},
        "https://hub.invalid",
        {"Authorization": "Bearer synthetic"},
        {"event_id": "evt-rest-1"},
    ))


@pytest.mark.parametrize("body", [
    '{"status":"buffered"}',
    '{"status":"duplicate"}',
    '{"status":"logged_only"}',
    '{"status":"extracting_async"}',
])
def test_rest_capture_accepts_known_storage_acknowledgements(monkeypatch, body):
    assert _run_rest_ack(monkeypatch, body) == ("ok", "")


def test_rest_http_200_with_raw_vault_failure_is_retried(monkeypatch):
    outcome, error = _run_rest_ack(
        monkeypatch, '{"status":"error","error":"raw_vault_write_failed"}'
    )
    assert outcome == "uncertain"
    assert "retrying with the same event id" in error


def test_rest_http_200_with_permanent_error_is_rejected(monkeypatch):
    outcome, error = _run_rest_ack(
        monkeypatch, '{"status":"error","error":"invalid_message"}'
    )
    assert outcome == "rejected"
    assert "invalid_message" in error


@pytest.mark.parametrize("body", ["not-json", "[]", '{"status":"unknown"}'])
def test_rest_http_200_with_invalid_or_unknown_ack_is_not_delivered(monkeypatch, body):
    outcome, error = _run_rest_ack(monkeypatch, body)
    assert outcome == "uncertain"
    assert error

def test_outbox_retries_raw_vault_failure_with_the_same_event_id(monkeypatch, tmp_path):
    cfg = {
        "enabled": True,
        "url": "https://hub.invalid",
        "capture_enabled": True,
        "moments_enabled": True,
    }
    monkeypatch.setattr(bridge, "OUTBOX_PATH", tmp_path / "outbox.sqlite3")
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    monkeypatch.setattr(bridge, "_in_cooldown", lambda kind="read": False)

    with bridge.closing(bridge._outbox()) as conn:
        conn.execute(
            "INSERT INTO outbox (actor,user_message,ai_response,chat_type,created_at,next_at,"
            "event_id,source_ai,platform,hub,chat_id,sender_type,kind) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("lucien", "跨平台测试词", "我记得", "private", 1.0, 0.0,
             "stable-event-123", "lucien", "aionshome",
             bridge.hub_id(cfg), "synthetic-chat", "owner", "capture"),
        )
        conn.commit()

    acknowledgements = [
        json.dumps({"status": "error", "error": "raw_vault_write_failed"}),
        json.dumps({"status": "buffered"}),
    ]
    sent_ids = []

    async def fake_send(_cfg, row, *, receipt=None):
        sent_ids.append(row["event_id"])
        return bridge._capture_ack_outcome(acknowledgements.pop(0))

    monkeypatch.setattr(bridge, "_send_capture", fake_send)

    assert asyncio.run(bridge.drain_outbox()) == 0
    with bridge.closing(bridge._outbox()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM outbox").fetchone()
        assert row["state"] == "pending"
        assert row["attempts"] == 1
        assert row["event_id"] == "stable-event-123"
        conn.execute("UPDATE outbox SET next_at=0")
        conn.commit()

    assert asyncio.run(bridge.drain_outbox()) == 1
    with bridge.closing(bridge._outbox()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert sent_ids == ["stable-event-123", "stable-event-123"]


def _proof(event_id="stable-receipt", raw_id=42, complete=True, **extra):
    return json.dumps({"status": "buffered", "raw_event_id": raw_id,
                       "capture_receipt": {"version": 1, "event_id": event_id,
                                           "raw_event_id": raw_id, "complete": complete,
                                           **extra}})


@pytest.mark.parametrize("body,expected", [
    (_proof(), "ok"),
    (_proof(event_id="wrong"), "uncertain"),
    (_proof(raw_id=True), "uncertain"),
    (_proof(version=2), "uncertain"),
    (_proof(complete="true"), "uncertain"),
    ('{"status":"duplicate","raw_event_id":42}', "ok"),
])
def test_versioned_ack_only_confirms_matching_receipts(body, expected):
    receipt = {}
    outcome, _ = bridge._capture_ack_outcome(
        body, receipt=receipt, expected_event_id="stable-receipt")
    assert outcome == expected
    assert bool(receipt) == (body == _proof())


@pytest.mark.parametrize("body,count,remaining,complete", [
    (_proof(), 1, 0, 1),
    (_proof(complete=False), 1, 0, 0),
    (_proof(event_id="wrong"), 0, 1, None),
    ('{"status":"buffered"}', 0, 0, None),
])
def test_receipt_saved_before_queue_removed(monkeypatch, tmp_path, body, count, remaining, complete):
    cfg = {"enabled": True, "url": "https://hub.invalid", "capture_enabled": True}
    monkeypatch.setattr(bridge, "OUTBOX_PATH", tmp_path / "outbox.sqlite3")
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    monkeypatch.setattr(bridge, "_in_cooldown", lambda kind="read": False)
    with bridge.closing(bridge._outbox()) as conn, conn:
        conn.execute(
            "INSERT INTO outbox (actor,user_message,ai_response,chat_type,created_at,next_at,"
            "event_id,source_ai,platform,hub,chat_id,sender_type,kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("connor", "synthetic input", "synthetic reply", "private", 1.0, 0.0,
             "stable-receipt", "lucien", "aionshome", bridge.hub_id(cfg), "synthetic-chat", "", "capture"))
    async def fake_call(cfg, tool, arguments, sent):
        sent.append(True)
        assert arguments["event_id"] == "stable-receipt"
        return body
    monkeypatch.setattr(bridge, "_call_tool", fake_call)
    assert asyncio.run(bridge.drain_outbox()) == int(remaining == 0)
    with bridge.closing(bridge._outbox()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == remaining
        rows = conn.execute("SELECT raw_event_id,complete FROM capture_receipts").fetchall()
        assert rows == ([(42, complete)] if count else [])
        columns = {r[1] for r in conn.execute("PRAGMA table_info(capture_receipts)")}
        assert not columns.intersection({"user_message", "ai_response", "content", "payload"})


def test_rest_receipt_not_truncated_at_200_chars(monkeypatch):
    body = json.loads(_proof(event_id="evt-rest-1"))
    body["capture_receipt"]["padding"] = "x" * 250
    receipt = {}
    response = _FakeHttpResponse(200, json.dumps(body))
    monkeypatch.setattr(bridge, "_http_client", lambda timeout: _FakeHttpClient(response))
    result = asyncio.run(bridge._post_capture_rest(
        {"capture_timeout_seconds": 2}, "https://hub.invalid",
        {"Authorization": "Bearer synthetic"}, {"event_id": "evt-rest-1"}, receipt=receipt))
    assert result == ("ok", "")
    assert receipt == {"event_id": "evt-rest-1", "raw_event_id": 42, "complete": True}


@pytest.mark.parametrize("chat_type,base,expected", [
    ("private", "aionshome", "aionshome"),
    ("private_group", "aionshome", "aionshome-group"),
    ("private", "custom-home", "custom-home"),
    ("private_group", "custom-home", "custom-home-group"),
])
def test_incremental_context_explicit_platform_matches_capture(monkeypatch, chat_type, base, expected):
    cfg = {"actors": {"aion":"claude"}, "platform":base}
    calls = []
    async def fake_call(cfg, tool, args):
        calls.append((tool, args))
        return '{"text":"synthetic"}'
    monkeypatch.setattr(bridge, "_call_tool", fake_call)
    result = asyncio.run(bridge._incremental_block(cfg, "aion", "synthetic", "42", chat_type))
    assert "synthetic" in result
    assert calls[0][0] == "context"
    assert calls[0][1]["platform"] == expected
    assert calls[0][1]["chat_type"] == chat_type
    assert calls[0][1]["chat_id"] == "42"
    assert bridge._capture_platform(cfg, "private" if chat_type == "private" else "group") == expected


def test_context_delivery_receipt_waits_for_model_delivery(monkeypatch):
    cfg = {"enabled": True, "url": "https://hub.invalid", "token": "test-only",
           "actors":{"aion":"jasper"}}
    calls = []
    async def direct(cfg,tool,args):
        calls.append(dict(args))
        if args["mode"] == "incremental_receipt":
            return json.dumps({"text":"synthetic context","metadata":{"continuity":{"delivery_token":"opaque"}}})
        assert args["mode"] == "continuity_ack"
        return '{"acknowledged":true}'
    monkeypatch.setattr(bridge,"load_config",lambda:cfg)
    monkeypatch.setattr(bridge,"_call_tool",direct)
    block = asyncio.run(bridge._incremental_block(cfg,"aion","red","42"))
    assert "synthetic context" in block
    assert isinstance(block, bridge.HubContextBlock)
    assert len(block._memory_hub_receipts) == 1
    assert [x["mode"] for x in calls] == ["incremental_receipt"]
    receipt = block._memory_hub_receipts[0]
    assert receipt["delivery_token"] == "opaque" and receipt["chat_id"] == "42"
    assert receipt["source_ai"] == "jasper" and receipt["platform"] == "aionshome"
    assert asyncio.run(bridge.acknowledge_model_delivery(block._memory_hub_receipts)) == 1
    assert [x["mode"] for x in calls] == ["incremental_receipt","continuity_ack"]
    assert calls[1]["message"] == "opaque" and calls[1]["chat_id"] == "42"


def test_context_delivery_receipt_survives_prompt_combination(monkeypatch):
    cfg = {"enabled": True, "url": "https://hub.invalid", "token": "test-only",
           "actors":{"aion":"jasper"}}
    async def direct(cfg,tool,args):
        return json.dumps({"text":"synthetic context","metadata":{"continuity":{"delivery_token":"opaque"}}})
    monkeypatch.setattr(bridge,"_call_tool",direct)
    block = asyncio.run(bridge._incremental_block(cfg,"aion","red","42"))
    combined = bridge.with_delivery_receipts("[背景记忆]\nlocal facts\n\n" + str(block), block)
    assert isinstance(combined, bridge.HubContextBlock)
    assert combined._memory_hub_receipts[0]["expected_text"] in combined


def test_context_delivery_ack_failure_does_not_break_reply(monkeypatch):
    cfg = {"enabled": True, "url": "https://hub.invalid", "token": "test-only",
           "actors":{"aion":"jasper"}}
    calls = []
    async def direct(cfg,tool,args):
        calls.append(dict(args))
        if args["mode"] == "continuity_ack":
            raise TimeoutError("synthetic loss")
        return '{"text":"received context","metadata":{"continuity":{"delivery_token":"opaque"}}}'
    monkeypatch.setattr(bridge,"load_config",lambda:cfg)
    monkeypatch.setattr(bridge,"_call_tool",direct)
    block = asyncio.run(bridge._incremental_block(cfg,"aion","red","42"))
    assert "received context" in block
    assert [x["mode"] for x in calls] == ["incremental_receipt"]
    assert asyncio.run(bridge.acknowledge_model_delivery(block._memory_hub_receipts)) == 0
    assert [x["mode"] for x in calls] == ["incremental_receipt","continuity_ack"]


def test_model_delivery_requires_explicit_hub_ack(monkeypatch):
    cfg = {"enabled": True, "url": "https://hub.invalid", "token": "test-only",
           "actors":{"aion":"jasper"}}
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    responses = iter([
        '{"text":"synthetic context","metadata":{"continuity":{"delivery_token":"opaque"}}}',
        '{"acknowledged":false}', '{"acknowledged":"true"}', '{"error":"expired"}',
        'not json', '{"result":{"acknowledged":true}}',
    ])
    async def direct(cfg, tool, args):
        return next(responses)
    monkeypatch.setattr(bridge, "_call_tool", direct)
    block = asyncio.run(bridge._incremental_block(cfg,"aion","red","42"))
    for _ in range(4):
        assert asyncio.run(bridge.acknowledge_model_delivery(block._memory_hub_receipts)) == 0
    assert asyncio.run(bridge.acknowledge_model_delivery(block._memory_hub_receipts)) == 1


def test_legacy_context_mode_has_no_delivery_receipt(monkeypatch):
    cfg = {"actors":{"aion":"jasper"}}
    calls = []
    async def old(cfg,tool,args):
        calls.append(dict(args))
        return ("{\"error\":\"unknown mode 'incremental_receipt'\"}" if args["mode"] == "incremental_receipt"
                else '{"text":"legacy context"}')
    monkeypatch.setattr(bridge,"_call_tool",old)
    block = asyncio.run(bridge._incremental_block(cfg,"aion","red","42"))
    assert "legacy context" in block
    assert not getattr(block, "_memory_hub_receipts", ())
    assert [x["mode"] for x in calls] == ["incremental_receipt","incremental"]


def test_user_only_capture_receipt_is_not_full_dialogue_coverage(monkeypatch, tmp_path):
    cfg = {"enabled": True, "url": "https://hub.invalid", "capture_enabled": True}
    monkeypatch.setattr(bridge, "OUTBOX_PATH", tmp_path / "outbox.sqlite3")
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    monkeypatch.setattr(bridge, "_in_cooldown", lambda kind="read": False)
    with bridge.closing(bridge._outbox()) as conn, conn:
        conn.execute(
            "INSERT INTO outbox (actor,user_message,ai_response,chat_type,created_at,next_at,"
            "event_id,source_ai,platform,hub,chat_id,sender_type,kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("connor", "synthetic input", "", "private", 1.0, 0.0,
             "stable-receipt", "lucien", "aionshome", bridge.hub_id(cfg), "synthetic-chat", "", "capture"))
    async def fake_call(cfg, tool, args, sent):
        sent.append(True)
        assert args["user_message"] == "synthetic input" and args["ai_response"] == ""
        return _proof()
    monkeypatch.setattr(bridge, "_call_tool", fake_call)
    assert asyncio.run(bridge.drain_outbox()) == 1
    with bridge.closing(bridge._outbox()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
        assert conn.execute("SELECT raw_event_id,complete FROM capture_receipts").fetchall() == [(42,0)]
