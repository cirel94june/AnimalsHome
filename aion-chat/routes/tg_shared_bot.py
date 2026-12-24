"""Opt-in, private owner-chat shared relay gateway.

A bot is trusted to attest the Telegram update it received. The server checks
the configured owner ID, actor-specific dedicated inference key AND existing
outing key and service Access JWT. No caller-chosen model, URL, key, revision
or budget. Disabled unless deliberately provisioned on the server.
"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

import cf_access
import outing_tools
import tg_shared_budget as budget
import tg_shared_library as library
import tg_shared_execute as executor
import tg_codex_gateway as sdk_gateway
import tg_codex_grants as sdk_grants
from request_limits import read_body_limited

router=APIRouter()
HEADERS={"Cache-Control":"no-store"}
MAX_BODY=512*1024
ID=re.compile(r"[1-9][0-9]{0,18}",re.ASCII)
GROUP_ID=re.compile(r"-[1-9][0-9]{0,18}",re.ASCII)
GROUP_KINDS=("small_group","big_group")


def enabled(actor):
    return actor in library.ACTORS and os.getenv("AIONSHOME_TG_SHARED_ENABLE_"+actor.upper(),"")=="1"


def _id(value):
    return isinstance(value,str) and ID.fullmatch(value) is not None and int(value)<2**63


def _match(a,b):
    return hmac.compare_digest(hashlib.sha256(a.encode()).digest(),hashlib.sha256(b.encode()).digest())


def configuration_state(actor):
    """Server provisioning only, never evidence that a Bot received a setting."""
    if not enabled(actor):
        return "disabled"
    cfg=cf_access.settings()
    if not cfg or not cfg["outing_aud"] or not _id(os.getenv("AIONSHOME_TG_SHARED_OWNER_ID","")):
        return "not_configured"
    key=os.getenv("AIONSHOME_TG_SHARED_KEY_"+actor.upper(),"")
    outing=os.getenv("AIONSHOME_OUTING_KEY_"+actor.upper(),"").strip()
    if not 32<=len(key)<=256 or len(outing)<24:
        return "not_configured"
    all_outing=[os.getenv("AIONSHOME_OUTING_KEY_"+a.upper(),"").strip() for a in library.ACTORS]
    others=[os.getenv("AIONSHOME_TG_SHARED_KEY_"+a.upper(),"") for a in library.ACTORS if a!=actor]
    if sum(bool(v) and _match(outing,v) for v in all_outing)!=1:
        return "not_configured"
    if any(v and _match(key,v) for v in others+all_outing):
        return "not_configured"
    return "ready"


async def _bot(request):
    cfg=cf_access.settings()
    token=request.headers.get("cf-access-jwt-assertion","")
    if (not cfg or not cfg["outing_aud"] or request.headers.get("host","").lower()!=cfg["host"]
            or not token or len(token)>16384):
        raise HTTPException(403,"service_auth_required")
    claims=await cf_access.verify_claims(token,cfg,aud=cfg["outing_aud"])
    if not claims or not cf_access.is_service_token(claims) or claims["exp"]<=time.time():
        raise HTTPException(403,"service_auth_required")
    actor=outing_tools.actor_for_key(outing_tools._bearer(request))
    presented=request.headers.get("x-ah-shared-key","")
    if actor not in library.ACTORS or len(presented)>256:
        raise HTTPException(403,"bot_auth_required")
    outing=outing_tools._bearer(request)
    if sum(bool(v) and _match(outing,v) for v in (os.getenv("AIONSHOME_OUTING_KEY_"+a.upper(),"").strip() for a in library.ACTORS))!=1:
        raise HTTPException(403,"bot_auth_required")
    key=os.getenv("AIONSHOME_TG_SHARED_KEY_"+actor.upper(),"")
    # Refuse reused dedicated inference credentials between actors or with
    # any existing outing key. Provisioning is a separate owner operation.
    if len(key)<32 or not _match(key,presented):
        raise HTTPException(403,"bot_auth_required")
    others=[os.getenv("AIONSHOME_TG_SHARED_KEY_"+a.upper(),"") for a in library.ACTORS if a!=actor]
    others += [os.getenv("AIONSHOME_OUTING_KEY_"+a.upper(),"").strip() for a in library.ACTORS]
    if any(v and _match(key,v) for v in others):
        raise HTTPException(403,"bot_auth_required")
    state=configuration_state(actor)
    if state=="disabled":
        raise HTTPException(403,"shared_disabled")
    if state!="ready":
        raise HTTPException(403,"shared_not_configured")
    return actor


def _policy(actor):
    policy=budget.policy(actor)
    if not policy or not policy["enabled"]:
        raise HTTPException(409,"policy_disabled")
    try:
        if policy["output_tokens"]==0:
            if not sdk_gateway.ready(actor):
                raise HTTPException(409,"sdk_disabled")
            auth=sdk_grants.resolve(actor,policy["model_key"],sdk_gateway.get_context)
        else:
            auth=library.resolve(actor,policy["model_key"])
    except library.Refused:
        raise HTTPException(409,"grant_missing_or_changed") from None
    if auth.revision!=policy["grant_revision"]:
        raise HTTPException(409,"grant_missing_or_changed")
    return policy


def private_enabled(actor):
    # Report only the owner's explicit switch. If the selected route is later
    # paused or becomes unavailable, execute() returns a refusal; the Bot must
    # not silently return to its legacy model.
    return library.private_setting(actor)["enabled"]


def _check_scope(data):
    # Authenticated Bot attests an existing configured group; its own
    # private/public context boundary is unchanged. Owner opts in separately.
    if data["chat_kind"] in GROUP_KINDS:
        cid=data["chat_id"]
        if (not isinstance(cid,str) or not GROUP_ID.fullmatch(cid) or int(cid)<=-2**63
                or not _id(data["sender_id"]) or not _id(data["message_id"])):
            raise HTTPException(403,"group_scope_required")
        return

    owner=os.getenv("AIONSHOME_TG_SHARED_OWNER_ID","")
    if (not _id(owner) or data["chat_kind"]!="private"
            or not _id(data["chat_id"]) or not _id(data["sender_id"])
            or not _id(data["message_id"])
            or not owner==data["chat_id"]==data["sender_id"]):
        raise HTTPException(403,"owner_private_required")


@router.post("/api/outing/tg-shared-status")
async def status(request:Request):
    actor=await _bot(request)
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        body=await read_body_limited(request,1024)
        data=json.loads(body or b"{}")
        if data!={} and (not isinstance(data,dict) or set(data)!={"chat_kind"} or data["chat_kind"] not in GROUP_KINDS):
            raise ValueError()
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if data:
        return JSONResponse({"ok":True,"group_enabled":library.group_settings(actor)[data["chat_kind"]]["enabled"]},headers=HEADERS)
    return JSONResponse({"ok":True,"private_enabled":private_enabled(actor)},headers=HEADERS)


@router.post("/api/outing/tg-shared-execute")
async def execute(request:Request):
    actor=await _bot(request)
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        data=json.loads(await read_body_limited(request,MAX_BODY))
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if not isinstance(data,dict) or set(data)!={"chat_kind","chat_id","sender_id","message_id","messages"}:
        raise HTTPException(400,"invalid_payload")
    _check_scope(data)
    group=data["chat_kind"] in GROUP_KINDS
    def scope_enabled():
        return library.group_settings(actor)[data["chat_kind"]]["enabled"] if group else private_enabled(actor)
    if not scope_enabled():
        raise HTTPException(403,"group_disabled" if group else "private_disabled")
    request_id=("tg-group:" if group else "tg-private:")+data["chat_id"]+":"+data["message_id"]
    try:
        p=_policy(actor)
        if p["output_tokens"]==0:
            result=await sdk_gateway.execute(actor,request_id,p,data,
                    dispatch_allowed=lambda:configuration_state(actor)=="ready" and scope_enabled())
        else:
            result=await executor.execute(actor,request_id,p["model_key"],p["grant_revision"],
                        p["revision"],data["messages"],output_tokens=p["output_tokens"],
                        dispatch_allowed=lambda:configuration_state(actor)=="ready" and scope_enabled())
    except budget.Refused as error:
        raise HTTPException(429 if error.code in ("rate_limit","actor_busy","global_busy") else 409,error.code) from None
    except executor.ExecutionError as error:
        raise HTTPException(502,error.code) from None
    except (sqlite3.Error,library.Refused):
        raise HTTPException(503,"shared_state_unavailable") from None
    except (ValueError,OSError):
        raise HTTPException(502,"sdk_execution_unconfirmed") from None
    return JSONResponse({"ok":True,"model_key":p["model_key"],**result},headers=HEADERS)


# Member tools reuse the existing authenticated bot identity, never the
# owner secret on Telegram.  One bounded operation per genuine private turn.
_MEMBER_ACTIVE=set()
_MEMBER_SEEN={}
_MEMBER_LIMIT=20
_MEMBER_WINDOW=600


@router.post("/api/outing/tg-member-memory")
async def member_memory(request:Request):
    actor=await _bot(request)
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        data=json.loads(await read_body_limited(request,4096))
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if not isinstance(data,dict) or set(data)!={"chat_kind","chat_id","sender_id","message_id","command"}:
        raise HTTPException(400,"invalid_payload")
    if data["chat_kind"]!="private":
        raise HTTPException(403,"owner_private_required")
    _check_scope(data)
    from active_memory_search import extract_memory_search_requests
    from capabilities import is_capability_enabled
    from hub_active_search import hub_search_context
    import memory_hub_bridge as bridge
    cmd=data["command"]
    if (not isinstance(cmd,str) or len(cmd)>1000 or not
            re.fullmatch(r"\[MEMORY_SEARCH:[^\[\]\r\n]{1,980}\]",cmd)):
        raise HTTPException(400,"invalid_command")
    rest,queries=extract_memory_search_requests(cmd)
    if rest.strip() or len(queries)!=1:
        raise HTTPException(400,"invalid_command")
    q=queries[0]
    if q.keepsake_action and q.manage_action:
        raise HTTPException(400,"invalid_command")
    if not is_capability_enabled("memory_search"):
        raise HTTPException(403,"memory_search_disabled")
    if (q.manage_action or q.keepsake_action not in ("","list")) and not is_capability_enabled("memory_write"):
        raise HTTPException(403,"memory_write_disabled")
    cfg=bridge.load_config()
    expected={"aion":("claude","cloudy"),"connor":("lucien",),"ai3":("jasper",)}
    if (not bridge._is_active(cfg) or not bridge._owner_rest(cfg)
            or bridge.source_ai_for(actor,cfg) not in expected.get(actor,())):
        raise HTTPException(503,"member_memory_unavailable")
    now=time.monotonic()
    recent=_MEMBER_SEEN.setdefault(actor,{})
    for mid,ts in list(recent.items()):
        if now-ts>=_MEMBER_WINDOW:
            recent.pop(mid,None)
    mid=data["message_id"]
    if actor in _MEMBER_ACTIVE or mid in recent or len(recent)>=_MEMBER_LIMIT:
        raise HTTPException(429,"member_memory_busy")
    _MEMBER_ACTIVE.add(actor)
    recent[mid]=now
    try:
        result=await hub_search_context(actor,queries,"TG 本人私聊主动查询",
                                        scene="private",chat_id=data["chat_id"])
        if not isinstance(result,str) or not result.strip():
            raise HTTPException(503,"member_memory_unavailable")
        return JSONResponse({"ok":True,"result":result[:8000]},headers=HEADERS)
    finally:
        _MEMBER_ACTIVE.discard(actor)
