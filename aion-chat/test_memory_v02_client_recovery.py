"""Client-side raw-only queue contract with synthetic HTTP replies."""
import asyncio
import time
from contextlib import closing
import httpx
import pytest
import memory_hub_bridge as bridge
from test_hub_review import hub, Response

@pytest.fixture
def recovery(tmp_path,monkeypatch):
    cfg={"enabled":True,"url":"https://synthetic.invalid/mcp","capture_enabled":True,
         "moments_enabled":True,"actors":{"connor":"lucien"}}
    monkeypatch.setattr(bridge,"OUTBOX_PATH",tmp_path/"outbox.db")
    monkeypatch.setattr(bridge,"load_config",lambda:cfg)
    monkeypatch.setattr(bridge,"_in_cooldown",lambda kind="read":False)
    monkeypatch.setattr(bridge,"_trip",lambda *args:None)
    calls=[]
    stored={}
    def reply(request):
        import json
        if request.url.path=="/api/rollback/status":
            return httpx.Response(200,json={"ok":True,"mode":"raw_capture_only",
                "normal_healthy":False,"raw_capture":True,"memory_writes":False,"maintenance":False})
        assert request.url.path=="/api/capture/log"
        body=json.loads(request.content)
        event=body["event_id"]
        if event in stored and stored[event]!=body:
            return httpx.Response(409,json={"detail":"Capture identity collision"})
        status="duplicate" if event in stored else "logged_only"
        stored[event]=body
        return httpx.Response(200,json={"status":status,"raw_event_id":list(stored).index(event)+1,
            "capture_receipt":{"version":1,"event_id":event,"raw_event_id":list(stored).index(event)+1,"complete":True},
            "recovery_pending":True,"mode":"raw_capture_only"})
    monkeypatch.setattr(bridge,"_http_client",lambda timeout:httpx.AsyncClient(transport=httpx.MockTransport(reply),timeout=timeout))
    async def mcp(cfg,tool,arguments,sent=None):
        calls.append(tool)
        raise RuntimeError("synthetic MCP unavailable")
    monkeypatch.setattr(bridge,"_call_tool",mcp)
    return cfg,stored,calls

def enqueue(cfg,event,*,kind="capture",scope="private",actor="lucien",text="synthetic",chat="chat",owner=""):
    with closing(bridge._outbox()) as c,c:
        c.execute("INSERT INTO outbox(actor,user_message,ai_response,chat_type,created_at,next_at,event_id,"
                  "source_ai,platform,hub,chat_id,sender_type,kind,payload) VALUES(?,?,?,?,?,0,?,?,?,?,?,?,?,?)",
                  ("connor",text,"reply",scope,time.time(),event,actor,
                   "aionshome" if scope=="private" else "aionshome-group",
                   bridge.hub_id(cfg),chat,owner,kind,"{}"))

def queue():
    with closing(bridge._outbox()) as c:
        return c.execute("SELECT event_id,state,last_error FROM outbox ORDER BY id").fetchall()

def test_private_recovery_keeps_remember_pending_and_raw_delivered(recovery,monkeypatch):
    cfg,stored,calls=recovery
    monkeypatch.delenv("MEMORY_HUB_OWNER_SECRET",raising=False)
    enqueue(cfg,"memory",kind="remember")
    enqueue(cfg,"private",owner="owner")
    enqueue(cfg,"group",scope="group",owner="owner")
    assert asyncio.run(bridge.drain_outbox())==2
    assert stored["private"]["chat_type"]=="private"
    assert stored["group"]["chat_type"]=="private_group"
    assert stored["private"]["ai_id"]==stored["group"]["ai_id"]=="lucien"
    assert "sender_type" not in stored["private"] and "sender_type" not in stored["group"]
    assert queue()==[("memory","pending","恢复模式：长期记忆暂停写入")]
    assert calls==["remember"]
    with closing(bridge._outbox()) as c:
        assert c.execute("SELECT event_id,complete FROM capture_receipts ORDER BY event_id").fetchall()==[("group",1),("private",1)]

def test_retry_exact_event_after_response_loss(recovery,monkeypatch):
    cfg,stored,calls=recovery
    enqueue(cfg,"retry")
    original=bridge._post_capture_rest
    first=True
    async def lose(*a,**kw):
        nonlocal first
        result=await original(*a,**kw)
        if first:
            first=False
            return "uncertain","response lost"
        return result
    monkeypatch.setattr(bridge,"_post_capture_rest",lose)
    assert asyncio.run(bridge.drain_outbox())==0
    assert queue()[0][:2]==("retry","pending")
    with closing(bridge._outbox()) as c,c:
        c.execute("UPDATE outbox SET next_at=0")
    assert asyncio.run(bridge.drain_outbox())==1
    assert len(stored)==1
    assert not queue()

def test_long_and_collision_never_removed_or_expired(recovery):
    cfg,stored,calls=recovery
    enqueue(cfg,"long",text="x"*4001)
    enqueue(cfg,"normal")
    assert asyncio.run(bridge.drain_outbox())==1
    assert queue()[0][:2]==("long","uncertain")
    enqueue(cfg,"normal",text="different")
    assert asyncio.run(bridge.drain_outbox())==0
    assert len(stored)==1
    assert all(r[2].startswith("恢复保护：") for r in queue())
    with closing(bridge._outbox()) as c,c:
        c.execute("UPDATE outbox SET created_at=0")
    asyncio.run(bridge.drain_outbox())
    assert len(queue())==2

def test_unconfirmed_probe_does_not_change_transport(recovery,monkeypatch):
    cfg,stored,calls=recovery
    enqueue(cfg,"unknown")
    monkeypatch.setattr(bridge,"_http_client",lambda timeout:httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(503,json={"mode":"raw_capture_only","ok":False}))))
    assert asyncio.run(bridge.drain_outbox())==0
    assert queue()[0][:2]==("unknown","pending")
    assert not stored

def test_read_context_unavailable_not_memory_text(recovery):
    cfg,stored,calls=recovery
    assert asyncio.run(bridge.context_block("connor","synthetic","chat","private_group"))==""
    assert calls==["context"]
    assert not stored

def test_home_owner_routes_show_recovery_not_empty_or_saved(hub):
    c,calls,answers=hub
    for url in ("/api/hub-review/summary","/api/hub-review/list","/api/hub-review/library?view=todos",
                "/api/hub-review/library?view=keepsakes","/api/hub-review/library?view=about"):
        answers.append(Response(503,{"mode":"raw_capture_only"}))
        r=c.get(url)
        assert r.status_code==503 and "紧急保护模式" in r.json()["detail"],r.text
        assert "items" not in r.json()
    answers.append(Response(503,{"mode":"raw_capture_only"}))
    r=c.post("/api/hub-review/todo/synthetic",json={"action":"complete","expected_version":"a"*64})
    assert r.status_code==503 and "紧急保护模式" in r.json()["detail"]
    assert "ok" not in r.json()
