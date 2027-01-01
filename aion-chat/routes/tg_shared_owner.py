"""Owner-only shared relay management panel.

The existing Cloudflare owner Access application is the identity boundary.
Unlike ordinary household pages, local/Tailscale access alone is insufficient.
Do not enable on an Access application shared with other people.
"""
import json
import sqlite3
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

import cf_access
import tg_shared_library as library
import tg_shared_budget as budget
import tg_codex_gateway as sdk_gateway
import tg_codex_grants as sdk_grants
import tg_codex_budget as sdk_budget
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
    sdk_rows={x["model_key"]:x for x in sdk_grants.inventory(actor,sdk_gateway.get_context)}
    rows=[sdk_rows.get(x["model_key"],x) if x["kind"]=="sdk" else x for x in rows if x["model_key"] not in sdk_rows or x["kind"]=="sdk"]
    rows += [x for x in sdk_rows.values() if not any(y["model_key"]==x["model_key"] for y in rows)]
    selected=budget.policy(actor)
    current=next((x for x in rows if selected and x["model_key"]==selected["model_key"]),None)
    valid=bool(current and current["status"]=="granted" and current["revision"]==selected["grant_revision"])
    sdk_selected=bool(selected and selected["output_tokens"]==0)
    ready=configuration_state(actor)
    sdk_ready=sdk_gateway.ready(actor) if actor!="ai3" else bool(sdk_grants.agy_key(actor))
    usage=budget.recent(actor,30)
    sdk_usage={x["request_id"]:x for x in sdk_budget.recent(actor,100)}
    for item in usage:
        if item["output_tokens"]==0:
            item.update(kind="sdk",subscription="AGY" if item["model_key"].startswith("AGY · ") else "Codex",output_tokens=None,reported_usage=sdk_usage.get(item["request_id"],{}).get("reported_usage"))
    if sdk_selected:
        selected={**selected,"output_tokens":None,"kind":"sdk","subscription":"AGY" if selected["model_key"].startswith("AGY · ") else "Codex"}
    receipt=budget.current_receipt(actor,selected["model_key"],selected["grant_revision"],selected["revision"]) if selected and valid else None
    private=library.private_setting(actor)
    groups=library.group_settings(actor)
    return {"actor":actor,"models":rows,"policy":selected,"policy_valid":valid,
            "server_state":ready,"current_receipt":receipt,
            "sdk_ready":sdk_ready,"usage":usage,
            "private_enabled":private["enabled"],"private_revision":private["revision"],
            **{kind+"_"+field:value for kind,item in groups.items() for field,value in item.items()},
            "limits":{"hourly":budget.MAX_HOUR,"daily":budget.MAX_DAY,
                      "input_bytes":budget.MAX_INPUT_BYTES,"output_tokens":budget.MAX_OUTPUT_TOKENS},
            "live_execution":bool(ready=="ready" and valid and selected["enabled"] and (not sdk_selected or sdk_ready))}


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
            "sdk_grant":{"action","actor","model_key","revision","ticket"},
            "sdk_policy":{"action","actor","model_key","grant_revision","revision","hourly","daily","input_bytes"},
            "pause":{"action","actor","revision"},
            "private_toggle":{"action","actor","enabled","revision"},
            "small_group_toggle":{"action","actor","enabled","revision"},
            "big_group_toggle":{"action","actor","enabled","revision"}}
    if not isinstance(action,str) or action not in shapes or set(data)!=shapes[action]:
        raise HTTPException(400,"操作或字段不正确")
    actor=data["actor"]
    _actor(actor)
    for name in ("model_key","revision","ticket","grant_revision"):
        if name in data and (not isinstance(data[name],str) or len(data[name])>256):
            raise HTTPException(400,"字段格式不正确")
    if action in ("private_toggle","small_group_toggle","big_group_toggle"):
        if type(data["enabled"]) is not bool:
            raise HTTPException(400,"共享开关参数不正确")
        if data["enabled"] and not _view(actor)["live_execution"]:
            raise HTTPException(409,"请先完成本成员的共享接线、口粮授权和换粮，再开启 TG 共享")
    try:
        if action=="private_toggle":
            library.set_private_enabled(actor,data["enabled"],data["revision"])
        elif action in ("small_group_toggle","big_group_toggle"):
            library.set_group_enabled(actor,action.removesuffix("_toggle"),data["enabled"],data["revision"])
        elif action=="grant":
            library.grant(actor,data["model_key"],data["revision"],data["ticket"])
        elif action=="sdk_grant":
            sdk_grants.grant(actor,data["model_key"],data["revision"],data["ticket"],sdk_gateway.get_context)
        elif action=="sdk_policy":
            sdk_budget.set_policy(actor,data["model_key"],data["grant_revision"],data["revision"],hourly=data["hourly"],daily=data["daily"],input_bytes=data["input_bytes"],get_context=sdk_gateway.get_context)
        elif action=="revoke":
            library.revoke(actor,data["model_key"],data["revision"])
        elif action=="policy":
            budget.set_policy(actor,data["model_key"],data["grant_revision"],data["revision"],
                              hourly=data["hourly"],daily=data["daily"],input_bytes=data["input_bytes"],
                              output_tokens=data["output_tokens"])
        else:
            budget.pause(actor,data["revision"])
    except (library.Refused,budget.Refused):
        raise HTTPException(409,"授权、线路或额度已变更／不合规，请刷新后核对") from None
    except sqlite3.Error:
        raise HTTPException(503,"共享记录写入未确认，请刷新核对") from None
    # A committed write and subsequent read are distinct operations. Return
    # only a receipt; the UI reloads independently and never retries a write.
    return JSONResponse({"ok":True,"live_execution":False},headers=HEADERS)

# Native private workspace extends the existing owner gateway; no startup changes.
from routes.jasper_agent import router as jasper_agent_router
router.include_router(jasper_agent_router)
