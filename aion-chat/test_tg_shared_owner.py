"""Owner panel route integration; actual signed fixture JWTs, no external calls."""
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import cf_access
import test_cf_access as cf
import tg_shared_library as lib
import tg_shared_budget as budget_mod
from routes import tg_shared_owner as owner
from test_tg_shared_library import fixture
from test_tg_shared_budget import budget

HOST=cf.HOST
URL="https://"+HOST
API="/api/tg-shared-library"


@pytest.fixture
def client(budget,monkeypatch):
    for actor in lib.ACTORS:
        monkeypatch.delenv("AIONSHOME_TG_SHARED_ENABLE_"+actor.upper(),raising=False)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_TEAM",cf.TEAM)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_AUD",cf.AUD)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_OUTING_AUD","outing-fixture")
    monkeypatch.setenv("AIONSHOME_PUBLIC_HOST",HOST)
    async def certs(issuer):
        return cf._jwks()
    monkeypatch.setattr(cf_access,"_fetch_certs",certs)
    monkeypatch.setattr(cf_access,"_CERTS",cf_access._Certs())
    app=FastAPI()
    app.include_router(owner.router)
    app.add_middleware(cf_access.CloudflareAccessMiddleware)
    return TestClient(app,base_url=URL)


def headers(**changes):
    h={"Cf-Access-Jwt-Assertion":cf.token(),"X-AH-Request":"1",
       "Origin":URL,"Sec-Fetch-Site":"same-origin"}
    h.update(changes)
    return h


def read(client,actor="aion"):
    response=client.get(API,params={"actor":actor},headers=headers())
    assert response.status_code==200,response.text
    assert response.headers["cache-control"]=="no-store"
    return response.json()


def post(client,action,**kw):
    return client.post(API,json={"action":action,"actor":"aion",**kw},headers=headers())


def row(client,key="model-a"):
    return next(x for x in read(client)["models"] if x["model_key"]==key)


def give(client):
    model=row(client)
    r=post(client,"grant",model_key=model["model_key"],revision=model["revision"],ticket=model["ticket"])
    assert r.status_code==200,r.text
    assert r.json()=={"ok":True,"live_execution":False}
    return row(client)["revision"]


def test_owner_gets_page_and_inventory_without_database_creation(client):
    page=client.get("/tg-shared-library",headers=headers())
    assert page.status_code==200
    assert "正在读取共享状态" in page.text and "支持主人私聊及已配置大小群的图文回复" in page.text
    assert 'href="/jasper-agent"' not in page.text
    assert 'id="private-switch"' in page.text and '<details id="other-models">' in page.text
    assert page.headers["cache-control"]=="no-store"
    data=read(client)
    assert data["live_execution"] is False
    assert data["server_state"]=="disabled" and data["current_receipt"] is None
    assert data["policy"] is None and data["usage"]==[]
    assert data["limits"]["hourly"]==600 and data["limits"]["daily"]==6000
    assert {m["model_key"] for m in data["models"]}=={"model-a","model-b"}
    assert "Codex-Fixture" in [m["model_key"] for m in read(client,"connor")["models"]]
    response=client.get(API,params={"actor":"aion"},headers=headers())
    for secret in ("test-key-never-expose","https://relay.invalid","signature","api_key","private-model"):
        assert secret not in response.text
    assert not lib.DB.exists() and not budget_mod.DB.exists()


def test_denies_local_bot_key_invalid_or_expired_and_cross_origin(client,monkeypatch):
    cases=[
        {},
        {"Authorization":"Bearer "+"a"*32,"X-AH-Request":"1"},
        headers(**{"Cf-Access-Jwt-Assertion":cf.token(email="",common_name="bot",aud=["outing-fixture"])}),
        headers(**{"Cf-Access-Jwt-Assertion":cf.token(email="",common_name="bot")}),
        headers(**{"Cf-Access-Jwt-Assertion":cf.token(common_name="mixed-service")}),
        headers(**{"Cf-Access-Jwt-Assertion":cf.token(email="")}),
        headers(**{"Cf-Access-Jwt-Assertion":cf.token(exp=time.time()-1)}),
        headers(**{"Cf-Access-Jwt-Assertion":cf.token(key=cf.OTHER_KEY)}),
        headers(**{"X-AH-Request":"0"}),
        headers(**{"Sec-Fetch-Site":"cross-site"}),
        headers(**{"Host":"localhost"}),
    ]
    for h in cases:
        assert client.get(API,params={"actor":"aion"},headers=h).status_code==403,h.keys()
    for origin in ("https://evil.invalid","http://"+HOST,"null",""):
        assert client.post(API,json={"action":"pause","actor":"aion","revision":""},
                           headers=headers(Origin=origin)).status_code==403
    monkeypatch.delenv("AIONSHOME_CF_ACCESS_AUD")
    assert client.get(API,params={"actor":"aion"},headers=headers()).status_code==403
    assert not lib.DB.exists() and not budget_mod.DB.exists()


def test_explicit_grant_policy_pause_revoke_and_no_generation(client):
    revision=give(client)
    assert row(client)["status"]=="granted"
    assert all(x["status"]!="granted" for x in read(client,"connor")["models"])
    policy={"model_key":"model-a","grant_revision":revision,"revision":"",
            "hourly":4,"daily":20,"input_bytes":1000,"output_tokens":200}
    r=post(client,"policy",**policy)
    assert r.status_code==200,r.text
    data=read(client)
    assert data["policy_valid"] and data["policy"]["enabled"]==1
    assert data["usage"]==[] and data["live_execution"] is False
    assert post(client,"policy",**policy).status_code==409
    p=data["policy"]["revision"]
    assert post(client,"pause",revision=p).status_code==200
    assert read(client)["policy"]["enabled"]==0
    assert post(client,"revoke",model_key="model-a",revision=revision).status_code==200
    assert not read(client)["policy_valid"]
    assert row(client)["status"]=="not_granted"
    for path in ("/api/outing/tg-shared-library","/api/outing/tg-shared-execute","/api/tg-shared-library/execute"):
        # There is no generation route in the router itself. The outer door
        # may deny /api/outing before routing, which is also safe.
        assert client.post(path,headers=headers(),json={}).status_code in (403,404)
    assert budget_mod.recent("aion")==[]


def test_malformed_and_stale_requests_never_change_state(client):
    model=row(client)
    assert post(client,"grant",model_key="model-a",revision="",ticket=model["ticket"],api_key="fixture").status_code==400
    assert post(client,["grant"],model_key="model-a").status_code==400
    assert post(client,"grant",model_key="model-a",revision="",ticket=123).status_code==400
    assert post(client,"grant",model_key="model-a",revision="",ticket="x"*300).status_code==400
    assert client.get(API,params={"actor":"ai4"},headers=headers()).status_code==400
    assert client.post(API,headers=headers(),json={"action":"pause","actor":[],"revision":""}).status_code==400
    assert client.post(API,headers=headers(),json={"action":"pause","actor":"aion","revision":"x"*9000}).status_code==413
    assert not lib.DB.exists() and not budget_mod.DB.exists()
    give(client)
    assert post(client,"grant",model_key="model-a",revision=model["revision"],ticket=model["ticket"]).status_code==409
    assert row(client)["status"]=="granted"


def test_main_registers_panel_and_market_has_link():
    root=Path(__file__).parent
    assert (root/"main.py").read_text().count("app.include_router(tg_shared_owner_router)")==1
    assert 'href="/tg-shared-library"' in (root/"static/model-market.html").read_text()

def test_owner_status_not_confused_with_actual_delivery_or_old_selection(client,monkeypatch):
    from test_tg_shared_bot import KEY,OUTING,OWNER
    for k,v in {"AIONSHOME_TG_SHARED_ENABLE_AION":"1","AIONSHOME_TG_SHARED_KEY_AION":KEY,
                "AIONSHOME_OUTING_KEY_AION":OUTING,"AIONSHOME_TG_SHARED_OWNER_ID":OWNER}.items():
        monkeypatch.setenv(k,v)
    assert read(client)["server_state"]=="ready"
    assert not read(client)["live_execution"]
    grant=give(client)
    p={"model_key":"model-a","grant_revision":grant,"revision":"",
            "hourly":4,"daily":20,"input_bytes":1000,"output_tokens":200}
    assert post(client,"policy",**p).status_code==200
    view=read(client)
    assert view["live_execution"] and view["current_receipt"] is None
    rev=view["policy"]["revision"]
    a=budget_mod.claim("aion","request-001","model-a",grant,rev,input_bytes=100,output_tokens=100)
    budget_mod.begin(a);budget_mod.finish(a,"completed")
    view=read(client)
    assert view["current_receipt"]["status"]=="completed"
    assert "request_id" not in view["current_receipt"]
    assert post(client,"policy",**{**p,"revision":rev}).status_code==200
    assert read(client)["current_receipt"] is None
    monkeypatch.setenv("AIONSHOME_TG_SHARED_KEY_CONNOR",KEY)
    view=read(client)
    assert view["server_state"]=="not_configured" and not view["live_execution"]
    assert KEY not in str(view) and OUTING not in str(view)

@pytest.mark.parametrize("actor",["connor","aion","ai3"])
def test_owner_private_toggle_is_visible_default_off_and_requires_live_policy(client,monkeypatch,actor):
    data=read(client,actor)
    assert data["private_enabled"] is False and data["private_revision"]==""
    def owner_post(action,**kw):
        return client.post(API,json={"action":action,"actor":actor,**kw},headers=headers())
    # The switch is owner-only and cannot be enabled before a valid selected policy.
    assert owner_post("private_toggle",enabled=True,revision="").status_code==409
    assert client.post(API,json={"action":"private_toggle","actor":actor,"enabled":"true","revision":""},
                       headers=headers()).status_code==400

    from test_tg_shared_bot import KEY,OUTING,OWNER
    for k,v in {"AIONSHOME_TG_SHARED_ENABLE_"+actor.upper():"1","AIONSHOME_TG_SHARED_KEY_"+actor.upper():KEY,
                "AIONSHOME_OUTING_KEY_"+actor.upper():OUTING,"AIONSHOME_TG_SHARED_OWNER_ID":OWNER}.items():
        monkeypatch.setenv(k,v)
    model=next(x for x in read(client,actor)["models"] if x["model_key"]=="model-a")
    grant=owner_post("grant",model_key=model["model_key"],revision=model["revision"],ticket=model["ticket"])
    assert grant.status_code==200,grant.text
    model=next(x for x in read(client,actor)["models"] if x["model_key"]=="model-a")
    policy={"model_key":model["model_key"],"grant_revision":model["revision"],"revision":"",
            "hourly":2,"daily":3,"input_bytes":4096,"output_tokens":200}
    assert owner_post("policy",**policy).status_code==200
    data=read(client,actor)
    assert data["live_execution"] is True
    enabled=owner_post("private_toggle",enabled=True,revision=data["private_revision"])
    assert enabled.status_code==200,enabled.text
    data=read(client,actor)
    assert data["private_enabled"] is True and data["private_revision"]
    stale=owner_post("private_toggle",enabled=False,revision="")
    assert stale.status_code==409
    disabled=owner_post("private_toggle",enabled=False,revision=data["private_revision"])
    assert disabled.status_code==200,disabled.text
    assert read(client,actor)["private_enabled"] is False

def test_group_toggle_independent_of_private_and_other_actors(client,monkeypatch):
    from test_tg_shared_bot import KEY,OUTING,OWNER
    for k,v in {"AIONSHOME_TG_SHARED_ENABLE_AION":"1","AIONSHOME_TG_SHARED_KEY_AION":KEY,
                "AIONSHOME_OUTING_KEY_AION":OUTING,"AIONSHOME_TG_SHARED_OWNER_ID":OWNER}.items():
        monkeypatch.setenv(k,v)
    data=read(client)
    assert not data["small_group_enabled"] and data["small_group_revision"]==""
    assert post(client,"small_group_toggle",enabled=True,revision="").status_code==409
    grant=give(client)
    assert post(client,"policy",model_key="model-a",grant_revision=grant,revision="",
                hourly=4,daily=20,input_bytes=4096,output_tokens=200).status_code==200
    assert post(client,"small_group_toggle",enabled=True,revision="").status_code==200
    data=read(client)
    assert data["small_group_enabled"] and not data["private_enabled"] and not data["big_group_enabled"]
    assert post(client,"group_toggle",enabled=True,revision="").status_code==400
    assert post(client,"big_group_toggle",enabled=True,revision="").status_code==200
    assert post(client,"big_group_toggle",enabled=False,revision="").status_code==409
    assert not read(client,"ai3")["big_group_enabled"]
    assert not read(client,"ai3")["small_group_enabled"]
    assert post(client,"small_group_toggle",enabled=False,revision="").status_code==409
    assert post(client,"small_group_toggle",enabled=False,revision=data["small_group_revision"]).status_code==200
    assert not read(client)["small_group_enabled"]
    assert budget_mod.recent("aion")==[]
    assert read(client)["big_group_enabled"]
