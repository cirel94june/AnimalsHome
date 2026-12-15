"""Synthetic owner grants and exact route binding; no upstream requests."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import config
import tg_shared_library as lib


def route(route_id="shared-a", key="model-a", model="[ais]fixture", base="https://relay.invalid/v1", secret="test-key-never-expose", protocol="anthropic"):
    return {"id":route_id,"name":"Fixture group","base_url":base,"api_key":secret,
            "models":[{"key":key,"model":model,"protocol":protocol}]}


def runtime(r):
    m=r["models"][0]
    return {"provider":config.CUSTOM_OPENAI_PROVIDER,"model":m["model"],
            "route_id":r["id"],"route_name":r["name"],"base_url":r["base_url"],
            "api_key":r["api_key"],"protocol":m["protocol"],"vision":True,
            "cache_marker":True,"cache_ttl":"1h"}


@pytest.fixture
def fixture(tmp_path,monkeypatch):
    a=route()
    b=route("shared-b","model-b",base="https://other.invalid/v1")
    private=route("seat_connor","private-model")
    sdk={"provider":"codex_cli","model":"gpt-fixture","vision":True}
    monkeypatch.setattr(config,"SETTINGS",{"custom_model_routes":[a,b],"seat_model_routes":[private]})
    monkeypatch.setattr(config,"MODELS",{"model-a":runtime(a),"model-b":runtime(b),
                                        "private-model":runtime(private),"Codex-Fixture":sdk})
    monkeypatch.setattr(lib,"DB",tmp_path/"shared.db")
    # Discovery, defaults and runtime usage are not part of this grant path.
    def forbidden(*args,**kwargs):
        raise AssertionError("must not resolve defaults or run discovery")
    monkeypatch.setattr(config,"model_usable",forbidden)
    monkeypatch.setattr(config,"resolve_model_key",forbidden)
    return a,b,private


def item(actor,key):
    return next(x for x in lib.owner_inventory(actor) if x["model_key"]==key)


def give(actor,key):
    row=item(actor,key)
    return lib.grant(actor,key,row["revision"],row["ticket"])


def test_inventory_is_read_only_scoped_and_contains_no_credentials(fixture):
    a=lib.owner_inventory("aion")
    b=lib.owner_inventory("connor")
    assert {x["model_key"] for x in a}=={"model-a","model-b"}
    assert {x["model_key"] for x in b}=={"model-a","model-b","Codex-Fixture"}
    assert item("connor","Codex-Fixture")["status"]=="sdk_pending"
    assert item("connor","Codex-Fixture")["ticket"] is None
    data=json.dumps([a,b])
    for secret in ("test-key-never-expose","https://relay.invalid","https://other.invalid","private-model","api_key","signature","salt"):
        assert secret not in data
    assert lib.bot_inventory("aion")==[]
    assert not lib.DB.exists()
    for actor,key in (("aion","Codex-Fixture"),("connor","Codex-Fixture"),("connor","private-model"),("ai4","model-a")):
        with pytest.raises(lib.Refused):
            lib.grant(actor,key,"","")
    assert not lib.DB.exists()


def test_explicit_actor_model_grant_no_cross_actor_or_alias_fallback(fixture):
    preview=item("aion","model-a")
    for actor,key in (("connor","model-a"),("aion","model-b"),("aion","[ais]fixture")):
        with pytest.raises(lib.Refused):
            lib.grant(actor,key,preview["revision"],preview["ticket"])
    rev=lib.grant("aion","model-a",preview["revision"],preview["ticket"])
    assert item("aion","model-a")["status"]=="granted"
    assert item("connor","model-a")["status"]=="not_granted"
    assert lib.bot_inventory("aion")==[{"model_key":"model-a","model":"[ais]fixture","kind":"relay","revision":rev}]
    assert lib.bot_inventory("connor")==[]
    auth=lib.resolve("aion","model-a")
    assert auth.snapshot["api_key"]=="test-key-never-expose"
    assert "test-key-never-expose" not in repr(auth)
    assert lib.recheck(auth)==auth
    for actor,key in (("aion","model-b"),("connor","model-a"),("aion","[ais]fixture")):
        with pytest.raises(lib.Refused):
            lib.resolve(actor,key)


@pytest.mark.parametrize("field,value",[
    ("api_key","different-key"),("base_url","https://new.invalid/v1"),
    ("protocol","openai"),("cache_ttl","5m"),("model","new-model"),
])
def test_changed_runtime_identity_invalidates_preview_and_existing_grant(fixture,field,value):
    before=item("aion","model-a")
    give("aion","model-a")
    old=lib.resolve("aion","model-a")
    a=fixture[0]
    cfg=config.MODELS["model-a"]
    cfg[field]=value
    if field in ("api_key","base_url","cache_ttl"):
        a[field]=value
    elif field in ("protocol","model"):
        a["models"][0][field]=value
    assert lib.bot_inventory("aion")==[]
    assert item("aion","model-a")["status"]=="identity_changed"
    with pytest.raises(lib.Refused):
        lib.recheck(old)
    with pytest.raises(lib.Refused):
        lib.grant("aion","model-a",before["revision"],before["ticket"])
    assert give("aion","model-a")!=old.revision
    with pytest.raises(lib.Refused):
        lib.recheck(old)


def test_revocation_removes_authority_and_prevents_replay_even_when_model_deleted(fixture):
    old=give("ai3","model-a")
    preview=item("ai3","model-a")
    auth=lib.resolve("ai3","model-a")
    del config.MODELS["model-a"]
    assert item("ai3","model-a")["status"]=="unavailable"
    with pytest.raises(lib.Refused):
        lib.recheck(auth)
    rev=lib.revoke("ai3","model-a",old)
    assert rev!=old
    config.MODELS["model-a"]=runtime(fixture[0])
    assert item("ai3","model-a")["status"]=="not_granted"
    with pytest.raises(lib.Refused):
        lib.grant("ai3","model-a",preview["revision"],preview["ticket"])
    with pytest.raises(lib.Refused):
        lib.resolve("ai3","model-a")


def test_revision_compare_and_set_concurrent_grants(fixture):
    preview=item("aion","model-a")
    # Precreate only isolated schema to separate SQLite bootstrap from CAS.
    conn=lib._connect(True)
    conn.close()
    def attempt(_):
        try:
            return lib.grant("aion","model-a",preview["revision"],preview["ticket"])
        except lib.Refused:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,range(2)))
    assert sum(x is not None for x in results)==1
    assert lib.resolve("aion","model-a").revision in results


def test_expired_ticket_and_restart_does_not_invalidate_persisted_grant(fixture,monkeypatch):
    now=[1796360000]
    monkeypatch.setattr(lib.time,"time",lambda:now[0])
    preview=item("aion","model-a")
    now[0]+=lib.TICKET_SECONDS+1
    with pytest.raises(lib.Refused):
        lib.grant("aion","model-a",preview["revision"],preview["ticket"])
    rev=give("aion","model-a")
    ticket=item("aion","model-a")
    monkeypatch.setattr(lib,"_SESSION",b"x"*32)
    assert lib.resolve("aion","model-a").revision==rev
    with pytest.raises(lib.Refused):
        lib.grant("aion","model-a",ticket["revision"],ticket["ticket"])


@pytest.mark.parametrize("kind",["same_route_id","same_model_key","same_key_in_one_route","seat_collision","missing_id","runtime_mismatch","empty_key","http","url_credentials","nonstandard_port"])
def test_ambiguous_or_ineligible_routes_never_receive_tickets(fixture,kind):
    a,b,private=fixture
    if kind=="same_route_id":
        config.SETTINGS["custom_model_routes"].append(route("shared-a","new-key"))
    elif kind=="same_model_key":
        config.SETTINGS["custom_model_routes"].append(route("new-route","model-a"))
    elif kind=="same_key_in_one_route":
        a["models"].append(dict(a["models"][0]))
    elif kind=="seat_collision":
        private["models"][0]["key"]="model-a"
    elif kind=="missing_id":
        a.pop("id")
    elif kind=="runtime_mismatch":
        config.MODELS["model-a"]["api_key"]="mismatch"
    elif kind=="empty_key":
        a["api_key"]=""
        config.MODELS["model-a"]["api_key"]=""
    else:
        address={"http":"http://relay.invalid","url_credentials":"https://user:pass@relay.invalid",
                 "nonstandard_port":"https://relay.invalid:8443"}[kind]
        a["base_url"]=address
        config.MODELS["model-a"]["base_url"]=address
    assert not any(x["model_key"]=="model-a" for x in lib.owner_inventory("aion"))
    with pytest.raises(lib.Refused):
        lib.resolve("aion","model-a")
    assert not lib.DB.exists()

def test_private_switch_defaults_off_and_uses_revision_cas(fixture):
    assert lib.private_setting("connor")=={"enabled":False,"revision":""}
    assert lib.private_setting("aion")=={"enabled":False,"revision":""}
    with pytest.raises(lib.Refused):
        lib.set_private_enabled("ai4",True,"")
    rev=lib.set_private_enabled("connor",True,"")
    assert lib.private_setting("connor")=={"enabled":True,"revision":rev}
    with pytest.raises(lib.Refused):
        lib.set_private_enabled("connor",False,"")
    off=lib.set_private_enabled("connor",False,rev)
    assert off!=rev and lib.private_setting("connor")=={"enabled":False,"revision":off}
