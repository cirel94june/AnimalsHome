"""Admission accounting, concurrency and replay tests, never real inference."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json

import pytest

import tg_shared_budget as b
import tg_shared_library as lib
from test_tg_shared_library import fixture, give


@pytest.fixture
def budget(fixture,tmp_path,monkeypatch):
    monkeypatch.setattr(b,"DB",tmp_path/"budget.db")
    now=[1796360000]
    monkeypatch.setattr(b.time,"time",lambda:now[0])
    return now


def setup(actor="aion",key="model-a",*,hour=2,day=3,expected=""):
    grant=give(actor,key)
    rev=b.set_policy(actor,key,grant,expected,hourly=hour,daily=day,input_bytes=1000,output_tokens=200)
    return grant,rev


def claim(grant,rev,request="request-001",actor="aion",key="model-a",size=500,tokens=100):
    return b.claim(actor,request,key,grant,rev,input_bytes=size,output_tokens=tokens)


def error(code,fn,*args,**kwargs):
    with pytest.raises(b.Refused) as exc:
        fn(*args,**kwargs)
    assert exc.value.code==code


def test_read_only_default_deny_and_grant_alone_not_enough(budget):
    assert b.policy("aion") is None
    assert b.recent("aion")==[]
    assert not b.DB.exists()
    grant=give("aion","model-a")
    error("policy_disabled",claim,grant,"a"*32)
    assert not b.DB.exists()


def test_single_attempt_no_refund_replay_or_secret_in_receipts(budget):
    grant,rev=setup()
    ticket=claim(grant,rev)
    assert b.recent("aion")[0]["status"]=="reserved"
    assert b.begin(ticket)==lib.resolve("aion","model-a")
    error("already_started",b.begin,ticket)
    error("actor_busy",claim,grant,rev,"request-002")
    error("duplicate_request",claim,grant,rev)
    error("invalid_admission",b.finish,replace(ticket,handle="wrong"),"completed")
    assert b.finish(ticket,"failed")
    assert not b.finish(ticket,"completed")
    error("duplicate_request",claim,grant,rev)
    second=claim(grant,rev,"request-002")
    assert b.finish(second,"not_sent")
    error("rate_limit",claim,grant,rev,"request-003")
    assert b.recent("connor")==[]
    view=repr(ticket)+json.dumps(b.recent("aion"))+json.dumps(b.policy("aion"))
    for secret in ("test-key-never-expose","https://relay.invalid",ticket.handle,"signature","snapshot"):
        assert secret not in view


@pytest.mark.parametrize("size,tokens,code",[(1001,100,"request_limit"),(500,201,"request_limit"),(True,100,"invalid_limit"),(500,False,"invalid_limit"),(b.MAX_INPUT_BYTES+1,100,"invalid_limit"),(500,0,"invalid_limit")])
def test_request_bounds(budget,size,tokens,code):
    grant,rev=setup()
    error(code,claim,grant,rev,size=size,tokens=tokens)
    assert b.recent("aion")==[]


def test_policy_validation_and_cas(budget):
    grant=give("aion","model-a")
    for hour,day in ((True,3),(0,3),(4,3),(1,b.MAX_DAY+1),(b.MAX_HOUR+1,b.MAX_DAY)):
        error("invalid_limit",b.set_policy,"aion","model-a",grant,"",hourly=hour,daily=day,input_bytes=1000,output_tokens=200)
    assert not b.DB.exists()
    rev=b.set_policy("aion","model-a",grant,"",hourly=2,daily=3,input_bytes=1000,output_tokens=200)
    error("policy_changed",b.set_policy,"aion","model-a",grant,"",hourly=2,daily=3,input_bytes=1000,output_tokens=200)
    error("policy_changed",b.pause,"aion","")
    changed=b.pause("aion",rev)
    assert changed!=rev and b.policy("aion")["enabled"]==0
    error("policy_disabled",claim,grant,rev)


def test_switch_counts_previous_attempts_and_stale_policy_cannot_dispatch(budget):
    grant,rev=setup()
    a=claim(grant,rev)
    b.begin(a)
    b.finish(a,"completed")
    pending=claim(grant,rev,"request-002")
    grant2,rev2=setup(key="model-b",expected=rev)
    error("policy_changed",b.begin,pending)
    b.finish(pending,"not_sent")
    error("policy_changed",claim,grant,rev,"request-003")
    error("rate_limit",claim,grant2,rev2,"request-003",key="model-b")
    budget[0]+=3601
    a=claim(grant2,rev2,"request-003",key="model-b")
    b.begin(a)
    b.finish(a,"timeout")
    error("rate_limit",claim,grant2,rev2,"request-004",key="model-b")
    budget[0]+=86401
    error("duplicate_request",claim,grant2,rev2,"request-001",key="model-b")


def test_revoke_after_reservation_and_restart_no_unsafe_reclaim(budget,monkeypatch):
    grant,rev=setup()
    a=claim(grant,rev)
    lib.revoke("aion","model-a",grant)
    error("grant_missing_or_changed",b.begin,a)
    b.finish(a,"not_sent")
    grant2,rev2=setup(expected=rev)
    pending=claim(grant2,rev2,"request-002")
    b.begin(pending)
    budget[0]+=2*86400
    # Fresh SQLite connections represent the restart path. A stale running
    # record cannot be expired by elapsed time or a changed policy.
    error("duplicate_request",claim,grant2,rev2,"request-002")
    error("actor_busy",claim,grant2,rev2,"request-003")
    assert b.recent("aion")[0]["status"]=="running"
    b.finish(pending,"cancelled")


def test_actor_isolation_and_global_cap(budget,monkeypatch):
    monkeypatch.setattr(b,"GLOBAL_RUNNING",2)
    a,ra=setup("aion")
    c,rc=setup("connor")
    j,rj=setup("ai3")
    error("grant_missing_or_changed",claim,a,ra,actor="connor")
    one=claim(a,ra)
    two=claim(c,rc,actor="connor")
    error("global_busy",claim,j,rj,actor="ai3")
    b.finish(one,"not_sent")
    three=claim(j,rj,actor="ai3")
    assert b.begin(three).actor=="ai3"
    assert b.recent("connor")[0]["status"]=="reserved"
    b.finish(two,"not_sent")
    b.finish(three,"completed")


def test_concurrent_claim_and_begin_at_most_once(budget):
    grant,rev=setup()
    def attempt(_):
        try:return claim(grant,rev)
        except b.Refused as e:return e.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,range(2)))
    assert results.count("duplicate_request")==1
    admission=next(x for x in results if isinstance(x,b.Admission))
    def start(_):
        try:return b.begin(admission)
        except b.Refused as e:return e.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        starts=list(pool.map(start,range(2)))
    assert starts.count("already_started")==1
    assert b.finish(admission,"completed")


def test_ledger_cap_fails_closed_instead_of_forgetting_old_ids(budget,monkeypatch):
    grant,rev=setup()
    a=claim(grant,rev)
    b.finish(a,"not_sent")
    monkeypatch.setattr(b,"MAX_RECORDS",1)
    budget[0]+=86401
    error("ledger_full",claim,grant,rev,"request-002")
    error("duplicate_request",claim,grant,rev)

def leased_claim(lease,grant,rev,request="request-001",actor="aion"):
    return b.claim(actor,request,"model-a",grant,rev,input_bytes=500,output_tokens=100,lease=lease)


@pytest.mark.parametrize("started,terminal",[(False,"not_sent"),(True,"uncertain")])
def test_stranded_slot_recovers_only_after_real_lock_release(budget,started,terminal):
    grant,rev=setup(hour=2,day=3)
    with b.execution_lease("aion") as lease:
        old=leased_claim(lease,grant,rev)
        if started:
            b.begin(old)
        budget[0]+=7200
        with pytest.raises(b.Refused,match="actor_busy"):
            with b.execution_lease("aion"):
                pytest.fail("live lock was stolen")
        assert b.recent("aion")[0]["status"]==("running" if started else "reserved")
    with b.execution_lease("aion") as lease:
        assert b.recent("aion")[0]["status"]==terminal
        assert not b.finish(old,"failed")
        error("duplicate_request",leased_claim,lease,grant,rev)
        # Within the original hour the recovered request still counts.
        budget[0]-=7200
        second=leased_claim(lease,grant,rev,"request-002")
        b.finish(second,"not_sent")
        error("rate_limit",leased_claim,lease,grant,rev,"request-003")
    assert len(b.recent("aion"))==2


def test_legacy_and_replaced_lock_records_fail_closed(budget):
    grant,rev=setup()
    old=claim(grant,rev)
    b.begin(old)
    with b.execution_lease("aion") as lease:
        error("actor_busy",leased_claim,lease,grant,rev,"request-002")
    b.finish(old,"failed")
    with b.execution_lease("aion") as lease:
        pending=leased_claim(lease,grant,rev,"request-002")
        b.begin(pending)
    # A recreated inode/marker is not evidence that the old executor stopped.
    path=b._lease_path("aion")
    path.unlink()
    with b.execution_lease("aion") as lease:
        assert b.recent("aion")[0]["status"]=="running"
        error("actor_busy",leased_claim,lease,grant,rev,"request-003")
    b.finish(pending,"failed")


def test_lease_isolation_invalid_actor_and_symlink(budget,tmp_path):
    grant,rev=setup()
    with b.execution_lease("aion") as lease:
        with b.execution_lease("connor"):
            error("lease_unavailable",leased_claim,lease,grant,rev,actor="connor")
    error("lease_unavailable",leased_claim,lease,grant,rev)
    path=b._lease_path("ai3")
    target=tmp_path/"other"
    target.write_text("unchanged")
    path.symlink_to(target)
    with pytest.raises(b.Refused,match="lease_unavailable"):
        with b.execution_lease("ai3"):
            pytest.fail("symlink accepted")
    assert target.read_text()=="unchanged"


def test_actual_worker_death_releases_lock_without_replay(budget):
    import multiprocessing as mp
    import os
    grant,rev=setup()
    ctx=mp.get_context("fork")
    reader,writer=ctx.Pipe(duplex=False)
    proceed=ctx.Event()
    def worker():
        with b.execution_lease("aion") as lease:
            admission=leased_claim(lease,grant,rev)
            b.begin(admission)
            writer.send("running")
            proceed.wait(10)
            os._exit(17)
    proc=ctx.Process(target=worker)
    proc.start()
    writer.close()
    try:
        assert reader.poll(5) and reader.recv()=="running"
        with pytest.raises(b.Refused,match="actor_busy"):
            with b.execution_lease("aion"):
                pytest.fail("worker still alive")
        proceed.set()
        proc.join(5)
        assert proc.exitcode==17
        with b.execution_lease("aion") as lease:
            assert b.recent("aion")[0]["status"]=="uncertain"
            error("duplicate_request",leased_claim,lease,grant,rev)
            next_call=leased_claim(lease,grant,rev,"request-002")
            b.finish(next_call,"not_sent")
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(5)
        reader.close()
