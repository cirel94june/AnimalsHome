"""Internal full chain with synthetic protocol, real isolated SQLite/lease."""
import asyncio
import pytest
import tg_codex_execute as executor
import tg_codex_supervisor as supervision
import tg_codex_session as sessions
import tg_shared_budget as b
import tg_shared_library as lib
import tg_codex_budget as sdk
from tg_codex_lease import Lease
from test_tg_shared_library import fixture
from test_tg_shared_budget import budget
from test_tg_codex_budget import select
from test_tg_codex_grants import context
from test_tg_codex_transport import IO,events


def runtime(tmp_path,io,clean=True):
    p=tmp_path/"runtime"
    p.mkdir(mode=0o700)
    marker=p/"sdk.lease"
    marker.write_bytes(b"idle\n")
    marker.chmod(0o600)
    class Backend:
        async def start(self):
            return io
        async def stop(self):
            io.closed=True
            return clean
    return supervision.Supervisor(Backend(),Lease(p)),marker


def run(g,p,registry,supervisor,request="request-001",enabled=lambda:True):
    return asyncio.run(executor.execute("connor",request,"Codex-Fixture",g,p,
                scope="d"*64,fixed_context="fixture",messages=[{"role":"user","content":"hello"}],
                get_context=context,registry=registry,supervisor=supervisor,dispatch_allowed=enabled))


def test_full_internal_chain_and_replay(budget,tmp_path):
    g,p=select()
    io=IO(events())
    supervisor,marker=runtime(tmp_path,io)
    registry=sessions.Sessions()
    completed=run(g,p,registry,supervisor)
    assert completed.response()=={"text":"Hello!","reported_usage":{"inputTokens":20,"outputTokens":3}}
    assert "thread-1" not in repr(completed)
    assert io.closed and marker.read_bytes()==b"idle\n"
    assert sdk.recent("connor")[0]["status"]=="completed"
    assert completed.confirm_committed(registry,"Hello!")
    assert not completed.confirm_committed(registry,"Hello!")
    count=len(io.writes)
    with pytest.raises(b.Refused,match="duplicate_request"):
        run(g,p,registry,supervisor)
    assert len(io.writes)==count


def test_disabled_and_revoke_before_turn(budget,tmp_path):
    g,p=select()
    io=IO(events())
    supervisor,marker=runtime(tmp_path,io)
    registry=sessions.Sessions()
    with pytest.raises(b.Refused,match="sdk_disabled"):
        run(g,p,registry,supervisor,enabled=lambda:False)
    assert not b.recent("connor") and not io.writes
    def guard():
        if len(io.writes)>=3:
            lib.revoke("connor","Codex-Fixture",g)
            return False
        return True
    with pytest.raises(ValueError):
        run(g,p,registry,supervisor,enabled=guard)
    assert not any(x["method"]=="turn/start" for x in io.writes)
    assert sdk.recent("connor")[0]["status"]=="not_sent"
    assert marker.read_bytes()==b"idle\n"


def test_cleanup_failure_keeps_shared_ledger_occupied(budget,tmp_path):
    g,p=select()
    io=IO(events())
    supervisor,marker=runtime(tmp_path,io,clean=False)
    with pytest.raises(ValueError):
        run(g,p,sessions.Sessions(),supervisor)
    assert supervisor.poisoned and marker.read_bytes()==b"active\n"
    assert sdk.recent("connor")[0]["status"]=="running"
    with b.execution_lease("connor"):
        assert sdk.recent("connor")[0]["status"]=="running"


def test_protocol_failure_after_turn_is_uncertain_not_retried(budget,tmp_path):
    g,p=select()
    io=IO(events()[:3])
    supervisor,marker=runtime(tmp_path,io)
    registry=sessions.Sessions()
    with pytest.raises(ValueError):
        run(g,p,registry,supervisor)
    assert [x["method"] for x in io.writes].count("turn/start")==1
    assert sdk.recent("connor")[0]["status"]=="uncertain"
    assert marker.read_bytes()==b"idle\n"
    with pytest.raises(b.Refused,match="duplicate_request"):
        run(g,p,registry,supervisor)
