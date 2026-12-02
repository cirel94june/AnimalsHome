import asyncio
import json
import pytest
from fastapi import HTTPException, Request
import tg_group
import tg_model_control as c

@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_group, "DB_PATH", tmp_path / "tg.db")

def test_per_actor_choice_cas_and_ack():
    assert all(b["seen_at"] == 0 for b in c.list_bots())
    c.poll("aion", {"primary":["[ais]model-a"],"backup":["model-b"]}, -1)
    c.poll("connor", {"primary":["other"]}, 0)
    selected=c.select("aion","backup","model-b",0)
    assert selected["revision"]==1 and selected["applied_revision"]==-1
    assert c.poll("connor", {"primary":["other"]},0)["route"]=="default"
    assert c.poll("aion", {"backup":["model-b"]},0)=={"route":"backup","model":"model-b","revision":1}
    assert c.list_bots()[0]["applied_revision"]==-1
    c.poll("aion", {"backup":["model-b"]},1)
    assert c.list_bots()[0]["applied_revision"]==1
    c.poll("aion", {"primary":["[ais]model-a"]},1)
    assert c.list_bots()[0]["applied_revision"]==-1
    assert c.select("aion","default","",1)["revision"]==2

def test_invalid_model_and_stale_revision_cannot_mutate():
    with pytest.raises(HTTPException):
        c.select("aion","primary","x",0)
    c.poll("aion",{"primary":["m"]},0)
    for args in [("aion","primary","not-listed",0),("aion","primary","m",2),
                 ("aion","primary","m",True),("ai4","primary","m",0),
                 ("aion","home:shared","m",0),("aion","backup","m",0)]:
        with pytest.raises(HTTPException):
            c.select(*args)
    for value in [{"api_key":["secret"]},{"primary":["m\n"]},{"primary":[]},{"primary":[{}]}]:
        with pytest.raises(HTTPException):
            c.poll("aion",value,0)
    assert c.list_bots()[0]["route"]=="default"

def request(headers,body):
    payload=json.dumps(body).encode()
    async def receive():
        return {"type":"http.request","body":payload,"more_body":False}
    return Request({"type":"http","headers":[(k.encode(),v.encode()) for k,v in headers.items()]},receive)

def test_actor_key_is_authoritative(monkeypatch):
    monkeypatch.setenv("AIONSHOME_OUTING_KEY_AION","a"*32)
    body={"actor":"connor","inventory":{"primary":["m"]},"applied_revision":0}
    with pytest.raises(HTTPException) as e:
        asyncio.run(tg_group.api_bot_model_control(request({"authorization":"Bearer wrong"},body)))
    assert e.value.status_code==401
    asyncio.run(tg_group.api_bot_model_control(request({"authorization":"Bearer "+"a"*32},body)))
    assert c.list_bots()[0]["seen_at"]>0 and c.list_bots()[1]["seen_at"]==0

def test_owner_rejects_foreign_origin_and_form():
    c.poll("aion",{"primary":["m"]},0)
    body={"actor":"aion","route":"primary","model":"m","revision":0}
    for headers in [{"content-type":"text/plain"},{"content-type":"application/json","origin":"https://evil.invalid","host":"home.invalid"}]:
        with pytest.raises(HTTPException):
            asyncio.run(tg_group.api_model_control_select(request(headers,body)))
    assert c.list_bots()[0]["revision"]==0
    assert asyncio.run(tg_group.api_model_control_select(request(
        {"content-type":"application/json","origin":"https://home.invalid","host":"home.invalid"},body)))["revision"]==1
