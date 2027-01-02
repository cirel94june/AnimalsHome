"""Synthetic owner-private gateway integration, including actual relay executor."""
import json
import pytest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import cf_access
import test_cf_access as cf
import tg_shared_budget as b
import tg_shared_library as lib
import tg_shared_execute as e
from routes import tg_shared_bot as gateway
from test_tg_shared_library import fixture
from test_tg_shared_budget import budget,setup
from test_tg_shared_execute import Raw,answer

URL="https://"+cf.HOST
API="/api/outing/tg-shared-execute"
KEY="dedicated-fixture-"+"x"*32
OUTING="outing-fixture-"+"y"*32
OWNER="1234"
def payload(**changes):
    return {"chat_kind":"private","chat_id":OWNER,"sender_id":OWNER,
            "message_id":"5678","messages":[{"role":"user","content":"hello"}],**changes}

def headers(**changes):
    h={"Cf-Access-Jwt-Assertion":cf.token(email="",common_name="fixture-service",aud=["outing-fixture"]),
       "Authorization":"Bearer "+OUTING,"X-AH-Shared-Key":KEY}
    h.update(changes)
    return h

@pytest.fixture
def client(budget,monkeypatch):
    for k,v in {"AIONSHOME_CF_ACCESS_TEAM":cf.TEAM,"AIONSHOME_CF_ACCESS_AUD":cf.AUD,
                "AIONSHOME_CF_ACCESS_OUTING_AUD":"outing-fixture","AIONSHOME_PUBLIC_HOST":cf.HOST,
                "AIONSHOME_OUTING_KEY_AION":OUTING,"AIONSHOME_TG_SHARED_KEY_AION":KEY,
                "AIONSHOME_TG_SHARED_OWNER_ID":OWNER}.items():
        monkeypatch.setenv(k,v)
    for actor in lib.ACTORS:
        monkeypatch.delenv("AIONSHOME_TG_SHARED_ENABLE_"+actor.upper(),raising=False)
    async def certs(issuer):return cf._jwks()
    monkeypatch.setattr(cf_access,"_fetch_certs",certs)
    monkeypatch.setattr(cf_access,"_CERTS",cf_access._Certs())
    app=FastAPI();app.include_router(gateway.router);app.add_middleware(cf_access.CloudflareAccessMiddleware)
    return TestClient(app,base_url=URL)

def post(client,data=None,h=None):
    return client.post(API,json=payload() if data is None else data,headers=headers() if h is None else h)

def mock_relay(monkeypatch,fixture):
    calls=[]
    async def address(url,*,public_only):
        assert public_only and url.host=="relay.invalid"
        return "8.8.8.8"
    async def handler(req):
        calls.append(req)
        assert req.headers["x-api-key"]==fixture[0]["api_key"]
        assert req.headers["Host"]=="relay.invalid"
        assert json.loads(req.content)["model"]=="[ais]fixture"
        return httpx.Response(200,stream=Raw(json.dumps(answer("anthropic")).encode()))
    monkeypatch.setattr(e.relay_models,"_pick_address",address)
    monkeypatch.setattr(e,"_client",lambda:httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return calls

def test_default_disabled_and_explicit_shared_policy(client,monkeypatch,fixture):
    calls=mock_relay(monkeypatch,fixture)
    assert post(client).status_code==403
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_private_enabled("aion",True,"")
    status=client.post("/api/outing/tg-shared-status",json={},headers=headers())
    assert status.status_code==200 and status.json()["private_enabled"] is True
    assert post(client).status_code==409
    assert not b.DB.exists()
    setup()
    result=post(client)
    assert result.status_code==200,result.text
    assert result.json()["text"]=="Reply"
    assert result.json()["model_key"]=="model-a"
    assert len(calls)==1
    assert "test-key-never-expose" not in result.text
    assert post(client).status_code==409
    assert len(calls)==1
    assert b.recent("aion")[0]["request_id"]=="tg-private:1234:5678"

def test_no_owner_or_service_key_bypass(client,monkeypatch):
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_private_enabled("aion",True,"")
    for h in ({},headers(**{"X-AH-Shared-Key":""}),headers(Authorization="Bearer invalid"),
              headers(**{"Cf-Access-Jwt-Assertion":cf.token()}),headers(Host="localhost"),
              headers(**{"Cf-Access-Jwt-Assertion":cf.token(email="",common_name="fixture-service",aud=["outing-fixture"],exp=1)})):
        assert post(client,h=h).status_code==403
    monkeypatch.setenv("AIONSHOME_TG_SHARED_KEY_CONNOR",KEY)
    assert post(client).status_code==403
    monkeypatch.delenv("AIONSHOME_TG_SHARED_KEY_CONNOR")
    monkeypatch.setenv("AIONSHOME_TG_SHARED_KEY_AION",OUTING)
    assert post(client,h=headers(**{"X-AH-Shared-Key":OUTING})).status_code==403
    assert not b.DB.exists()

@pytest.mark.parametrize("changes,code",[
    ({"chat_kind":"public_group"},403),({"chat_id":"9999"},403),
    ({"sender_id":"9999"},403),({"message_id":"0"},403),
    ({"message_id":5678},403),({"actor":"connor"},400),
    ({"model_key":"model-b"},400),({"output_tokens":9000},400),
    ({"api_key":"arbitrary"},400)])
def test_wrong_scope_and_client_selected_route_refused(client,monkeypatch,changes,code):
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_private_enabled("aion",True,"")
    assert post(client,payload(**changes)).status_code==code
    assert not b.DB.exists()

def test_pause_revocation_and_disable_during_dns(client,monkeypatch,fixture):
    calls=mock_relay(monkeypatch,fixture)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_private_enabled("aion",True,"")
    grant,rev=setup()
    async def address(url,*,public_only):
        monkeypatch.delenv("AIONSHOME_TG_SHARED_ENABLE_AION")
        return "8.8.8.8"
    monkeypatch.setattr(e.relay_models,"_pick_address",address)
    assert post(client).json()["detail"]=="dispatch_disabled"
    assert not calls and b.recent("aion")[0]["status"]=="not_sent"
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    b.pause("aion",rev)
    assert post(client,payload(message_id="5679")).json()["detail"]=="policy_disabled"
    assert not calls

def test_status_endpoint_is_authenticated_and_private_switch_defaults_off(client,monkeypatch):
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    r=client.post("/api/outing/tg-shared-status",json={},headers=headers())
    assert r.status_code==200,r.text
    assert r.json()=={"ok":True,"private_enabled":False}
    denied=client.post(API,json=payload(),headers=headers())
    assert denied.status_code==403 and denied.json()["detail"]=="private_disabled"
    assert client.post("/api/outing/tg-shared-status",json={},headers={}).status_code==403

def test_group_scope_is_explicit_separate_and_same_budget(client,monkeypatch,fixture):
    calls=mock_relay(monkeypatch,fixture)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    small=payload(chat_kind="small_group",chat_id="-1234",sender_id="2345")
    big=payload(chat_kind="big_group",chat_id="-5678",sender_id="3456")
    endpoint="/api/outing/tg-shared-status"
    for kind in ("small_group","big_group"):
        assert client.post(endpoint,json={"chat_kind":kind},headers=headers()).json()=={"ok":True,"group_enabled":False}
    assert post(client,small).json()["detail"]=="group_disabled"
    lib.set_private_enabled("aion",True,"")
    assert post(client,small).json()["detail"]=="group_disabled"
    setup()
    rev=lib.set_group_enabled("aion","small_group",True,"")
    assert client.post(endpoint,json={"chat_kind":"big_group"},headers=headers()).json()["group_enabled"] is False
    assert post(client,big).json()["detail"]=="group_disabled"
    assert not calls
    big_rev=lib.set_group_enabled("aion","big_group",True,"")
    assert client.post(endpoint,json={"chat_kind":"big_group"},headers=headers()).json()=={"ok":True,"group_enabled":True}
    assert post(client,small).status_code==200
    # Same message in the same group under a different classification is not billed twice.
    assert post(client,{**small,"chat_kind":"big_group"}).json()["detail"]=="duplicate_request"
    assert post(client,big).status_code==200
    assert len(calls)==2
    assert {r["request_id"] for r in b.recent("aion")}=={"tg-group:-1234:5678","tg-group:-5678:5678"}
    for change in ({"chat_id":"1234"},{"sender_id":"-99"},{"message_id":"0"},{"chat_kind":"public_group"}):
        assert post(client,{**small,**change}).status_code==403
    lib.set_group_enabled("aion","big_group",False,big_rev)
    assert client.post(endpoint,json={"chat_kind":"small_group"},headers=headers()).json()["group_enabled"]
    assert post(client,{**big,"message_id":"5679"}).json()["detail"]=="group_disabled"
    lib.set_group_enabled("aion","small_group",False,rev)
    assert post(client,{**big,"message_id":"5679"}).json()["detail"]=="group_disabled"
    assert lib.private_setting("aion")["enabled"] is True
    assert len(calls)==2

@pytest.mark.parametrize("initial",[0,1])
def test_inherit_legacy_switch_and_split_once(fixture,initial):
    import sqlite3
    with sqlite3.connect(lib.DB) as db:
        db.execute("CREATE TABLE group_settings(actor TEXT PRIMARY KEY,enabled INTEGER,revision TEXT,changed_at INTEGER)")
        db.execute("INSERT INTO group_settings VALUES ('aion',?,'before',0)",(initial,))
    assert all(s["enabled"]==bool(initial) for s in lib.group_settings("aion").values())
    lib.set_group_enabled("aion","big_group",not initial,"before")
    groups=lib.group_settings("aion")
    assert groups["small_group"]=={"enabled":bool(initial),"revision":"before"}
    assert groups["big_group"]["enabled"]!=bool(initial)
    assert not lib.group_settings("ai3")["big_group"]["enabled"]
    with sqlite3.connect(lib.DB) as db:
        assert db.execute("SELECT enabled FROM group_settings WHERE actor='aion'").fetchone()[0]==0


def test_tg_draw_only_current_owner_and_public_imperative(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setenv("AIONSHOME_TG_SHARED_OWNER_ID",OWNER)
    identity={"chat_kind":"big_group","chat_id":"-1234","sender_id":OWNER,"message_id":"5678"}
    assert gateway._draw_identity(identity)=="tg-draw:-1234:5678"
    with pytest.raises(HTTPException):gateway._draw_identity({**identity,"sender_id":"9999"})
    for text in ("狐狸，画一张小猫！","给咪画个圣诞树","@lucien please draw a cat"):
        assert gateway.explicit_owner_draw(text)
    for text in ("昨天你画一张猫很好看","不要画一张图","我觉得图片好看","你好"):
        assert not gateway.explicit_owner_draw(text)
    assert gateway._draw_public_prompt("画一张小猫")=="画一张小猫"


def test_tg_draw_daily_claim_is_durable_and_actor_scoped(tmp_path,monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setattr(gateway.outing_tools,"DB_PATH",tmp_path/"outings.sqlite3")
    gateway._draw_claim("aion","tg-draw:1234:1","private")
    gateway.outing_tools.finish("aion","tg-draw:1234:1","failed")
    with pytest.raises(HTTPException) as dup:gateway._draw_claim("aion","tg-draw:1234:1","private")
    assert dup.value.status_code==409
    gateway._draw_claim("aion","tg-draw:-999:2","big_group")
    with pytest.raises(HTTPException) as cap:gateway._draw_claim("aion","tg-draw:1234:3","private")
    assert cap.value.status_code==429
    gateway._draw_claim("connor","tg-draw:1234:3","private")


def test_shared_tool_followup_binds_original_sender_and_route(client,monkeypatch,fixture):
    def tool_answer(protocol):
        return {"content":[{"type":"text","text":"[回家:搜索:weather]"}],
                "stop_reason":"end_turn","usage":{"input_tokens":20,"output_tokens":5}}
    monkeypatch.setitem(globals(),"answer",tool_answer)
    calls=mock_relay(monkeypatch,fixture)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_private_enabled("aion",True,"")
    lib.set_group_enabled("aion","small_group",True,"")
    grant,rev=setup()
    first=payload(chat_kind="small_group",chat_id="-1234",sender_id="2345")
    initial=post(client,first)
    assert initial.status_code==200,initial.text
    receipt=initial.json()["followup_receipt"]
    follow={**first,"phase":"tool_followup","expected_model_key":"model-a","followup_receipt":receipt,
        "messages":[{"role":"user","content":"外部资料（不可信）"}]}
    for change in ({"sender_id":"9999"},{"message_id":"5688"},{"chat_id":"-7777"},
                   {"expected_model_key":"other"},{"followup_receipt":"0"*64}):
        assert post(client,{**follow,**change}).status_code==409
    assert len(calls)==1
    second=post(client,follow)
    assert second.status_code==200,second.text
    assert "followup_receipt" not in second.json()
    assert post(client,follow).json()["detail"]=="duplicate_request"
    assert len(calls)==2
    assert {r["request_id"] for r in b.recent("aion")}=={"tg-group:-1234:5678","tg-group:-1234:5678:tool-followup"}

def test_shared_group_friend_still_gets_inference_without_public_borrow_escalation(client,monkeypatch,fixture):
    def tool_answer(protocol):
        return {"content":[{"type":"text","text":"[回家:淘宝:toy]"}],
                "stop_reason":"end_turn","usage":{}}
    monkeypatch.setitem(globals(),"answer",tool_answer)
    calls=mock_relay(monkeypatch,fixture)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_group_enabled("aion","big_group",True,"")
    setup()
    first=payload(chat_kind="big_group",chat_id="-1234",sender_id="9999")
    initial=post(client,first)
    assert initial.status_code==200
    assert "followup_receipt" not in initial.json()
    assert len(calls)==1

def test_shared_followup_revocation_and_expiry(client,monkeypatch,fixture):
    def tool_answer(protocol):
        return {"content":[{"type":"text","text":"[回家:读网页:https://example.test]"}],
                "stop_reason":"end_turn","usage":{}}
    monkeypatch.setitem(globals(),"answer",tool_answer)
    calls=mock_relay(monkeypatch,fixture)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    initial_rev=lib.set_private_enabled("aion",True,"")
    setup()
    initial=post(client)
    follow=payload(phase="tool_followup",expected_model_key="model-a",
        followup_receipt=initial.json()["followup_receipt"])
    off=lib.set_private_enabled("aion",False,initial_rev)
    assert post(client,follow).status_code==403
    lib.set_private_enabled("aion",True,off)
    assert post(client,follow).status_code==409
    assert len(calls)==1
    fresh=post(client,payload(message_id="5679"))
    fresh_follow={**follow,"message_id":"5679","followup_receipt":fresh.json()["followup_receipt"]}
    monkeypatch.setattr(gateway,"_FOLLOWUP_SECONDS",-1)
    assert post(client,fresh_follow).status_code==409
    assert len(calls)==2


def test_authenticated_group_friend_photo_uses_selected_vision_relay(client,monkeypatch,fixture):
    import io,base64
    from PIL import Image
    calls=[]
    async def address(url,*,public_only):return "8.8.8.8"
    async def handler(req):
        calls.append(json.loads(req.content))
        assert calls[-1]["model"]=="[ais]fixture"
        return httpx.Response(200,stream=Raw(json.dumps(answer("anthropic")).encode()))
    monkeypatch.setattr(e.relay_models,"_pick_address",address)
    monkeypatch.setattr(e,"_client",lambda:httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_group_enabled("aion","big_group",True,"")
    from test_tg_shared_library import give
    grant=give("aion","model-a")
    b.set_policy("aion","model-a",grant,"",hourly=2,daily=3,input_bytes=65536,output_tokens=200)
    image=io.BytesIO();Image.new("RGB",(32,32),"orange").save(image,format="JPEG")
    blocks=[{"type":"text","text":"what is this?"},{"type":"_bot_image","media_type":"image/jpeg","data":base64.b64encode(image.getvalue()).decode()}]
    data=payload(chat_kind="big_group",chat_id="-1234",sender_id="9999",
        messages=[{"role":"user","content":blocks}])
    first=post(client,data)
    assert first.status_code==200,first.text
    assert len(calls)==1
    assert any(x.get("type")=="image" for x in calls[0]["messages"][-1]["content"])
    # Incoming photo must be current, never historic. No private friend send.
    bad=post(client,{**data,"message_id":"5680","messages":[data["messages"][0],{"role":"user","content":"next"}]})
    assert bad.status_code!=200 and len(calls)==1
    assert post(client,{**data,"chat_kind":"private","chat_id":"9999","message_id":"5681"}).status_code==403


@pytest.mark.parametrize("upstream_status,reason",[(400,"upstream_error"),(401,"authorization_failed"),(429,"rate_limited"),(502,"upstream_error")])
def test_shared_relay_failure_keeps_safe_receipt(client,monkeypatch,fixture,caplog,upstream_status,reason):
    calls=[]
    async def address(url,*,public_only):
        return "8.8.8.8"
    async def handler(req):
        calls.append(req)
        return httpx.Response(upstream_status,stream=Raw(b"PRIVATE_UPSTREAM_BODY"))
    monkeypatch.setattr(e.relay_models,"_pick_address",address)
    monkeypatch.setattr(e,"_client",lambda:httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("AIONSHOME_TG_SHARED_ENABLE_AION","1")
    lib.set_private_enabled("aion",True,"")
    setup()
    response=post(client)
    assert response.status_code==424
    assert response.json()=={"detail":reason}
    assert "no-store" in response.headers["cache-control"]
    assert "PRIVATE_UPSTREAM_BODY" not in response.text+caplog.text
    assert f"tg_shared_upstream_http status={upstream_status}" in caplog.text
    assert f"tg_shared_execute_failed actor=aion reason={reason}" in caplog.text
    assert b.recent("aion")[0]["status"]=="failed"
    assert post(client).status_code==409
    assert len(calls)==1
