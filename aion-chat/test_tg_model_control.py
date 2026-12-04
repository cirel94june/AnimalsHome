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
    for headers in [{"content-type":"text/plain","x-ah-request":"1"},
                    {"content-type":"application/json"},
                    {"content-type":"application/json","x-ah-request":"1","sec-fetch-site":"cross-site"},
                    {"content-type":"application/json","x-ah-request":"1","origin":"https://evil.invalid","host":"home.invalid"}]:
        with pytest.raises(HTTPException):
            asyncio.run(tg_group.api_model_control_select(request(headers,body)))
    assert c.list_bots()[0]["revision"]==0
    assert asyncio.run(tg_group.api_model_control_select(request(
        {"content-type":"application/json","x-ah-request":"1","sec-fetch-site":"same-origin","origin":"https://home.invalid","host":"home.invalid"},body)))["revision"]==1

def test_removed_selected_model_never_changes_selection_or_acknowledges():
    c.poll("ai3", {"primary":["m1","m2"],"backup":["m3"]}, -1)
    c.select("ai3","primary","m1",0)
    c.poll("ai3",{"primary":["m1","m2"],"backup":["m3"]},1)
    assert c.list_bots()[2]["applied_revision"]==1
    result=c.poll("ai3",{"primary":["m2"],"backup":["m3"]},1)
    assert result=={"route":"primary","model":"m1","revision":1}
    row=c.list_bots()[2]
    assert row["applied_revision"]==-1
    with pytest.raises(HTTPException):
        c.select("ai3","primary","m1",1)
    assert c.list_bots()[2]["model"]=="m1"
    assert c.select("ai3","backup","m3",1)["revision"]==2

def test_owner_and_service_cloudflare_doors_are_distinct(monkeypatch):
    # Reuse actual signed JWT fixtures and production middleware from the
    # access tests, not a bypassing test transport.
    import test_cf_access as cf
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_TEAM",cf.TEAM)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_AUD",cf.AUD)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_OUTING_AUD",cf.OUTING_AUD)
    monkeypatch.setenv("AIONSHOME_PUBLIC_HOST",cf.HOST)
    async def fetch(issuer):
        return cf._jwks()
    monkeypatch.setattr(cf.cf_access,"_fetch_certs",fetch)
    monkeypatch.setattr(cf.cf_access,"_CERTS",cf.cf_access._Certs())
    owner_path="/api/tg-group/model-control"
    service_path="/api/outing/tg-group/model-control"
    for path,jwt,allowed in ((owner_path,cf.token(),True),
                              (owner_path,cf.service_token(),False),
                              (service_path,cf.token(),False),
                              (service_path,cf.service_token(),True)):
        calls,sent=cf._run(cf._outing_scope(path,host=cf.HOST,cf_access_jwt_assertion=jwt))
        assert (calls==[path]) is allowed,(path,sent)
