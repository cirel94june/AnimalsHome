"""SDK preparation grants; all account and runtime identities synthetic."""
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
import config
import tg_shared_library as lib
import tg_codex_grants as sdk
from test_tg_shared_library import fixture


def context():
    return sdk.Context("a"*64,"b"*64)


def preview(get=context):
    return next(x for x in sdk.inventory("connor",get) if x["model_key"]=="Codex-Fixture")


def give(get=context):
    p=preview(get)
    return sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],get)


def test_preview_grant_and_revoke_shared_record(fixture):
    p=preview()
    assert p["status"]=="not_granted" and p["live_execution"] is False
    assert not lib.DB.exists()
    assert sdk.inventory("ai3",lambda:pytest.fail("other actor"))==[]
    rev=give()
    auth=sdk.resolve("connor","Codex-Fixture",context)
    assert auth.revision==rev and sdk.recheck(auth,context)==auth
    p=preview()
    assert p["status"]=="granted" and p["live_execution"] is False
    assert "a"*64 not in json.dumps(p) and "b"*64 not in json.dumps(p)
    assert "a"*64 not in repr(auth) and "a"*64 not in repr(context())
    assert lib.bot_inventory("connor")==[]
    with pytest.raises(lib.Refused):lib.resolve("connor","Codex-Fixture")
    with pytest.raises(lib.Refused):lib.grant("connor","Codex-Fixture",p["revision"],p["ticket"])
    lib.revoke("connor","Codex-Fixture",rev)
    assert preview()["status"]=="not_granted"
    with pytest.raises(lib.Refused):sdk.recheck(auth,context)
    with pytest.raises(lib.Refused):
        sdk.grant("connor","Codex-Fixture",p["revision"],p["ticket"],context)


@pytest.mark.parametrize("get",[lambda:sdk.Context("c"*64,"b"*64),
                                lambda:sdk.Context("a"*64,"c"*64)])
def test_account_or_runtime_change_invalidates_grant_and_ticket(fixture,get):
    give()
    p=preview()
    auth=sdk.resolve("connor","Codex-Fixture",context)
    assert preview(get)["status"]=="identity_changed"
    with pytest.raises(lib.Refused):sdk.recheck(auth,get)
    with pytest.raises(lib.Refused):
        sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],get)
    assert give(get)!=auth.revision


def test_model_change_missing_context_and_removed_model(fixture):
    give()
    auth=sdk.resolve("connor","Codex-Fixture",context)
    config.MODELS["Codex-Fixture"]["model"]="different-model"
    assert preview()["status"]=="identity_changed"
    with pytest.raises(lib.Refused):sdk.recheck(auth,context)
    def unavailable():
        raise lib.Refused("fixture")
    p=preview(unavailable)
    assert p["status"]=="sdk_pending" and p["ticket"] is None
    with pytest.raises(lib.Refused):sdk.resolve("connor","Codex-Fixture",unavailable)
    del config.MODELS["Codex-Fixture"]
    assert sdk.inventory("connor",context)==[]
    assert lib.owner_inventory("connor")[-1]["status"]=="unavailable"
    lib.revoke("connor","Codex-Fixture",auth.revision)


def test_collision_and_wrong_actor_rejected(fixture):
    p=preview()
    with pytest.raises(lib.Refused):
        sdk.grant("aion",p["model_key"],p["revision"],p["ticket"],context)
    fixture[0]["models"].append({"key":"Codex-Fixture","model":"fixture","protocol":"openai"})
    assert preview()["ticket"] is None
    with pytest.raises(lib.Refused):
        sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],context)
    assert not lib.DB.exists()


def test_change_during_grant_transaction_refuses(fixture):
    p=preview()
    values=iter([context(),sdk.Context("c"*64,"b"*64)])
    with pytest.raises(lib.Refused):
        sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],lambda:next(values))
    assert preview()["status"]=="not_granted"


def test_concurrent_grants_only_one_wins(fixture):
    p=preview()
    lib._connect(True).close()
    def attempt(_):
        try:return sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],context)
        except lib.Refused:return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,range(2)))
    assert sum(x is not None for x in results)==1
    assert sdk.resolve("connor","Codex-Fixture",context).revision in results


def test_tickets_expire_and_restart_only_invalidates_preview(fixture,monkeypatch):
    now=[1796800000]
    monkeypatch.setattr(lib.time,"time",lambda:now[0])
    p=preview()
    now[0]+=lib.TICKET_SECONDS+1
    with pytest.raises(lib.Refused):
        sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],context)
    rev=give()
    p=preview()
    monkeypatch.setattr(lib,"_SESSION",b"x"*32)
    assert sdk.resolve("connor","Codex-Fixture",context).revision==rev
    with pytest.raises(lib.Refused):
        sdk.grant("connor",p["model_key"],p["revision"],p["ticket"],context)


@pytest.mark.parametrize("value",["", "x"*64, "a"*63, None])
def test_bad_identity_context_rejected(value):
    with pytest.raises(lib.Refused):sdk.Context(value,"b"*64)
