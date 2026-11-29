import asyncio
import json

import pytest
from fastapi import HTTPException, Request

import tg_group


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_group, "DB_PATH", tmp_path / "tg.db")


def test_model_selection_persists_and_only_matching_bot_gets_it():
    assert len(tg_group.model_control_list()) == 3
    assert tg_group.model_control_poll("aion", {"primary":["model-a"],"backup":["model-b"]}, -1)["route"] == "default"
    tg_group.model_control_poll("connor", {"primary":["other"]}, 0)
    chosen = tg_group.model_control_set("aion", "backup", "provider/model-new", 0)
    assert chosen["revision"] == 1 and chosen["applied_revision"] == -1
    assert tg_group.model_control_poll("connor", {"primary":["other"]}, 0) == {"route":"default","model":"","revision":0}
    assert tg_group.model_control_poll("aion", {"primary":["model-a"],"backup":["model-b"]}, 0) == {
        "route":"backup","model":"provider/model-new","revision":1}
    assert tg_group.model_control_list()[0]["applied_revision"] == -1
    tg_group.model_control_poll("aion", {"backup":["model-b"]}, 1)
    assert tg_group.model_control_list()[0]["applied_revision"] == 1
    assert tg_group.model_control_set("aion","backup","provider/model-new",1)["revision"] == 1
    reset = tg_group.model_control_set("aion","default","",1)
    assert reset["revision"] == 2 and reset["applied_revision"] == -1
    assert tg_group.model_control_poll("aion", {"primary":["model-a"]}, 1)["route"] == "default"


def test_invalid_unconnected_and_stale_requests_do_not_change_selection():
    with pytest.raises(HTTPException) as e:
        tg_group.model_control_set("aion", "primary", "model-a", 0)
    assert e.value.status_code == 409
    tg_group.model_control_poll("aion", {"primary":["model-a"]}, 0)
    for actor, route, model, rev in [
        ("aion","backup","model-b",0), ("aion","primary","bad\nmodel",0),
        ("ai4","primary","model-a",0), ("aion","primary","model-a",True),
        ("aion","primary","model-a",2), ("aion","primary",[],0),
    ]:
        with pytest.raises(HTTPException):
            tg_group.model_control_set(actor, route, model, rev)
    assert tg_group.model_control_list()[0]["route"] == "default"
    with pytest.raises(HTTPException):
        tg_group.model_control_poll("aion", {"primary":["a"],"url":["secret"]}, 0)
    assert tg_group.model_control_list()[0]["inventory"] == {"primary":["model-a"]}


def test_bot_poll_auth_uses_existing_actor_key(monkeypatch):
    def request(auth, body):
        payload=json.dumps(body).encode()
        async def receive():
            return {"type":"http.request","body":payload,"more_body":False}
        return Request({"type":"http","headers":[(b"authorization",auth.encode()),(b"content-type",b"application/json")]}, receive)
    monkeypatch.setenv("AIONSHOME_OUTING_KEY_AION", "a"*32)
    body={"inventory":{"primary":["model-a"]},"applied_revision":0,"actor":"connor"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(tg_group.api_bot_model_control(request("Bearer wrong",body)))
    assert e.value.status_code == 401
    asyncio.run(tg_group.api_bot_model_control(request("Bearer "+"a"*32,body)))
    rows=tg_group.model_control_list()
    assert rows[0]["seen_at"]>0 and rows[1]["seen_at"]==0


def test_shared_routes_hide_secrets_and_exclude_private_routes(monkeypatch):
    from config import SETTINGS
    monkeypatch.setitem(SETTINGS,"custom_model_routes",[
        {"id":"shared","name":"Shared","base_url":"https://relay.invalid/v1","api_key":"secret","models":[{"model":"m"}]},
        {"id":"seat_connor","name":"Private","base_url":"https://private.invalid","api_key":"private","models":["private"]},
    ])
    assert tg_group.shared_relay_catalog()==[{"id":"shared","name":"Shared","models":["m"]}]
    tg_group.model_control_poll("aion", {"primary":["m"]},0)
    row=tg_group.model_control_set("aion","home:shared","new-model",0)
    assert row["route"]=="home:shared"
    assert tg_group.model_control_poll("aion",{"primary":["m"]},1)["model"]=="new-model"
    with pytest.raises(HTTPException):
        tg_group.model_control_set("aion","home:seat_connor","private",1)


def test_completion_only_for_assigned_actor_model_and_revision(monkeypatch):
    from config import SETTINGS
    import tg_relay
    monkeypatch.setitem(SETTINGS,"custom_model_routes",[
        {"id":"shared","name":"Shared","base_url":"https://relay.invalid/v1","api_key":"secret","models":["m"]},
    ])
    monkeypatch.setenv("AIONSHOME_OUTING_KEY_AION","a"*32)
    monkeypatch.setenv("AIONSHOME_OUTING_KEY_CONNOR","c"*32)
    tg_group.model_control_poll("aion",{},-1)
    tg_group.model_control_set("aion","home:shared","m",0)
    calls=[]
    async def complete(actor,route,model,messages,max_tokens):
        calls.append((actor,route["id"],model))
        return {"choices":[]}
    monkeypatch.setattr(tg_relay,"complete",complete)
    def req(key,body):
        raw=json.dumps(body).encode()
        async def receive(): return {"type":"http.request","body":raw,"more_body":False}
        return Request({"type":"http","headers":[(b"authorization",("Bearer "+key).encode())]},receive)
    body={"revision":1,"model":"m","messages":[{"role":"user","content":"hi"}],"max_tokens":10}
    for key,data in [("c"*32,body),("a"*32,{**body,"model":"other"}),("a"*32,{**body,"revision":0})]:
        with pytest.raises(HTTPException):
            asyncio.run(tg_group.api_bot_model_completion(req(key,data)))
    assert calls==[]
    asyncio.run(tg_group.api_bot_model_completion(req("a"*32,body)))
    assert calls==[("aion","shared","m")]


def test_relay_validates_and_counts_without_live_call(monkeypatch):
    import tg_relay
    route={"id":"r","cache_marker":False}
    records=[]
    async def upstream(route,payload):
        assert payload["stream"] is False
        assert payload["model"]=="m"
        return {"choices":[{"message":{"content":"ok","reasoning_content":"h"},"finish_reason":"stop"}],
                "usage":{"prompt_tokens":4,"completion_tokens":2},"unexpected":"secret"}
    monkeypatch.setattr(tg_relay,"upstream",upstream)
    monkeypatch.setattr(tg_relay.usage_log,"record_json",lambda *a,**k:records.append((a,k)))
    monkeypatch.setattr(tg_relay,"_recent",{})
    result=asyncio.run(tg_relay.complete("aion",route,"m",[{"role":"user","content":"hi"}],10))
    assert result["choices"][0]["message"]["content"]=="ok" and "unexpected" not in result
    assert records[0][1]["route"]=="r"
    assert records[0][0][1]=="tg_outing"
    with pytest.raises(HTTPException):
        tg_relay.clean_messages([{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.invalid/a"}}]}])
    assert tg_relay.clean_messages([{"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,YQ=="}}]}])
    with pytest.raises(HTTPException):
        asyncio.run(tg_relay.complete("aion",route,"m",[{"role":"user","content":"hi"}],99999))
