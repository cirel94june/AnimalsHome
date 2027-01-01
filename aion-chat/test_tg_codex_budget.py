"""Same ledger across relay/SDK, no external traffic."""
from dataclasses import replace
import pytest
import tg_shared_budget as b
import tg_shared_library as lib
import tg_codex_budget as sdk
import tg_codex_grants as grants
from test_tg_shared_budget import budget,setup,error
from test_tg_shared_library import fixture
from test_tg_codex_grants import give,context
from test_tg_codex_transport import plan
from tg_codex_transport import Result


def select(expected="",hour=3):
    rev=give()
    policy=sdk.set_policy("connor","Codex-Fixture",rev,expected,hourly=hour,daily=hour+1,
                          input_bytes=1000,get_context=context)
    return rev,policy


def claim(lease,g,p,id="request-001"):
    return sdk.claim("connor",id,"Codex-Fixture",g,p,input_bytes=500,lease=lease,get_context=context)


def test_switch_shared_dedupe_and_limits(budget):
    g,p=setup("connor",hour=3,day=4)
    a=b.claim("connor","request-001","model-a",g,p,input_bytes=500,output_tokens=100)
    b.begin(a)
    b.finish(a,"completed")
    g,p=select(p,hour=3)
    assert b.policy("connor")["output_tokens"]==0
    with b.execution_lease("connor") as lease:
        error("duplicate_request",claim,lease,g,p)
        a=claim(lease,g,p,"request-002")
        sdk.check(a,lease,context)
        assert b.recent("connor")[0]["status"]=="reserved"
        sdk.check(a,lease,context,transition=True)
        error("already_started",sdk.check,a,lease,context,transition=True)
        r=Result("reply","thread-1",{"inputTokens":20,"outputTokens":3})
        assert sdk.finish(a,lease,"completed",plan=plan(),result=r)
        assert not sdk.finish(a,lease,"completed",plan=plan(),result=r)
    assert sdk.recent("connor")[0]["reported_usage"]=={"inputTokens":20,"outputTokens":3}
    assert sdk.recent("connor")[0]["output_token_cap"] is None
    g,p=setup("connor",hour=2,day=3,expected=p)
    error("rate_limit",b.claim,"connor","request-003","model-a",g,p,input_bytes=500,output_tokens=100)
    budget[0]+=86401
    error("duplicate_request",b.claim,"connor","request-002","model-a",g,p,input_bytes=500,output_tokens=100)


def test_sdk_crash_not_reclaimed_by_relay_recovery(budget):
    g,p=select()
    with b.execution_lease("connor") as lease:
        a=claim(lease,g,p)
        sdk.check(a,lease,context,transition=True)
    with b.execution_lease("connor") as lease:
        assert b.recent("connor")[0]["status"]=="running"
        error("actor_busy",claim,lease,g,p,"request-002")
        error("duplicate_request",claim,lease,g,p)
        error("execution_kind_mismatch",b.finish,a,"completed")
    g,p=setup("connor",expected=p)
    with b.execution_lease("connor") as lease:
        error("actor_busy",b.claim,"connor","request-003","model-a",g,p,
              input_bytes=500,output_tokens=100,lease=lease)


def test_revoke_after_reservation_and_missing_usage(budget):
    g,p=select()
    with b.execution_lease("connor") as lease:
        a=claim(lease,g,p)
        lib.revoke("connor","Codex-Fixture",g)
        error("grant_missing_or_changed",sdk.check,a,lease,context,transition=True)
        assert sdk.finish(a,lease,"not_sent")
    assert sdk.recent("connor")[0]["reported_usage"] is None
    g,p=select(p)
    with b.execution_lease("connor") as lease:
        a=claim(lease,g,p,"request-002")
        sdk.check(a,lease,context,transition=True)
        assert sdk.finish(a,lease,"completed",plan=plan(),result=Result("reply","thread-1",None))
    assert sdk.recent("connor")[0]["reported_usage"] is None


def test_wrong_adapter_stale_policy_and_lease(budget):
    g,p=select()
    with b.execution_lease("connor") as lease:
        a=claim(lease,g,p)
        error("execution_kind_mismatch",b.begin,a)
        p2=b.pause("connor",p)
        error("policy_disabled",sdk.check,a,lease,context,transition=True)
        sdk.finish(a,lease,"not_sent")
    error("lease_unavailable",sdk.check,a,lease,context)
    assert sdk.recent("ai3")==[]


def test_read_only_default_and_no_output_cap_on_relay(budget):
    assert sdk.recent("connor")==[] and not b.DB.exists()
    g=lib.grant("connor","model-a","",next(x for x in lib.owner_inventory("connor") if x["model_key"]=="model-a")["ticket"])
    error("invalid_limit",b.set_policy,"connor","model-a",g,"",hourly=2,daily=3,input_bytes=1000,output_tokens=0)
    assert not b.DB.exists()

def test_agy_shared_explicit_grant_scope_and_usage(budget,monkeypatch):
    import config, asyncio, jasper_agent_client as native, tg_shared_execute as executor
    config.SETTINGS[native.HOME_MODEL_KEY]="native-fixture"
    preview=grants.inventory("ai3",lambda:None)[0]
    assert preview["subscription"]=="AGY"
    key=preview["model_key"]
    with pytest.raises(lib.Refused):grants.grant("aion",key,"",preview["ticket"],lambda:None)
    rev=grants.grant("ai3",key,"",preview["ticket"],lambda:None)
    policy=sdk.set_policy("ai3",key,rev,"",hourly=5,daily=10,input_bytes=10000,get_context=lambda:None)
    calls=[]
    async def fake(op,**kwargs):
        assert op=="tg_shared" and kwargs["shared_owner"] is False and kwargs["shared_model"]=="native-fixture"
        assert kwargs["dispatch_allowed"]()
        calls.append(kwargs["text"])
        return {"ok":True,"text":"reply","usage":{"inputTokens":2,"outputTokens":3,"cachedReadTokens":1,"cachedWriteTokens":0,"totalTokens":6}}
    monkeypatch.setattr(native,"request",fake)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_OWNER_ID","12")
    data={"sender_id":"13","messages":[{"role":"user","content":"group test"}]}
    async def run():return await executor.execute_agy("ai3","request-xyz",b.policy("ai3"),data,dispatch_allowed=lambda:True)
    assert asyncio.run(run())["text"]=="reply"
    assert sdk.recent("ai3")[0]["reported_usage"]["cachedReadTokens"]==1
    assert b.recent("ai3")[0]["status"]=="completed"
    with pytest.raises(b.Refused):asyncio.run(run())
    assert len(calls)==1
    config.SETTINGS[native.HOME_MODEL_KEY]="changed"
    with pytest.raises(lib.Refused):grants.resolve("ai3",key,lambda:None)

def test_agy_group_friend_current_image(budget,monkeypatch):
    import config,asyncio,jasper_agent_client as native,tg_shared_execute as executor
    from PIL import Image
    import base64,io
    config.SETTINGS[native.HOME_MODEL_KEY]="native-fixture"
    preview=grants.inventory("ai3",lambda:None)[0];key=preview["model_key"]
    rev=grants.grant("ai3",key,"",preview["ticket"],lambda:None)
    sdk.set_policy("ai3",key,rev,"",hourly=5,daily=10,input_bytes=100000,get_context=lambda:None)
    async def fake(op,**kwargs):
        assert kwargs["dispatch_allowed"]()
        assert kwargs["shared_owner"] is False
        assert kwargs["images"][0]["mimeType"]=="image/jpeg"
        return {"ok":True,"text":"长"*50000}
    monkeypatch.setattr(native,"request",fake)
    monkeypatch.setenv("AIONSHOME_TG_SHARED_OWNER_ID","12")
    buf=io.BytesIO();Image.new("RGB",(40,40)).save(buf,format="PNG")
    data={"sender_id":"13","chat_kind":"big_group","messages":[{"role":"user","content":[
        {"type":"text","text":"picture"},{"type":"_bot_image","media_type":"image/png","data":base64.b64encode(buf.getvalue()).decode()}]}]}
    r=asyncio.run(executor.execute_agy("ai3","request-abc",b.policy("ai3"),data,dispatch_allowed=lambda:True))
    assert r["truncated"] and r["text"].endswith("已截断）")
    assert sdk.recent("ai3")[0]["reported_usage"] is None
    data["chat_kind"]="private"
    with pytest.raises(ValueError):
        asyncio.run(executor.execute_agy("ai3","request-def",b.policy("ai3"),data,dispatch_allowed=lambda:True))

def test_agy_key_collision_closed(budget):
    import config,jasper_agent_client as native
    config.SETTINGS[native.HOME_MODEL_KEY]="native-fixture"
    assert grants.agy_key("ai3")=="AGY · native-fixture"
    config.MODELS["AGY · native-fixture"]={"provider":"custom_openai","model":"native-fixture"}
    assert grants.agy_key("ai3") is None
    assert grants.inventory("ai3",lambda:None)==[]
