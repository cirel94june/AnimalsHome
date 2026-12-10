"""Internal spool, real Home outbox and mocked transport; no external ingress."""
import asyncio
import json
from contextlib import closing
import httpx
import pytest
import memory_hub_bridge as bridge
import tg_raw_spool as spool

@pytest.fixture
def env(tmp_path,monkeypatch):
    cfg={"enabled":True,"url":"https://fixture.invalid/mcp","capture_enabled":True,
         "actors":{"connor":"lucien","aion":"claude","ai3":"jasper"}}
    monkeypatch.setattr(bridge,"OUTBOX_PATH",tmp_path/"outbox.db")
    monkeypatch.setattr(bridge,"load_config",lambda:cfg)
    monkeypatch.setattr(bridge,"_in_cooldown",lambda *a:False)
    calls=[]
    state={"mode":"ok"}
    def http(req):
        if req.url.path=="/api/rollback/status":
            return httpx.Response(404)
        assert req.url.path=="/api/capture/log"
        data=json.loads(req.content)
        calls.append(data)
        if state["mode"]=="fail":
            return httpx.Response(503,json={"detail":"unavailable"})
        if state["mode"]=="reject":
            return httpx.Response(409,json={"detail":"collision"})
        if state["mode"]=="legacy":
            return httpx.Response(200,json={"status":"buffered"})
        if state["mode"]=="mismatch":
            event="wrong"
        else:
            event=data["message_id"]
        return httpx.Response(200,json={"status":"logged_only","raw_event_id":42,
            "mode":"raw_capture_only","capture_receipt":{"version":1,"event_id":event,
            "raw_event_id":42,"complete":True}})
    monkeypatch.setattr(bridge,"_http_client",lambda timeout:httpx.AsyncClient(transport=httpx.MockTransport(http)))
    return cfg,calls,state

def body(**kw):
    return {"chat_id":"123","message_id":"7","sender_id":"123","sender_type":"user",
            "thread_id":"","reply_to_id":"","user_message":"synthetic","ai_response":"reply",**kw}

def enqueue(env,**kw):
    return spool.enqueue(actor=kw.pop("actor","connor"),source_ai=kw.pop("source_ai","lucien"),
        permitted_scope=kw.pop("scope","private"),body=body(**kw),cfg=env[0])

def rows():
    with closing(bridge._outbox()) as c:
        return c.execute("SELECT event_id,state,user_message FROM outbox WHERE kind='tg_raw' ORDER BY id").fetchall()

def test_durable_enqueue_and_delivery_receipt(env):
    assert enqueue(env)=={"status":"queued","event_id":"7"}
    assert enqueue(env)=={"status":"queued","event_id":"7"}
    assert len(rows())==1
    # Simulate a process interruption while sending; reopen existing DB.
    with closing(bridge._outbox()) as c,c:
        c.execute("UPDATE outbox SET state='sending' WHERE kind='tg_raw'")
    bridge.recover_outbox()
    assert asyncio.run(bridge.drain_outbox())==1
    assert not rows()
    assert enqueue(env)=={"status":"delivered","event_id":"7","raw_event_id":42}
    assert enqueue(env,user_message="different")["status"]=="conflict"
    assert len(env[1])==1

@pytest.mark.parametrize("mode",["fail","legacy","mismatch"])
def test_uncertain_ack_keeps_exact_turn(env,mode):
    assert enqueue(env)["status"]=="queued"
    env[2]["mode"]=mode
    assert asyncio.run(bridge.drain_outbox())==0
    assert rows()==[("7","pending","synthetic")]
    with closing(bridge._outbox()) as c,c:
        c.execute("UPDATE outbox SET next_at=0")
    env[2]["mode"]="ok"
    assert asyncio.run(bridge.drain_outbox())==1
    assert env[1][0]==env[1][1]

def test_overlong_and_rejected_records_not_erased(env):
    assert enqueue(env,user_message="字"*4001)["status"]=="held"
    assert enqueue(env,message_id="8")["status"]=="queued"
    env[2]["mode"]="reject"
    assert asyncio.run(bridge.drain_outbox())==0
    assert rows()==[("7","uncertain","字"*4001),("8","uncertain","synthetic")]
    with closing(bridge._outbox()) as c,c:
        c.execute("UPDATE outbox SET created_at=0")
    asyncio.run(bridge.drain_outbox())
    assert len(rows())==2
    assert len(env[1])==1

@pytest.mark.parametrize("kw",[
    {"source_ai":"jasper"},{"actor":"ai3"},{"scope":"private_group"},
    {"sender_id":"456"},{"sender_type":"owner"},{"message_id":""},
    {"user_message":"","ai_response":""},{"chat_id":"-123"},
    {"platform":"aionshome"},{"ai_id":"jasper"}])
def test_identity_and_scene_validation(env,kw):
    assert enqueue(env,**kw)["status"] in ("scope_refused","invalid")
    assert not rows()

def test_group_scope_and_full_metadata(env):
    assert enqueue(env,scope="private_group",chat_id="-123",sender_id="456",
                   thread_id="9",reply_to_id="2")["status"]=="queued"
    assert enqueue(env,scope="public_group",chat_id="-123",sender_id="456",
                   thread_id="9",reply_to_id="2")["status"]=="conflict"
    assert asyncio.run(bridge.drain_outbox())==1
    sent=env[1][0]
    assert (sent["chat_type"],sent["thread_id"],sent["reply_to_id"],sent["sender_id"])==("private_group","9","2","456")
    assert sent["ai_id"]=="lucien" and sent["platform"]=="telegram"

def test_reconfiguration_never_rebinds_accepted_turn(env):
    assert enqueue(env)["status"]=="queued"
    env[0]["url"]="https://new.invalid/mcp"
    assert enqueue(env)["status"]=="conflict"
    assert asyncio.run(bridge.drain_outbox())==0
    assert rows()==[("7","held","synthetic")]
    assert not env[1]

def test_alias_switch_cannot_duplicate(env):
    assert enqueue(env,actor="aion",source_ai="cloudy")["status"]=="queued"
    assert enqueue(env,actor="aion",source_ai="claude")["status"]=="conflict"

def test_bounded_capacity_refuses_without_eviction(env,monkeypatch):
    monkeypatch.setattr(spool,"MAX_TURNS",1)
    assert enqueue(env,user_message="字"*4001)["status"]=="held"
    assert enqueue(env,message_id="8")["status"]=="full"
    assert rows()==[("7","uncertain","字"*4001)]

def test_changed_payload_is_not_sent(env):
    assert enqueue(env)["status"]=="queued"
    with closing(bridge._outbox()) as c,c:
        c.execute("UPDATE outbox SET user_message='changed' WHERE kind='tg_raw'")
    assert asyncio.run(bridge.drain_outbox())==0
    assert rows()==[("7","uncertain","changed")]
    assert not env[1]
