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
