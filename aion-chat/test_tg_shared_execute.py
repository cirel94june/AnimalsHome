"""Synthetic transport tests. HTTPX MockTransport; no actual upstream calls."""
import asyncio
import json

import httpx
import pytest

import config
import relay_models
import tg_shared_budget as b
import tg_shared_execute as e
import tg_shared_library as lib
from test_tg_shared_library import fixture
from test_tg_shared_budget import budget, setup, error

MESSAGES=[{"role":"system","content":"fixed fixture"},
          {"role":"user","content":"Hello"}]


class Raw(httpx.AsyncByteStream):
    def __init__(self,body):
        self.body=body
        self.closed=False
    async def __aiter__(self):
        yield self.body
    async def aclose(self):
        self.closed=True


def answer(protocol):
    if protocol=="anthropic":
        return {"content":[{"type":"thinking","thinking":"private thought fixture"},
                           {"type":"text","text":"Reply"}],
                "stop_reason":"end_turn","usage":{"input_tokens":20,"output_tokens":5,
                                                 "cache_read_input_tokens":3}}
    return {"choices":[{"message":{"content":"Reply","reasoning_content":"private thought fixture"},
                        "finish_reason":"stop"}],
            "usage":{"prompt_tokens":20,"completion_tokens":5,"total_tokens":25,
                     "prompt_tokens_details":{"cached_tokens":3}}}


def mock_upstream(monkeypatch,handler):
    calls=[]
    async def wrapped(request):
        calls.append(request)
        return await handler(request)
    monkeypatch.setattr(e,"_client",lambda:httpx.AsyncClient(
        transport=httpx.MockTransport(wrapped),follow_redirects=False,trust_env=False))
    async def address(url,*,public_only=False):
        assert public_only is True
        assert url.host=="relay.invalid"
        return "8.8.8.8"
    monkeypatch.setattr(relay_models,"_pick_address",address)
    return calls


def run(grant,rev,request="request-001",messages=None,tokens=100):
    return asyncio.run(e.execute("aion",request,"model-a",grant,rev,
                               MESSAGES if messages is None else messages,output_tokens=tokens))


@pytest.mark.parametrize("protocol",["openai","anthropic"])
def test_fixed_protocol_one_request_pinned_tls_and_visible_only(fixture,budget,monkeypatch,protocol):
    fixture[0]["models"][0]["protocol"]=protocol
    config.MODELS["model-a"]["protocol"]=protocol
    grant,rev=setup()
    stream=Raw(json.dumps(answer(protocol)).encode())
    async def handler(req):
        assert req.method=="POST"
        assert req.url.host=="8.8.8.8"
        assert req.url.path==("/v1/messages" if protocol=="anthropic" else "/v1/chat/completions")
        assert req.headers["Host"]=="relay.invalid"
        assert req.extensions["sni_hostname"]=="relay.invalid"
        assert req.headers["Accept-Encoding"]=="identity"
        body=json.loads(req.content)
        assert body["model"]=="[ais]fixture" and body["max_tokens"]==100 and body["stream"] is False
        assert "tools" not in body
        assert "test-key-never-expose" not in req.content.decode()
        if protocol=="anthropic":
            assert req.headers["x-api-key"]=="test-key-never-expose"
            assert "authorization" not in req.headers
            assert body["system"]==[{"type":"text","text":"fixed fixture"}]
        else:
            assert req.headers["Authorization"]=="Bearer test-key-never-expose"
            assert "x-api-key" not in req.headers
            assert body["messages"]==MESSAGES
        return httpx.Response(200,stream=stream)
    calls=mock_upstream(monkeypatch,handler)
    result=run(grant,rev)
    assert result["text"]=="Reply" and result["truncated"] is False
    assert "private thought fixture" not in repr(result)
    assert result["reported_usage"]["cache_read_input_tokens" if protocol=="anthropic" else "cached_tokens"]==3
    assert len(calls)==1 and stream.closed
    assert b.recent("aion")[0]["status"]=="completed"
    assert b.recent("aion")[0]["input_bytes"]==len(calls[0].content)
    error("duplicate_request",run,grant,rev)
    assert len(calls)==1


@pytest.mark.parametrize("status,code",[(302,"redirect_refused"),(401,"authorization_failed"),
    (402,"payment_required"),(404,"model_or_endpoint_missing"),(429,"rate_limited"),(503,"upstream_error")])
def test_failure_never_redirects_retries_or_exposes_error_body(budget,monkeypatch,status,code):
    grant,rev=setup()
    stream=Raw(b"raw error with test-key-never-expose")
    async def handler(req):
        return httpx.Response(status,headers={"Location":"https://other.invalid"},stream=stream)
    calls=mock_upstream(monkeypatch,handler)
    with pytest.raises(e.ExecutionError) as exc:run(grant,rev)
    assert exc.value.code==code
    assert len(calls)==1 and stream.closed
    assert b.recent("aion")[0]["status"]=="failed"
    error("duplicate_request",run,grant,rev)
    assert len(calls)==1


@pytest.mark.parametrize("content,headers,code",[
    (b"x",{"Content-Encoding":"gzip"},"unsupported_encoding"),
    (b"x",{"Content-Length":str(e.MAX_REPLY_BYTES+1)},"response_too_large"),
    (b"x"*(e.MAX_REPLY_BYTES+1),{},"response_too_large"),
    (b"not-json",{},"invalid_response"),
    (b'{"content":[{"type":"tool_use","id":"fixture"}],"stop_reason":"tool_use"}',{},"unsupported_response")])
def test_bounded_untrusted_response(budget,monkeypatch,content,headers,code):
    grant,rev=setup()
    stream=Raw(content)
    async def handler(req):
        return httpx.Response(200,headers=headers,stream=stream)
    calls=mock_upstream(monkeypatch,handler)
    with pytest.raises(e.ExecutionError) as exc:run(grant,rev)
    assert exc.value.code==code
    assert len(calls)==1 and stream.closed
    assert b.recent("aion")[0]["status"]=="failed"


def test_revoke_during_dns_resolution_refuses_before_sending(budget,monkeypatch):
    grant,rev=setup()
    async def handler(req):
        pytest.fail("must not send")
    calls=mock_upstream(monkeypatch,handler)
    async def address(url,*,public_only):
        lib.revoke("aion","model-a",grant)
        return "8.8.8.8"
    monkeypatch.setattr(relay_models,"_pick_address",address)
    error("grant_missing_or_changed",run,grant,rev)
    assert calls==[]
    assert b.recent("aion")[0]["status"]=="not_sent"


def test_private_dns_refused_by_actual_existing_guard(budget,monkeypatch):
    grant,rev=setup()
    async def resolve(host,port):
        return ["8.8.8.8","127.0.0.1"]
    monkeypatch.setattr(relay_models,"_resolve",resolve)
    monkeypatch.setenv("AIONSHOME_RELAY_ALLOW","relay.invalid:443")
    def client():
        pytest.fail("must not construct client for private DNS")
    monkeypatch.setattr(e,"_client",client)
    with pytest.raises(e.ExecutionError) as exc:run(grant,rev)
    assert exc.value.code=="address_refused"
    assert b.recent("aion")[0]["status"]=="not_sent"


def test_no_grant_or_policy_and_invalid_payload_never_reach_transport(budget,monkeypatch):
    async def handler(req):
        pytest.fail("must not send")
    calls=mock_upstream(monkeypatch,handler)
    error("grant_missing_or_changed",run,"a"*32,"b"*32)
    grant,rev=setup()
    for messages,code in [
        ([{"role":"user","content":[{"type":"image_url"}]}],"text_only"),
        ([{"role":"tool","content":"fixture"}],"text_only"),
        ([{"role":"user","content":"x","tools":[]}],"text_only"),
        ([{"role":"assistant","content":"fixture"}],"invalid_messages"),
        ([{"role":"user","content":"x"*(b.MAX_INPUT_BYTES+1)}],"input_too_large")]:
        with pytest.raises(e.ExecutionError) as exc:run(grant,rev,messages=messages)
        assert exc.value.code==code
    error("request_limit",run,grant,rev,tokens=201)
    error("request_limit",run,grant,rev,messages=[{"role":"user","content":"x"*1000}])
    assert calls==[] and b.recent("aion")==[]


def test_transport_error_and_timeout_are_not_retried(budget,monkeypatch):
    grant,rev=setup()
    async def handler(req):
        raise httpx.ReadError("contains secret",request=req)
    calls=mock_upstream(monkeypatch,handler)
    with pytest.raises(e.ExecutionError) as exc:run(grant,rev)
    assert exc.value.code=="transport_error" and len(calls)==1
    assert b.recent("aion")[0]["status"]=="failed"
    async def slow(req):
        await asyncio.sleep(10)
    calls=mock_upstream(monkeypatch,slow)
    monkeypatch.setattr(e,"TOTAL_SECONDS",0.05)
    with pytest.raises(e.ExecutionError) as exc:run(grant,rev,request="request-002")
    assert exc.value.code=="timeout" and len(calls)==1
    assert b.recent("aion")[0]["status"]=="timeout"


def test_cancellation_releases_only_after_transport_stops(budget,monkeypatch):
    grant,rev=setup()
    async def scenario():
        entered=asyncio.Event()
        stopped=asyncio.Event()
        async def handler(req):
            entered.set()
            try:
                await asyncio.sleep(10)
            finally:
                stopped.set()
        calls=mock_upstream(monkeypatch,handler)
        task=asyncio.create_task(e.execute("aion","request-001","model-a",grant,rev,MESSAGES,output_tokens=100))
        await asyncio.wait_for(entered.wait(),timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set() and len(calls)==1
        assert b.recent("aion")[0]["status"]=="cancelled"
    asyncio.run(scenario())

def test_receipt_write_failure_recovers_uncertain_without_retry(budget,monkeypatch):
    import sqlite3
    grant,rev=setup()
    async def handler(req):
        return httpx.Response(200,stream=Raw(json.dumps(answer("anthropic")).encode()))
    calls=mock_upstream(monkeypatch,handler)
    finish=b.finish
    def fail(*args):
        raise sqlite3.OperationalError("synthetic receipt failure")
    monkeypatch.setattr(b,"finish",fail)
    with pytest.raises(sqlite3.OperationalError):
        run(grant,rev)
    assert b.recent("aion")[0]["status"]=="running"
    monkeypatch.setattr(b,"finish",finish)
    error("duplicate_request",run,grant,rev)
    assert len(calls)==1
    assert b.recent("aion")[0]["status"]=="uncertain"
    assert run(grant,rev,request="request-002")["text"]=="Reply"
    assert len(calls)==2
