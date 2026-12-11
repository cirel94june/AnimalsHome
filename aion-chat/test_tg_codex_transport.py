"""Strict protocol checks with synthetic stdio; never starts a real process."""
import asyncio
from contextlib import asynccontextmanager
import json

import pytest

import tg_codex_session as s
import tg_codex_transport as t

def plan():
    return s.Sessions().begin(actor="connor",chat_kind="private",scope="a"*64,
        account_binding="b"*64,model="gpt-fixture",route_revision="rev",
        fixed_context="fixture",messages=[{"role":"user","content":"hello"}])

def notice(method,**params):
    return {"method":method,"params":{"threadId":"thread-1","turnId":"turn-1",**params}}

def events():
    return [{"id":1,"result":{}},{"id":2,"result":{"thread":{"id":"thread-1","ephemeral":True},"model":"gpt-fixture","modelProvider":"openai","approvalPolicy":"never","sandbox":{"type":"readOnly","networkAccess":False}}},
            {"id":3,"result":{"turn":{"id":"turn-1"}}},
            notice("item/agentMessage/delta",itemId="message-1",delta="Hello"),
            notice("item/completed",item={"id":"message-1","type":"agentMessage","text":"Hello!"}),
            notice("thread/tokenUsage/updated",tokenUsage={"total":{"inputTokens":20,"outputTokens":3}}),
            notice("turn/completed",turn={"id":"turn-1","status":"completed"})]

class IO:
    def __init__(self,rows):
        self.rows=list(rows);self.writes=[];self.closed=False
        self.stdin=self.stdout=self
    def write(self,raw):
        self.writes.append(json.loads(raw))
    async def drain(self):
        pass
    async def readline(self):
        if not self.rows:return b""
        value=self.rows.pop(0)
        if isinstance(value,bytes):return value
        return json.dumps(value).encode()+b"\n"
    @asynccontextmanager
    async def process(self):
        try:yield self
        finally:self.closed=True

def run(io,guard=lambda:True,p=None,check=lambda:True):
    return asyncio.run(t.execute(p or plan(),model="gpt-fixture",cwd="/isolated",
        isolated_process=io.process,check_runtime=check,authorize_turn=guard))

def test_exactly_one_turn_visible_text_and_usage():
    io=IO(events());calls=[]
    def guard():
        calls.append(len(io.writes));return True
    result=run(io,guard)
    assert result.text=="Hello!" and result.thread_id=="thread-1"
    assert result.thread_total=={"inputTokens":20,"outputTokens":3}
    assert [x["method"] for x in io.writes]==["initialize","initialized","thread/start","turn/start"]
    assert calls==[3] and io.closed
    assert io.writes[2]["params"]["sandbox"]=="read-only"
    assert io.writes[2]["params"]["approvalPolicy"]=="never"
    assert "Hello!" not in repr(result)

def test_admission_denial_never_sends_turn():
    io=IO(events())
    with pytest.raises(t.Refused,match="admission_refused"):run(io,lambda:False)
    assert io.closed and not any(x["method"]=="turn/start" for x in io.writes)

@pytest.mark.parametrize("event,code",[
    ({"id":99,"method":"item/commandExecution/requestApproval","params":{}},"server_request_refused"),
    (notice("item/agentMessage/delta",threadId="other",itemId="message-1",delta="private"),"event_scope_mismatch"),
    (notice("item/agentMessage/delta",turnId="other",itemId="message-1",delta="private"),"event_scope_mismatch"),
    (notice("item/started",item={"id":"tool-1","type":"commandExecution"}),"tool_or_unknown_item"),
    (notice("item/started",item={"id":"tool-1","type":"mcpToolCall"}),"tool_or_unknown_item"),
    (notice("turn/completed",turn={"id":"other","status":"completed"}),"turn_failed"),
    (notice("turn/completed",turn={"id":"turn-1","status":"completed"}),"empty_reply"),
    (notice("thread/tokenUsage/updated",tokenUsage={"total":{"inputTokens":True,"outputTokens":3}}),"invalid_usage"),
    (notice("unknown"),"unexpected_event"),
    (b"not-json","invalid_response"),
])
def test_failure_never_retries_or_replies_to_server_requests(event,code):
    io=IO(events()[:3]+[event])
    with pytest.raises(t.Refused,match=code):run(io)
    assert io.closed
    assert [x["method"] for x in io.writes].count("turn/start")==1
    assert len(io.writes)==4

def test_output_limit_and_resume_mismatch():
    io=IO(events()[:3]+[notice("item/agentMessage/delta",itemId="message-1",delta="x"*(t.MAX_REPLY_BYTES+1))])
    with pytest.raises(t.Refused,match="reply_too_large"):run(io)
    assert io.closed
    from dataclasses import replace
    io=IO(events())
    with pytest.raises(t.Refused,match="thread_mismatch"):run(io,p=replace(plan(),resume_thread_id="wrong-thread"))
    assert [x["method"] for x in io.writes]==["initialize","initialized","thread/resume"]

def test_cancellation_and_timeout_cleanup(monkeypatch):
    async def scenario(cancel):
        io=IO(events()[:3]);entered=asyncio.Event()
        async def read():
            if io.rows:return await IO.readline(io)
            entered.set()
            await asyncio.sleep(10)
        io.readline=read
        task=asyncio.create_task(t.execute(plan(),model="gpt-fixture",cwd="/isolated",
            isolated_process=io.process,check_runtime=lambda:True,authorize_turn=lambda:True))
        await asyncio.wait_for(entered.wait(),1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
        else:
            with pytest.raises(t.Refused,match="timeout"):await task
        assert io.closed
        assert [x["method"] for x in io.writes].count("turn/start")==1
    asyncio.run(scenario(True))
    monkeypatch.setattr(t,"TIMEOUT",0.05)
    asyncio.run(scenario(False))

def test_plan_model_cannot_be_substituted_and_nested_completion_supported():
    io=IO(events())
    with pytest.raises(t.Refused,match="model_mismatch"):
        asyncio.run(t.execute(plan(),model="other-model",cwd="/isolated",
            isolated_process=io.process,check_runtime=lambda:True,authorize_turn=lambda:True))
    assert io.writes==[]
    rows=events()
    del rows[-1]["params"]["turnId"]
    assert run(IO(rows)).text=="Hello!"
    rows[-1]["params"]["turn"]["id"]="other"
    with pytest.raises(t.Refused,match="turn_failed"):
        run(IO(rows))

def test_runtime_denial_before_setup_and_revocation_before_thread():
    io=IO(events())
    with pytest.raises(t.Refused,match="runtime_admission_refused"):
        run(io,check=lambda:False)
    assert not io.writes and not io.closed
    io=IO(events())
    verdicts=iter([True,False])
    with pytest.raises(t.Refused,match="runtime_admission_refused"):
        run(io,check=lambda:next(verdicts))
    assert io.closed
    assert [x["method"] for x in io.writes]==["initialize","initialized"]

def test_supervised_transport_cleans_before_return(tmp_path):
    from tg_codex_supervisor import Supervisor
    from tg_codex_lease import Lease
    profile=tmp_path/"profile"
    profile.mkdir(mode=0o700)
    marker=profile/"sdk.lease"
    marker.write_bytes(b"idle\n")
    marker.chmod(0o600)
    io=IO(events())
    class Backend:
        async def start(self):
            return io
        async def stop(self):
            io.closed=True
            return True
    async def scenario():
        supervisor=Supervisor(Backend(),Lease(profile))
        result=await t.execute(plan(),model="gpt-fixture",cwd="/isolated",
            isolated_process=lambda:supervisor.process(lambda:True),
            check_runtime=lambda:True,authorize_turn=lambda:True)
        assert result.text=="Hello!" and io.closed
        assert marker.read_bytes()==b"idle\n"
    asyncio.run(scenario())

def test_real_cli_setup_notices_and_early_bound_turn_events():
    rows=events()
    rows[1:1]=[
        {"method":"configWarning","params":{"summary":"Codex could not find bubblewrap on PATH. It uses bundled bubblewrap."}},
        {"method":"remoteControl/status/changed","params":{"status":"disabled"}},
    ]
    index=next(i for i,x in enumerate(rows) if x.get("id")==2)
    rows.insert(index,{"method":"thread/started","params":{"thread":{"id":"thread-1"}}})
    index=next(i for i,x in enumerate(rows) if x.get("id")==3)
    rows[index:index]=[notice("turn/started",turn={"id":"turn-1"}),notice("item/started",item={"id":"message-1","type":"agentMessage"})]
    io=IO(rows)
    assert run(io).text=="Hello!"
    assert io.writes[2]["params"]["ephemeral"] is True

@pytest.mark.parametrize("notice_row",[
    {"method":"remoteControl/status/changed","params":{"status":"connected"}},
    {"method":"configWarning","params":{"summary":"unexpected warning"}},
])
def test_unexpected_real_cli_setup_metadata_refuses_before_turn(notice_row):
    io=IO(events()[:1]+[notice_row]+events()[1:])
    with pytest.raises(t.Refused):
        run(io)
    assert not any(x["method"]=="turn/start" for x in io.writes)

@pytest.mark.parametrize("key,value",[
    ("model","another-model"),("modelProvider","other"),("approvalPolicy","on-request"),
    ("sandbox",{"type":"readOnly","networkAccess":True}),
    ("thread",{"id":"thread-1","ephemeral":False}),
])
def test_actual_thread_configuration_must_match(key,value):
    rows=events()
    rows[1]["result"][key]=value
    io=IO(rows)
    with pytest.raises(t.Refused):
        run(io)
    assert not any(x["method"]=="turn/start" for x in io.writes)
