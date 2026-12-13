"""Owner proof cannot retroactively apply to a queued MCP turn."""
import asyncio
import sqlite3
import pytest
import memory_hub_bridge as bridge


@pytest.fixture
def outbox(tmp_path, monkeypatch):
    cfg = dict(enabled=True, url="https://hub.invalid/mcp", token="synthetic-shared",
               actors={"animal":"lucien"})
    monkeypatch.setattr(bridge, "OUTBOX_PATH", tmp_path / "test.db")
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", "synthetic-owner")
    monkeypatch.setattr(bridge, "_kick_drain", lambda: None)
    return cfg


def last():
    with bridge.closing(bridge._outbox()) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT 1").fetchone())


@pytest.mark.parametrize("recovery", [True, False])
@pytest.mark.parametrize("room", ["private","connor_1v1","aion_1v1","seat_1v1"])
def test_owner_route(outbox, monkeypatch, recovery, room):
    bridge.schedule_chatroom_capture("animal","synthetic","ok",room,"test-room")
    row = last()
    seen = []
    async def post(cfg, base, headers, body, *, receipt=None):
        assert headers["Authorization"] == "Bearer synthetic-owner"
        assert body["sender_type"] == "owner" and body["chat_type"] == "private"
        assert body["event_id"] == row["event_id"] and not body.get("sender_id")
        seen.append(body["event_id"])
        if receipt is not None:
            receipt.update(event_id=body["event_id"],complete=True)
        return "ok", ""
    monkeypatch.setattr(bridge, "_post_capture_rest", post)
    send = bridge._send_recovery_capture if recovery else bridge._send_capture
    assert asyncio.run(send(outbox, row))[0] == "ok" and len(seen)==1


def test_owner_proof_exclusions(outbox, monkeypatch):
    bridge.schedule_chatroom_capture("animal","hello","ok","private","test-room")
    row = last()
    for change in (dict(sender_type="owner"),dict(sender_type=""),dict(chat_id=""),
                   dict(platform="telegram"),dict(event_id=""),dict(hub="different"),
                   dict(chat_type="group"),dict(user_message="x"*4001)):
        assert not bridge._private_owner_capture(outbox, {**row, **change})
    bridge.schedule_capture("animal","hello","ok",chat_id="test-room")
    assert not bridge._private_owner_capture(outbox,last())
    monkeypatch.delenv("MEMORY_HUB_OWNER_SECRET")
    bridge.schedule_chatroom_capture("animal","hello","ok","private","test-room")
    assert not bridge._private_owner_capture(outbox,last())


def test_timeout_does_not_retry_with_a_different_identity(outbox, monkeypatch):
    bridge.schedule_chatroom_capture("animal","hello","ok","private","test-room")
    async def post(*a, **kw):
        return "uncertain","timeout"
    async def unexpected(*a, **kw):
        pytest.fail("must not duplicate an uncertain owner request")
    monkeypatch.setattr(bridge, "_post_capture_rest", post)
    monkeypatch.setattr(bridge, "_call_tool", unexpected)
    assert asyncio.run(bridge._send_capture(outbox,last()))[0] == "uncertain"

def test_empty_http_200_is_not_a_storage_receipt():
    assert bridge._capture_ack_outcome("")[0] == "uncertain"


def test_owner_outbox_strips_tool_commands_before_signing(outbox):
    bridge.schedule_chatroom_capture("animal","放首歌","好呀[MUSIC:晴天]","private","test-room")
    assert last()["ai_response"] == "好呀"

@pytest.mark.parametrize("scene", ["", "public_group", "big_group", "other", "group"])
def test_unknown_scene_never_becomes_private(outbox, monkeypatch, scene):
    calls=[]
    async def record(*a,**k):
        calls.append(1)
        return "unexpected"
    monkeypatch.setattr(bridge,"_call_tool",record)
    monkeypatch.setattr(bridge,"schedule_capture",lambda *a,**kw:calls.append(kw["chat_type"]))
    assert asyncio.run(bridge._context_block("animal","hi","room",scene)) == ""
    assert asyncio.run(bridge._incremental_block(outbox,"animal","hi","room",scene)) == ""
    assert asyncio.run(bridge.handoff_block("animal",scene)) == ""
    bridge.schedule_chatroom_capture("animal","hi","response",scene,"room")
    assert calls == (["group"] if scene=="group" else [])


def test_roomless_group_never_reads_private(outbox, monkeypatch):
    async def forbidden(*a,**kw):
        pytest.fail("no owner or incremental fallback")
    monkeypatch.setattr(bridge,"_call_tool",forbidden)
    assert asyncio.run(bridge._context_block("animal","hi","","private_group")) == ""
    assert asyncio.run(bridge.handoff_block("animal","private_group")) == ""
