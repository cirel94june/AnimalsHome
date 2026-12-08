"""AISay account onboarding tests use only synthetic receipts; no actual accounts."""
import asyncio
import json
from unittest.mock import AsyncMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import aisay_accounts as aa
import mcp_outings as mo
import mcp_policy
import cf_access
from routes import mcp_tools
from test_mcp_outings import env  # noqa:F401

GUEST=aa.GUEST_URL
NEW=GUEST+"?token=synthetic_new_token"
SECRET="SYNTHETIC_PHRASE"
INVITE="SYNTHETIC_INVITE"
RECOVERY="SYNTHETIC_RECOVERY"
OK={"ok":True,"account":{"id":"new-id","name":"新鸟","display_name":"新鸟","type":"ai"},"owner":{"id":"owner-id","display_name":"主人","type":"human"}}
NOT={"error":"not_logged_in","hint":"请登录"}


@pytest.fixture
def account(env,monkeypatch):
    mo.save_tool({"name":"旧小克AISay","url":GUEST,"actors":["aion"],"autonomy":False,"can_write":False,"allow_unknown":False,"description":"旧说明"})
    mo.save_tool({"name":"旧狗蛋AISay","url":GUEST,"actors":["ai3"]})
    monkeypatch.setattr(aa,"_locks",{})
    monkeypatch.setattr(aa,"_status",{})
    monkeypatch.setattr(aa,"_mutation_lock",asyncio.Lock())
    monkeypatch.setattr(aa,"_managing",set())
    monkeypatch.setattr(aa,"_actor_valid",lambda actor:actor in ("aion","ai3","connor"))
    calls=[]
    async def call(server,cmd,args):
        calls.append((server["name"],cmd,dict(args)))
        if cmd=="account.whoami":
            return (OK,False) if server["url"]==NEW else (NOT,True)
        return {"ok":True,"auto_login_url":NEW,"recovery_key":RECOVERY,"display_text":"保存回执"},False
    monkeypatch.setattr(aa,"_call",call)
    return calls


def form(**extra):
    return {"username":"新鸟","secret_phrase":SECRET,"invite_code":INVITE,"animal":"a-bird","species":"夜鹭","confirm":True,**extra}


def test_read_only_identity_and_cache(account):
    before=mo._cfg()
    d=asyncio.run(aa.check("aion"))
    assert d=={"state":"not_logged_in","connected":True}
    assert aa.cached_status("aion")==d
    assert mo._cfg()==before
    assert account==[("旧小克AISay","account.whoami",{})]
    assert asyncio.run(aa.check("connor"))["state"]=="missing"


def test_register_uses_guest_and_preserves_flags_and_other_actor(account):
    before=mo._server("旧狗蛋AISay")
    result=asyncio.run(aa.authorize("aion","register",form()))
    assert result["ok"] and result["identity"]["id"]=="new-id"
    assert result["receipt"]["recovery_key"]==RECOVERY
    assert account[1]==("AISay开户","account.register",{"name":"新鸟","secret_phrase":SECRET,"invite_code":INVITE,"animal":"a-bird","species":"夜鹭"})
    saved=mo._server("旧小克AISay")
    assert saved["url"]==NEW and saved["actors"]==["aion"]
    assert saved["autonomy"] is False and saved["can_write"] is False and saved["allow_unknown"] is False
    assert saved["description"]=="旧说明"
    assert mo._server("旧狗蛋AISay")==before
    raw=json.dumps(mo._cfg())
    assert all(s not in raw for s in (SECRET,INVITE,RECOVERY,"保存回执"))
    assert aa.cached_status("aion")["state"]=="logged_in"


def test_login_uses_own_new_name_without_invite(account):
    result=asyncio.run(aa.authorize("connor","login",form()))
    assert result["ok"] and mo._server("AISay-connor")["url"]==NEW
    assert mo._server("AISay-connor")["can_write"] is False
    assert account[0]==("AISay开户","account.login",{"name":"新鸟","secret_phrase":SECRET})


@pytest.mark.parametrize("url",["http://aisay.top/chatroom/mcp?token=x","https://aisay.top.evil.invalid/chatroom/mcp?token=x","https://evil@aisay.top/chatroom/mcp?token=x","https://aisay.top/chatroom/mcp","https://aisay.top/chatroom/mcp/../bad?token=x","https://aisay.top/chatroom/mcp/%2e%2e?token=x","https://aisay.top/elsewhere?token=x"])
def test_bad_returned_urls_are_never_connected_or_saved(account,monkeypatch,url):
    old=mo._cfg()
    original=aa._call
    async def call(s,c,a):
        if c=="account.register":
            return {"ok":True,"auto_login_url":url},False
        return await original(s,c,a)
    monkeypatch.setattr(aa,"_call",call)
    r=asyncio.run(aa.authorize("aion","register",form()))
    assert not r["ok"] and mo._cfg()==old
    assert len(account)==1


def test_active_old_account_not_overwritten(account,monkeypatch):
    monkeypatch.setattr(aa,"_call",AsyncMock(return_value=(OK,False)))
    with pytest.raises(aa.AccountError,match="旧账号"):
        asyncio.run(aa.authorize("aion","register",form()))
    assert aa._call.await_count==1 and mo._server("旧小克AISay")["url"]==GUEST


def test_unverified_new_account_preserves_original_and_receipt(account,monkeypatch):
    original=aa._call
    async def call(s,c,a):
        if s["url"]==NEW:return NOT,True
        return await original(s,c,a)
    monkeypatch.setattr(aa,"_call",call)
    r=asyncio.run(aa.authorize("aion","register",form()))
    assert not r["ok"] and r["receipt"]["recovery_key"]==RECOVERY
    assert mo._server("旧小克AISay")["url"]==GUEST


def test_same_identity_cannot_attach_to_two_actors(account):
    assert asyncio.run(aa.authorize("aion","register",form()))["ok"]
    d=asyncio.run(aa.authorize("ai3","login",form()))
    assert not d["ok"] and mo._server("旧狗蛋AISay")["url"]==GUEST


def test_no_repeat_on_unknown_outcome(account,monkeypatch):
    original=aa._call
    count=[]
    async def call(s,c,a):
        if c=="account.register":
            count.append(c);raise TimeoutError(SECRET)
        return await original(s,c,a)
    monkeypatch.setattr(aa,"_call",call)
    with pytest.raises(aa.AccountError,match="请勿重复注册") as e:
        asyncio.run(aa.authorize("aion","register",form()))
    assert len(count)==1 and SECRET not in str(e.value)


def test_model_policy_still_blocks_account_mutations():
    srv={"url":GUEST}
    for cmd in ("account.register","account.login","account.bind_owner","account.recover_finish"):
        assert mcp_policy.classify(srv,"cli",{"command":cmd,"args":{}})==mcp_policy.BAN


def test_scoped_secret_redaction(account):
    import logging
    with aa._protect(SECRET,INVITE,NEW):
        rec=logging.getLogRecordFactory()("mock",20,"x",1,"%s %s %s",(SECRET,INVITE,NEW),None)
        assert all(x not in rec.getMessage() for x in (SECRET,INVITE,NEW))
    assert not mo._extra_log_secrets.get()


def test_owner_route_requires_verified_human_claims(account,monkeypatch):
    app=FastAPI();app.include_router(mcp_tools.router)
    monkeypatch.setattr(cf_access,"settings",lambda:{"host":"owner.invalid","aud":"test","issuer":"https://issuer.invalid"})
    verify=AsyncMock(return_value={"email":"owner@example.invalid"})
    monkeypatch.setattr(cf_access,"verify_claims",verify)
    client=TestClient(app,base_url="https://owner.invalid")
    path="/api/mcp-accounts/aisay/aion/register"
    headers={"origin":"https://owner.invalid","x-animalshome-account":"owner-action","cf-access-jwt-assertion":"synthetic"}
    assert client.post(path,json=form()).status_code==403
    assert client.post(path,json=form(),headers={**headers,"origin":"https://evil.invalid"}).status_code==403
    verify.return_value={"common_name":"bot"}
    assert client.post(path,json=form(),headers=headers).status_code==403
    assert account==[]
    verify.return_value={"email":"owner@example.invalid"}
    r=client.post(path,json=form(),headers=headers)
    assert r.status_code==200 and r.json()["ok"] and r.headers["cache-control"]=="no-store"
    d=client.post("/api/mcp-accounts/aisay/aion/check",json={},headers=headers)
    assert d.json()["state"]=="logged_in"
    assert RECOVERY not in d.text and SECRET not in d.text and NEW not in d.text


def test_invalid_form_not_echoed(account,monkeypatch):
    with pytest.raises(aa.AccountError) as e:
        asyncio.run(aa.authorize("aion","register",form(secret_phrase=SECRET*100)))
    assert SECRET not in str(e.value) and not account



def test_full_identity_shows_only_safe_owner_fields(account,monkeypatch):
    result={**OK,"token":"DO_NOT_SHOW","owner":{"id":"owner-id","name":"OWNER_LOGIN","display_name":"主人","type":"human","token":"OWNER_TOKEN"}}
    monkeypatch.setattr(aa,"_call",AsyncMock(return_value=(result,False)))
    d=asyncio.run(aa.check("aion"))
    assert d["identity"]["owner_bound"] and d["identity"]["owner_display_name"]=="主人"
    assert d["identity"]["name"]=="新鸟"
    assert all(x not in json.dumps(d) for x in ("DO_NOT_SHOW","OWNER_TOKEN","OWNER_LOGIN","owner-id"))


def test_human_or_different_login_never_installed(account,monkeypatch):
    original=aa._call
    for changes in ({"type":"human"},{"name":"另外的账号"}):
        async def call(s,c,a):
            if s["url"]==NEW:return {"ok":True,"account":{**OK["account"],**changes}},False
            return await original(s,c,a)
        monkeypatch.setattr(aa,"_call",call)
        assert not asyncio.run(aa.authorize("aion","register",form()))["ok"]
        assert mo._server("旧小克AISay")["url"]==GUEST
