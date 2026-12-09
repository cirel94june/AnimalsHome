"""Owner-only shared relay management panel.

The existing Cloudflare owner Access application is the identity boundary.
Unlike ordinary household pages, local/Tailscale access alone is insufficient.
Do not enable on an Access application shared with other people.
"""
import json
import os
import hmac
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

import cf_access
import tg_shared_library as library
import tg_shared_budget as budget
import tg_model_control as control
import outing_tools
from request_limits import read_body_limited
from routes.tg_shared_bot import configuration_state

router = APIRouter()
PAGE = Path(__file__).resolve().parents[1] / "static" / "tg-shared-library.html"
HEADERS = {"Cache-Control":"no-store", "Referrer-Policy":"no-referrer",
           "X-Content-Type-Options":"nosniff"}


async def _owner(request, *, write=False, page=False):
    cfg = cf_access.settings()
    headers = dict(request.headers)
    token = cf_access._token_from(headers)
    # No trust based on localhost, Tailscale, a pairing cookie or a bot key.
    if not cfg or headers.get("host","").lower() != cfg["host"] or not token or len(token)>16384:
        raise HTTPException(403,"请通过家庭公开地址的主人登录入口访问")
    claims = await cf_access.verify_claims(token,cfg)
    if (not claims or cf_access.is_service_token(claims) or claims.get("common_name")
            or not isinstance(claims.get("email"),str) or not claims["email"].strip()
            or claims["exp"] <= time.time()):
        raise HTTPException(403,"需要主人登录")
    if not page and (headers.get("x-ah-request")!="1" or
                     headers.get("sec-fetch-site") not in (None,"same-origin")):
        raise HTTPException(403,"请从共享口粮页面发起请求")
    if write and (headers.get("origin")!="https://"+cfg["host"] or
                  headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json"):
        raise HTTPException(403,"仅允许同源 JSON 请求")


def _actor(actor):
    if actor not in library.ACTORS:
        raise HTTPException(400,"成员无效")


def _view(actor):
    _actor(actor)
    rows=library.owner_inventory(actor)
    selected=budget.policy(actor)
    current=next((x for x in rows if selected and x["model_key"]==selected["model_key"]),None)
    valid=bool(current and current["status"]=="granted" and current["revision"]==selected["grant_revision"])
    ready=configuration_state(actor)
    receipt=budget.current_receipt(actor,selected["model_key"],selected["grant_revision"],selected["revision"]) if selected and valid else None
    return {"actor":actor,"models":rows,"policy":selected,"policy_valid":valid,
            "server_state":ready,"current_receipt":receipt,"local_control":control.view(actor),
            "usage":budget.recent(actor,30),
            "limits":{"hourly":budget.MAX_HOUR,"daily":budget.MAX_DAY,
                      "input_bytes":budget.MAX_INPUT_BYTES,"output_tokens":budget.MAX_OUTPUT_TOKENS},
            "live_execution":bool(ready=="ready" and valid and selected["enabled"])}


@router.get("/tg-shared-library")
async def page(request: Request):
    await _owner(request,page=True)
    return FileResponse(PAGE,headers=HEADERS)


@router.get("/api/tg-shared-library")
async def read(request: Request, actor: str):
    await _owner(request)
    try:
        return JSONResponse(_view(actor),headers=HEADERS)
    except sqlite3.Error:
        raise HTTPException(503,"共享记录暂不可读") from None


@router.post("/api/tg-shared-library")
async def write(request: Request):
    await _owner(request,write=True)
    try:
        data=json.loads(await read_body_limited(request,8192))
    except (ValueError,UnicodeError):
        raise HTTPException(400,"请求格式不正确") from None
    if not isinstance(data,dict):
        raise HTTPException(400,"请求格式不正确")
    action=data.get("action")
    shapes={"grant":{"action","actor","model_key","revision","ticket"},
            "revoke":{"action","actor","model_key","revision"},
            "policy":{"action","actor","model_key","grant_revision","revision",
                      "hourly","daily","input_bytes","output_tokens"},
            "pause":{"action","actor","revision"},
            "local_route":{"action","actor","route","model","revision"}}
    if not isinstance(action,str) or action not in shapes or set(data)!=shapes[action]:
        raise HTTPException(400,"操作或字段不正确")
    actor=data["actor"]
    _actor(actor)
    for name in ("model_key","revision","ticket","grant_revision"):
        if name in data and not (action=="local_route" and name=="revision") and (not isinstance(data[name],str) or len(data[name])>256):
            raise HTTPException(400,"字段格式不正确")
    try:
        if action=="grant":
            library.grant(actor,data["model_key"],data["revision"],data["ticket"])
        elif action=="revoke":
            library.revoke(actor,data["model_key"],data["revision"])
        elif action=="policy":
            budget.set_policy(actor,data["model_key"],data["grant_revision"],data["revision"],
                              hourly=data["hourly"],daily=data["daily"],input_bytes=data["input_bytes"],
                              output_tokens=data["output_tokens"])
        elif action=="local_route":
            control.select(actor,data["route"],data["model"],data["revision"])
        else:
            budget.pause(actor,data["revision"])
    except (library.Refused,budget.Refused):
        raise HTTPException(409,"授权、线路或额度已变更／不合规，请刷新后核对") from None
    except sqlite3.Error:
        raise HTTPException(503,"共享记录写入未确认，请刷新核对") from None
    # A committed write and subsequent read are distinct operations. Return
    # only a receipt; the UI reloads independently and never retries a write.
    return JSONResponse({"ok":True,"live_execution":False},headers=HEADERS)

@router.post("/api/outing/tg-group/model-control")
async def local_control_poll(request: Request):
    """Authenticated, versioned local-model inventory and receipt only."""
    cfg=cf_access.settings()
    token=request.headers.get("cf-access-jwt-assertion","")
    if (not cfg or not cfg["outing_aud"] or request.headers.get("host","").lower()!=cfg["host"]
            or not token or len(token)>16384):
        raise HTTPException(403,"service_auth_required")
    claims=await cf_access.verify_claims(token,cfg,aud=cfg["outing_aud"])
    if not claims or not cf_access.is_service_token(claims) or claims["exp"]<=time.time():
        raise HTTPException(403,"service_auth_required")
    key=outing_tools._bearer(request)
    actor=outing_tools.actor_for_key(key)
    if actor not in control.ACTORS or len(key)>256:
        raise HTTPException(403,"bot_auth_required")
    matches=sum(bool(v) and hmac.compare_digest(key.encode(),v.encode())
                for v in (os.getenv("AIONSHOME_OUTING_KEY_"+a.upper(),"").strip() for a in control.ACTORS))
    if matches!=1:
        raise HTTPException(403,"bot_auth_required")
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        data=json.loads(await read_body_limited(request,32768))
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if not isinstance(data,dict) or set(data)!={"inventory","applied_revision","protocol"} or type(data["protocol"]) is not int or data["protocol"]!=1:
        raise HTTPException(400,"invalid_payload")
    try:
        return JSONResponse(control.poll(actor,data["inventory"],data["applied_revision"]),headers=HEADERS)
    except sqlite3.Error:
        raise HTTPException(503,"control_unavailable") from None
