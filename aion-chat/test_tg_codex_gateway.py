"""Synthetic authenticated owner/Bot route integration, no actual SDK/network."""
import pytest
from fastapi.testclient import TestClient
from routes import tg_shared_owner as owner
from routes import tg_shared_bot as bot
import tg_codex_gateway as gateway
import tg_shared_budget as budget_mod
from test_tg_shared_library import fixture
from test_tg_shared_budget import budget
from test_tg_shared_bot import client,post,headers,payload,KEY,OUTING,OWNER
from test_tg_shared_owner import headers as owner_headers
from test_tg_codex_grants import context
from test_tg_codex_execute import runtime
from test_tg_codex_transport import IO,events

API="/api/tg-shared-library"

@pytest.fixture
def wired(client,monkeypatch,tmp_path):
    client.app.include_router(owner.router)
    for k,v in {"AIONSHOME_TG_SHARED_ENABLE_CONNOR":"1",
                "AIONSHOME_TG_SHARED_KEY_CONNOR":KEY,
                "AIONSHOME_OUTING_KEY_CONNOR":OUTING}.items():
        monkeypatch.setenv(k,v)
    monkeypatch.delenv("AIONSHOME_TG_SHARED_KEY_AION",raising=False)
    monkeypatch.delenv("AIONSHOME_OUTING_KEY_AION",raising=False)
    monkeypatch.delenv("AIONSHOME_TG_CODEX_ENABLE",raising=False)
    io=IO(events())
    supervisor,marker=runtime(tmp_path,io)
    monkeypatch.setattr(gateway,"_installation",gateway.Installation(context,b"k"*32,supervisor,lambda:True))
    return client,io,marker

def view(c,actor="connor"):
    r=c.get(API,params={"actor":actor},headers=owner_headers())
    assert r.status_code==200,r.text
    return r.json()

def action(c,action,**data):
    return c.post(API,json={"action":action,"actor":"connor",**data},headers=owner_headers())

def select(c):
    m=next(x for x in view(c)["models"] if x["kind"]=="sdk")
    assert m["status"]=="not_granted"
    r=action(c,"sdk_grant",model_key=m["model_key"],revision=m["revision"],ticket=m["ticket"])
    assert r.status_code==200,r.text
    m=next(x for x in view(c)["models"] if x["kind"]=="sdk")
    assert m["status"]=="granted"
    r=action(c,"sdk_policy",model_key=m["model_key"],grant_revision=m["revision"],revision="",
             hourly=2,daily=3,input_bytes=4096)
    assert r.status_code==200,r.text
    return view(c)

def test_no_installation_no_preparation_or_dispatch(wired,monkeypatch):
    c,io,_=wired
    monkeypatch.setattr(gateway,"_installation",None)
    m=next(x for x in view(c)["models"] if x["kind"]=="sdk")
    assert m["status"]=="sdk_pending" and m["ticket"] is None
    assert action(c,"sdk_grant",model_key=m["model_key"],revision="",ticket="fixture").status_code==409
    assert not budget_mod.DB.exists() and not io.writes
    assert not view(c)["sdk_ready"]

def test_sdk_selection_explicit_enable_and_full_signed_gateway(wired,monkeypatch):
    c,io,marker=wired
    v=select(c)
    assert v["policy"]["kind"]=="sdk" and v["policy"]["output_tokens"] is None
    assert v["policy_valid"] and not v["live_execution"]
    from tg_shared_library import private_setting,set_private_enabled
    set_private_enabled("connor",True,private_setting("connor")["revision"])
    assert post(c).json()["detail"]=="sdk_disabled"
    assert not io.writes and not budget_mod.recent("connor")
    monkeypatch.setenv("AIONSHOME_TG_CODEX_ENABLE","1")
    assert view(c)["sdk_ready"]
    assert post(c,payload(chat_kind="public_group")).status_code==403
    assert post(c,payload(model_key="model-a")).status_code==400
    assert post(c,payload(sender_id="9999")).status_code==403
    r=post(c,payload(messages=[{"role":"system","content":"fixture persona"},{"role":"user","content":"hello"}]))
    assert r.status_code==200,r.text
    assert r.json()["text"]=="Hello!" and r.json()["model_key"]=="Codex-Fixture"
    assert r.json()["reported_usage"]=={"inputTokens":20,"outputTokens":3}
    assert "thread-1" not in r.text and marker.read_bytes()==b"idle\n"
    assert post(c).status_code==409
    v=view(c)
    assert v["usage"][0]["output_tokens"] is None and v["usage"][0]["reported_usage"]["inputTokens"]==20
    assert v["current_receipt"]["status"]=="completed"
    assert not any(x["kind"]=="sdk" for x in view(c,"aion")["models"])
    assert action(c,"pause",revision=v["policy"]["revision"]).status_code==200
    assert post(c,payload(message_id="5679")).json()["detail"]=="policy_disabled"

def test_owner_sdk_policy_refuses_relay_cap_or_other_actor(wired):
    c,io,_=wired
    m=next(x for x in view(c)["models"] if x["kind"]=="sdk")
    assert c.post(API,json={"actor":"ai3","action":"sdk_grant","model_key":m["model_key"],"revision":"","ticket":m["ticket"]},headers=owner_headers()).status_code==409
    assert action(c,"sdk_grant",model_key=m["model_key"],revision="",ticket=m["ticket"]).status_code==200
    m=next(x for x in view(c)["models"] if x["kind"]=="sdk")
    assert action(c,"sdk_policy",model_key=m["model_key"],grant_revision=m["revision"],revision="",hourly=2,daily=3,input_bytes=4096,output_tokens=100).status_code==400
    assert action(c,"policy",model_key=m["model_key"],grant_revision=m["revision"],revision="",hourly=2,daily=3,input_bytes=4096,output_tokens=100).status_code==409
    assert not budget_mod.DB.exists() and not io.writes

@pytest.mark.parametrize("text",["狐"*50000,"x"*130000,"\x00"*20000,'\\'*40000])
def test_sdk_http_body_fits_existing_bot_limit(text):
    import json
    result=gateway.bounded_response({"text":text,"reported_usage":{"inputTokens":10,"outputTokens":20}},"Codex-Fixture")
    raw=json.dumps({"ok":True,"model_key":"Codex-Fixture",**result},ensure_ascii=False,separators=(",",":")).encode()
    assert len(raw)<=60*1024
    assert result["truncated"] and result["text"].endswith("（回复过长，已截断）")
    assert result["reported_usage"]=={"inputTokens":10,"outputTokens":20}


def test_short_reply_and_deadline_contract():
    import tg_codex_transport as transport
    import tg_codex_runtime as runtime
    from pathlib import Path
    assert gateway.bounded_response({"text":"你好","reported_usage":None},"Codex-Fixture")=={"text":"你好","reported_usage":None,"truncated":False}
    assert transport.TIMEOUT+runtime.STOP_TIMEOUT+3<=110
    unit=(Path(__file__).parent/"ops/tg-codex-runtime/animalshome-tg-codex-runner.service").read_text()
    assert "RuntimeMaxSec=100" in unit and "TimeoutStopSec=5" in unit

def test_codex_private_status_gate_requires_owner_toggle(wired,monkeypatch):
    c,io,_=wired
    # A correctly authenticated Bot cannot execute just because Codex is prepared.
    assert post(c).status_code==403
    v=select(c)
    monkeypatch.setenv("AIONSHOME_TG_CODEX_ENABLE","1")
    assert view(c)["sdk_ready"] is True
    assert post(c).status_code==403
    from tg_shared_library import private_setting,set_private_enabled
    revision=private_setting("connor")["revision"]
    set_private_enabled("connor",True,revision)
    status=c.post("/api/outing/tg-shared-status",json={},headers=headers())
    assert status.status_code==200 and status.json()=={"ok":True,"private_enabled":True}
    assert not io.writes

def test_codex_group_uses_same_subscription_with_separate_scope(wired,monkeypatch):
    c,io,marker=wired
    select(c)
    monkeypatch.setenv("AIONSHOME_TG_CODEX_ENABLE","1")
    data=payload(chat_kind="small_group",chat_id="-9876",sender_id="4567")
    assert post(c,data).json()["detail"]=="group_disabled"
    assert action(c,"small_group_toggle",enabled=True,revision="").status_code==200
    assert not view(c)["private_enabled"] and not view(c)["big_group_enabled"]
    r=post(c,data)
    assert r.status_code==200,r.text
    assert r.json()["model_key"]=="Codex-Fixture" and marker.read_bytes()==b"idle\n"
    assert budget_mod.recent("connor")[0]["request_id"]=="tg-group:-9876:5678"
    assert post(c,data).json()["detail"]=="duplicate_request"
    assert post(c).json()["detail"]=="private_disabled"


def test_codex_current_group_friend_image_through_authenticated_shared_route(wired,monkeypatch):
    c,io,marker=wired
    select(c)
    monkeypatch.setenv("AIONSHOME_TG_CODEX_ENABLE","1")
    assert action(c,"big_group_toggle",enabled=True,revision="").status_code==200
    observed=[]
    def images(photos,wire,limit):
        observed.extend(photos)
        return ("data:image/jpeg;base64,ZmFrZQ==",)
    monkeypatch.setattr(gateway,"_image_urls",images)
    data=payload(chat_kind="big_group",chat_id="-9876",sender_id="4567",
        messages=[{"role":"user","content":[{"type":"text","text":"picture"},
            {"type":"_bot_image","media_type":"image/jpeg","data":"ZmFrZQ=="}]}])
    r=post(c,data)
    assert r.status_code==200,r.text
    assert observed==[("image/jpeg","ZmFrZQ==")]
    assert budget_mod.recent("connor")[0]["status"]=="completed"
    assert post(c,{**data,"message_id":"5680","chat_kind":"private","chat_id":"4567"}).status_code==403
