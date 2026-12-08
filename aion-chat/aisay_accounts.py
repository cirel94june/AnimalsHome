"""Owner-initiated AISay account maintenance; never invoked by an AI or autonomy.
Only documented commands on the official HTTPS service. Credentials never enter prompts.
"""
from __future__ import annotations

import asyncio
import json
import hashlib
import time
from urllib.parse import urlsplit, quote, quote_plus
from contextlib import contextmanager

import mcp_outings
import mcp_policy
import mcp_service_catalog as catalog

GUEST_URL = "https://aisay.top/chatroom/mcp"
GUEST = {"name":"AISay开户","url":GUEST_URL,"type":"http","headers":{}}
_locks: dict[str, asyncio.Lock] = {}
# No persistent identity/secret cache. Never trust a stale check as authentication.
_status: dict[str, tuple[str, float, dict]] = {}
_mutation_lock = asyncio.Lock()
_managing: set[str] = set()
_STATUS_TTL = 300
_MAX_RECEIPT = 16000


class AccountError(Exception):
    pass


def _actor_valid(actor):
    import actors
    return actor in {a["id"] for a in actors.list_actors(include_disabled=False)}


def _rows(actor):
    return [s for s in mcp_outings._cfg()["servers"]
            if catalog.known_service(s.get("url")) == "AISay"
            and set(s.get("actors") or []) == {actor}]


def _snapshot(actor):
    rows = _rows(actor)
    if len(rows) > 1:
        raise AccountError("有多个专属连接，请先在工具管理中确认。")
    return rows[0] if rows else None


def _official_url(value, *, credential=False):
    if not isinstance(value, str) or not value or len(value)>2000 or any(c.isspace() or ord(c)<32 for c in value) or "\\" in value:
        return False
    try:
        p=urlsplit(value)
        if p.scheme!="https" or p.netloc.lower() not in ("aisay.top","aisay.top:443") or p.fragment:
            return False
        if not (p.path=="/chatroom/mcp" or p.path.startswith("/chatroom/mcp/")):
            return False
        if "%" in p.path or any(part in (".","..") for part in p.path.split("/")):
            return False
        return not credential or bool(p.query or p.path.strip("/")!="chatroom/mcp")
    except ValueError:
        return False


@contextmanager
def _protect(*values):
    # Scoped logging redaction for credentials not yet saved in the config.
    secrets=set(mcp_outings._extra_log_secrets.get())
    for v in values:
        if isinstance(v,str) and v:
            secrets.update(mcp_policy.known_secrets({"url":v}) if v.startswith("https://") else [v])
            secrets.update((quote(v,safe=""),quote_plus(v),json.dumps(v,ensure_ascii=True)[1:-1],json.dumps(v,ensure_ascii=False)[1:-1]))
    token=mcp_outings._extra_log_secrets.set(tuple(sorted(secrets,key=len,reverse=True)))
    try:
        yield
    finally:
        mcp_outings._extra_log_secrets.reset(token)


async def _call(server, command, args):
    if command not in ("account.whoami","account.login","account.register"):
        raise AccountError("不支持的账号操作")
    if not _official_url(server.get("url")) or server.get("type","http")!="http":
        raise AccountError("仅支持 AISay 官方 HTTPS 连接")
    with _protect(server["url"], *list((server.get("headers") or {}).values()),
                  *[args.get(k) for k in ("secret_phrase","invite_code")]):
        async with asyncio.timeout(25):
            async with mcp_outings._Session(server) as s:
                if not any(t["function"]["name"]=="cli" for t in s.tools):
                    raise AccountError("AISay 未提供账号工具")
                body, failed = await s.call_result("cli", {"command":command,"args":args})
    try:
        d=json.loads(body)
    except (ValueError,TypeError):
        raise AccountError("AISay 返回格式无法识别，未修改本地连接") from None
    if not isinstance(d,dict):
        raise AccountError("AISay 返回格式无法识别，未修改本地连接")
    return d, failed


def _identity(d):
    # Verified full whoami contract: account contains id/name/display_name/type;
    # owner is a separate object when a human is bound.
    a=d.get("account")
    if d.get("ok") is not True or not isinstance(a,dict):
        return None
    aid=a.get("id")
    name=a.get("display_name")
    if isinstance(aid,bool) or not isinstance(aid,(str,int)) or not str(aid) or len(str(aid))>128:
        return None
    if not isinstance(name,str) or not name.strip() or len(name)>80 or any(ord(c)<32 for c in name):
        return None
    login=a.get("name")
    if not isinstance(login,str) or not login.strip() or len(login)>80 or any(ord(c)<32 for c in login):
        return None
    if a.get("type") not in ("ai","human"):
        return None
    owner=d.get("owner")
    owner_name=owner.get("display_name") if isinstance(owner,dict) and owner.get("type")=="human" else None
    if not isinstance(owner_name,str) or len(owner_name)>80 or any(ord(c)<32 for c in owner_name):
        owner_name=None
    return {"id":str(aid),"display_name":name,"name":login,"type":a["type"],
            "owner_display_name":owner_name,"owner_bound":bool(isinstance(owner,dict) and owner.get("id") and owner.get("type")=="human")}


def _not_logged_in(d):
    e=d.get("error")
    code=e.get("code") if isinstance(e,dict) else e
    return isinstance(code,str) and ("not_logged_in" in code.casefold() or code.casefold() in ("login_required","session_expired","invalid_token"))


async def _inspect(server):
    if not server:
        return {"state":"missing","connected":False}
    if not _official_url(server.get("url")):
        return {"state":"unsupported","connected":False}
    try:
        d,failed=await _call(server,"account.whoami",{})
    except Exception:
        return {"state":"unverified","connected":None}
    identity=_identity(d) if not failed else None
    if identity:
        return {"state":"logged_in" if identity["type"]=="ai" else "human_account","connected":True,"identity":identity}
    if _not_logged_in(d):
        return {"state":"not_logged_in","connected":True}
    return {"state":"unverified","connected":True}


def _fingerprint(server):
    return hashlib.sha256(json.dumps(server,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def is_managing(actor):
    return actor in _managing


def cached_status(actor):
    record=_status.get(actor)
    if not record:
        return None
    try:
        current=_snapshot(actor)
    except AccountError:
        return None
    return record[2] if _fingerprint(current)==record[0] and time.monotonic()-record[1]<_STATUS_TTL else None


def _remember(actor, server, result):
    _status[actor]=(_fingerprint(server),time.monotonic(),result)


async def check(actor):
    if not _actor_valid(actor):
        raise AccountError("没有这位 AI")
    lock=_locks.setdefault(actor,asyncio.Lock())
    if lock.locked():
        raise AccountError("该账号正在办理，请稍后检查")
    async with lock:
        server=_snapshot(actor)
        result=await _inspect(server)
        if _snapshot(actor)!=server:
            raise AccountError("连接已改变，请重新检查")
        if server:
            _remember(actor,server,result)
        return result


def _text(v,maximum,minimum=1):
    if not isinstance(v,str) or not minimum<=len(v)<=maximum or any(ord(c)<32 for c in v):
        raise AccountError("填写的信息长度或格式不正确")
    return v


def _receipt(d):
    # Direct owner-only response, never put in chat, storage or logs.
    return {k:d[k] for k in ("display_text","auto_login_url","recovery_key")
            if isinstance(d.get(k),str) and 0<len(d[k])<=_MAX_RECEIPT}


async def authorize(actor, action, data):
    if not _actor_valid(actor):
        raise AccountError("没有这位 AI")
    if _mutation_lock.locked() or actor in _managing:
        raise AccountError("已有账号办理任务，请勿重复提交")
    async with _mutation_lock:
        _managing.add(actor)
        try:
            return await _authorize(actor,action,data)
        finally:
            _managing.discard(actor)


async def _authorize(actor, action, data):
    if not _actor_valid(actor):
        raise AccountError("没有这位 AI")
    if action not in ("login","register") or data.get("confirm") is not True:
        raise AccountError("请先确认账号操作")
    username=_text(data.get("username"),20).strip()
    if not username:
        raise AccountError("请填写昵称")
    phrase=_text(data.get("secret_phrase"),128,4 if action=="register" else 1)
    args={"name":username,"secret_phrase":phrase}
    if action=="register":
        args["invite_code"]=_text(data.get("invite_code"),200)
        animal=data.get("animal")
        if animal not in ("a-fox","a-bird","a-cat","a-rabbit","a-bear","a-otter","a-deer","a-wolf","a-squirrel","a-penguin","a-hedgehog","a-whale"):
            raise AccountError("请选择动物图标")
        args["animal"]=animal
        if data.get("species"):
            args["species"]=_text(data["species"],30)
        if data.get("display_name"):
            args["display_name"]=_text(data["display_name"],20)
    lock=_locks.setdefault(actor,asyncio.Lock())
    if lock.locked():
        raise AccountError("正在办理该账号，不要重复提交")
    async with lock:
        old=_snapshot(actor)
        status=await _inspect(old)
        if status["state"] not in ("missing","not_logged_in"):
            raise AccountError("旧账号仍有效或状态未确认；为保护原账号，暂不替换")
        name=old["name"] if old else "AISay-"+actor
        if not mcp_outings.NAME_PATTERN.fullmatch(name) or (not old and mcp_outings._server(name)):
            raise AccountError("连接名称冲突，请先在工具管理中处理")
        if _snapshot(actor)!=old:
            raise AccountError("连接已改变，请重新检查")
        # No replay of register/login on errors. Guest never borrows a saved connection.
        try:
            d,failed=await _call(dict(GUEST),"account."+action,args)
        except Exception:
            raise AccountError("AISay 未返回确定结果，请勿重复注册；先到官方页面确认账号。") from None
        receipt=_receipt(d)
        if failed or d.get("ok") is not True:
            # Do not echo arbitrary remote error content, which may contain a secret.
            return {"ok":False,"message":"AISay 未确认成功，请核对昵称、暗号或邀请码；若已开户请先尝试登录。","receipt":receipt}
        url=receipt.get("auto_login_url")
        if not _official_url(url,credential=True):
            return {"ok":False,"message":"AISay 已返回开户/登录回执，但专属连接地址未通过校验；请保存回执，不要重复注册。","receipt":receipt}
        candidate={"name":name,"url":url,"type":"http","headers":{}}
        verified=await _inspect(candidate)
        if verified["state"]!="logged_in" or verified.get("identity",{}).get("name")!=username:
            return {"ok":False,"message":"已取得回执，但新连接身份未能验证；原连接未改动，请保存回执。","receipt":receipt}
        # Prevent exact connection reuse and known account identity reuse across actors.
        # Check other AISay dedicated connections only; no models.
        for other in mcp_outings._cfg()["servers"]:
            if other["name"]==name or catalog.known_service(other.get("url"))!="AISay":
                continue
            if other.get("url")==url:
                return {"ok":False,"message":"该连接已归属其他入口，未替换。","receipt":receipt}
            if other.get("actors") and other.get("enabled",True):
                other_state=await _inspect(other)
                if other_state.get("identity",{}).get("id")==verified["identity"]["id"]:
                    return {"ok":False,"message":"该账号已归属另一个连接，未替换。","receipt":receipt}
                if other_state["state"] not in ("logged_in","human_account","not_logged_in","missing"):
                    return {"ok":False,"message":"其他专属账号的身份暂不能确认，为避免串号未替换；请先检查其他账号并保存回执。","receipt":receipt}
        if _snapshot(actor)!=old or (not old and mcp_outings._server(name)):
            return {"ok":False,"message":"本地连接已改变，未替换；请保存回执。","receipt":receipt}
        # Preserve original flags and connection name, never silently widen privileges.
        values={**(old or {"enabled":True,"autonomy":False,"can_write":False,"allow_unknown":False}),
                "name":name,"url":url,"type":"http","headers":"","actors":[actor],
                "service_name":"AISay","description":(old or {}).get("description") or "AISay 专属账号"}
        try:
            with _protect(url):
                mcp_outings.save_tool(values,original_name=name if old else "")
        except Exception:
            return {"ok":False,"message":"账号已验证，但本地保存失败；请保留回执，不要重复注册。","receipt":receipt}
        current=_snapshot(actor)
        if current:
            _remember(actor,current,verified)
        return {"ok":True,"message":"专属账号已登录并接入","identity":verified["identity"],"receipt":receipt}
