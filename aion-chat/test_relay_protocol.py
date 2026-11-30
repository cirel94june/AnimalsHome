import asyncio
import copy
import json
import time

import pytest
import ai_providers as ap
import relay_protocol as rp
import relay_models
import reply_usage
from config import normalize_custom_model_routes
from test_relay_provider_errors import FakeAsyncClient, FakeStreamResponse


def test_protocol_endpoints_and_preserved_defaults():
    for base in ("https://example.com", "https://example.com/v1", "https://example.com/v1/messages", "https://example.com/v1/chat/completions"):
        assert str(rp.protocol_url(base,"anthropic"))=="https://example.com/v1/messages"
        assert str(rp.protocol_url(base,"openai"))=="https://example.com/v1/chat/completions"
    route={"base_url":"https://example.com","api_key":"unit","models":[{"model":"claude-test","protocol":"anthropic"},{"model":"gpt-test"}]}
    route["models"][0]["protocol_verified"]={"protocol":"anthropic","mode":"vision","checked_at":int(time.time()),"fingerprint":rp.fingerprint(route["base_url"],"unit","claude-test"),"cache":{"first_write":8024,"second_read":8024}}
    normalized=normalize_custom_model_routes([route])[0]
    assert normalized["models"][0]["protocol"]=="anthropic"
    assert normalized["models"][0]["protocol_verified"]["cache"]["second_read"]==8024
    assert "protocol" not in normalized["models"][1]
    route["api_key"]="changed"
    assert "protocol_verified" not in normalize_custom_model_routes([route])[0]["models"][0]


def test_native_payload_keeps_images_roles_and_cache():
    source=[{"role":"system","content":"system"}, {"role":"user","content":[{"type":"text","text":"look","cache_control":{"type":"ephemeral","ttl":"1h"}},{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]}, {"role":"assistant","content":"answer"}, {"role":"user","content":"next"}]
    before=copy.deepcopy(source)
    out=rp.native_payload(source,"model",max_tokens=123)
    assert source==before
    assert out["system"]==[{"type":"text","text":"system"}]
    assert out["messages"][0]["content"][0]["cache_control"]["ttl"]=="1h"
    assert out["messages"][0]["content"][1]=={"type":"image","source":{"type":"base64","media_type":"image/png","data":"AAAA"}}
    assert [m["role"] for m in out["messages"]]==["user","assistant","user"]
    assert out["max_tokens"]==123 and out["stream"]


def test_native_stream_usage_and_route(monkeypatch):
    events=[{"type":"message_start","message":{"usage":{"input_tokens":19,"cache_read_input_tokens":8024,"cache_creation_input_tokens":0,"output_tokens":0}}},
            {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"private thinking"}},
            {"type":"content_block_delta","delta":{"type":"text_delta","text":"OK"}},
            {"type":"message_delta","usage":{"output_tokens":4}},{"type":"message_stop"}]
    response=FakeStreamResponse(lines=["data: "+json.dumps(e) for e in events])
    seen=[]
    class Client(FakeAsyncClient):
        def stream(self,*a,**kw):
            seen.append((a,copy.deepcopy(kw)))
            return super().stream(*a,**kw)
    monkeypatch.setattr(ap.httpx,"AsyncClient",lambda *a,**k:Client(response))
    cfg={"protocol":"anthropic","base_url":"https://example.com/v1","api_key":"test-key","model":"claude-unit","cache_marker":False}
    meta={}
    async def run():
        return [c async for c in ap.call_custom_openai([{"role":"user","content":"hi"}],cfg,meta,max_tokens=128)]
    chunks=asyncio.run(run())
    assert chunks[-1]=="OK" and meta["reasoning_content"]=="private thinking"
    assert "private thinking" not in "".join(chunks)
    assert seen[0][0]==("POST","https://example.com/v1/messages")
    assert seen[0][1]["headers"]["x-api-key"]=="test-key"
    assert seen[0][1]["json"]["max_tokens"]==128
    assert "stream_options" not in seen[0][1]["json"]
    assert len(seen)==1 and meta["prompt_tokens"]==19 and meta["completion_tokens"]==4
    reply_usage.observe(meta,True)
    receipt=reply_usage.attachments(meta)[0]
    assert receipt["input_tokens"]==8043 and receipt["cache_read_tokens"]==8024


def test_native_error_no_fallback_and_secret_redaction(monkeypatch):
    response=FakeStreamResponse(status_code=500,body=b"media failed test-key")
    seen=[]
    def client(*a,**k):
        seen.append(1)
        return FakeAsyncClient(response)
    monkeypatch.setattr(ap.httpx,"AsyncClient",client)
    meta={}
    async def run():
        return [c async for c in ap.call_custom_openai([{"role":"user","content":"hi"}],{"protocol":"anthropic","model":"claude","base_url":"https://example.com","api_key":"test-key"},meta)]
    result=asyncio.run(run())
    assert len(seen)==1 and "HTTP 500" in meta["provider_error"]
    assert "test-key" not in "".join(result)


def test_detector_uses_real_answer_and_stops_after_first_verified(monkeypatch):
    monkeypatch.setattr(rp,"_last_probe",0)
    monkeypatch.setattr(rp,"_probe_image",lambda:("AAAA",["red","blue"]))
    seen=[]
    async def request(base,key,protocol,payload):
        seen.append((protocol,payload))
        if protocol=="anthropic":
            return 200,{"content":[{"type":"text","text":"I cannot see images"}]}
        return 200,{"choices":[{"message":{"content":"Red, Blue"}}]}
    monkeypatch.setattr(rp,"_request",request)
    res=asyncio.run(rp.detect("https://example.com","unit","claude",vision=True))
    assert res["recommended"]=="openai" and len(seen)==2
    assert not res["attempts"][0]["verified"] and res["attempts"][1]["verified"]
    assert seen[0][1]["messages"][0]["content"][0]["type"]=="image"
    assert seen[1][1]["messages"][0]["content"][1]["type"]=="image_url"
    with pytest.raises(relay_models.RelayModelsError):
        asyncio.run(rp.detect("https://example.com","unit","claude",vision=True))


def test_detector_optional_cache_uses_same_prefix_and_no_private_data(monkeypatch):
    monkeypatch.setattr(rp,"_last_probe",0)
    seen=[]
    async def request(base,key,protocol,payload):
        seen.append(copy.deepcopy(payload))
        return 200,{"content":[{"type":"text","text":"OK"}],"usage":{"input_tokens":19,"cache_creation_input_tokens":8024 if len(seen)==2 else 0,"cache_read_input_tokens":8024 if len(seen)==3 else 0,"output_tokens":4}}
    monkeypatch.setattr(rp,"_request",request)
    res=asyncio.run(rp.detect("https://example.com","unit","claude",vision=False,check_cache=True))
    assert res["recommended"]=="anthropic" and len(res["cache"])==2 and len(seen)==3
    assert seen[1]==seen[2]
    assert seen[1]["messages"][0]["content"][0]["cache_control"]["ttl"]=="1h"


def test_detect_saved_route_api_is_revision_guarded_and_returns_no_raw_usage(monkeypatch):
    from routes import settings as settings
    from fastapi import HTTPException
    monkeypatch.setitem(settings.SETTINGS,"custom_model_routes",[{"id":"r","base_url":"https://example.com","api_key":"unit","models":[{"key":"unit","model":"claude-unit"}]}])
    monkeypatch.setitem(settings.SETTINGS,"custom_routes_rev",7)
    import usage_log
    monkeypatch.setattr(usage_log,"record_json",lambda *a,**k:None)
    calls=[]
    async def detect(base,key,model,**kwargs):
        calls.append((base,key,model,kwargs))
        return {"recommended":"anthropic","attempts":[{"protocol":"anthropic","verified":True,"usage":{"input_tokens":19,"cache_read_input_tokens":0,"cache_creation_input_tokens":0,"output_tokens":4,"untrusted":"do not return"}}],"cache":[],"mode":"vision","checked_at":int(time.time()),"fingerprint":rp.fingerprint(base,key,model)}
    monkeypatch.setattr(rp,"detect",detect)
    body=settings.RouteProtocolProbe(model_key="unit",routes_revision=7)
    out=asyncio.run(settings.probe_route_protocol("r",body))
    assert out["recommended"]=="anthropic" and out["attempts"][0]["input_tokens"]==19
    assert "untrusted" not in json.dumps(out)
    assert "protocol" not in settings.SETTINGS["custom_model_routes"][0]["models"][0]
    with pytest.raises(HTTPException) as stale:
        asyncio.run(settings.probe_route_protocol("r",settings.RouteProtocolProbe(model_key="unit",routes_revision=6)))
    assert stale.value.status_code==409 and len(calls)==1
