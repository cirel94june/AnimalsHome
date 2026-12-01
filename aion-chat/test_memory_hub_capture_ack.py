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
