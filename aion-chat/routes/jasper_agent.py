"""Owner-only native Jasper workspace and private Telegram commands."""
import json
import re
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

import jasper_agent_client as native
from request_limits import read_body_limited

router=APIRouter()
PAGE=Path(__file__).resolve().parents[1]/"static"/"jasper-agent.html"
HEADERS={"Cache-Control":"no-store","Referrer-Policy":"no-referrer","X-Content-Type-Options":"nosniff"}
OPS={"status","enable","disable","reset","turn","chat"}

async def body(request):
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        d=json.loads(await read_body_limited(request,1024 * 1024))
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if not isinstance(d,dict) or not isinstance(d.get("op"),str) or d["op"] not in OPS:
        raise HTTPException(400,"invalid_payload")
    return d

def prompt_text(s, *, contextual=False):
    try:
        valid=isinstance(s,str) and bool(s.strip()) and len(s.encode("utf-8"))<=(131072 if contextual else 16384)
    except UnicodeError:
        valid=False
    if not valid:
        raise HTTPException(400,"invalid_turn")
    return s

async def dispatch(op,origin,request_id=None,text=None):
    try:
        result=await native.request(op,origin=origin,request_id=request_id,text=text)
    except native.NativeUnavailable as e:
        raise HTTPException(503,str(e)) from None
    if not result["ok"]:
        raise HTTPException(409,result["error"])
    return JSONResponse(result,headers=HEADERS)

@router.get("/jasper-agent")
async def page(request:Request):
    from routes.tg_shared_owner import _owner
    await _owner(request,page=True)
    return FileResponse(PAGE,headers=HEADERS)

@router.post("/api/jasper-agent")
async def home(request:Request):
    from routes.tg_shared_owner import _owner
    await _owner(request,write=True)
    d=await body(request)
    op=d["op"]
    if op=="chat":
        raise HTTPException(400,"normal_chat_only")
    if set(d)!=({"op","request_id","text"} if op=="turn" else {"op"}):
        raise HTTPException(400,"invalid_payload")
    if op=="turn":
        rid=d["request_id"]
        if not isinstance(rid,str) or not re.fullmatch(r"[a-f0-9]{32}",rid):
            raise HTTPException(400,"invalid_turn")
        return await dispatch(op,"home",rid,prompt_text(d["text"]))
    return await dispatch(op,"home")

@router.post("/api/outing/tg-jasper-agent")
async def telegram(request:Request):
    from routes.tg_shared_bot import _bot, _check_scope
    actor=await _bot(request)
    if actor!="jasper":
        raise HTTPException(403,"owner_private_jasper_only")
    d=await body(request)
    op=d["op"]
    fields={"op","chat_kind","chat_id","sender_id","message_id"}
    if set(d)!=(fields|{"text"} if op in ("turn","chat") else fields):
        raise HTTPException(400,"invalid_payload")
    if d["chat_kind"]!="private":
        raise HTTPException(403,"owner_private_required")
    _check_scope(d)
    if op in ("turn","chat"):
        return await dispatch(op,"tg",d["message_id"],prompt_text(d["text"],contextual=op=="chat"))
    return await dispatch(op,"tg")



@router.post("/api/jasper-agent/home-route")
async def home_route(request: Request):
    from routes.tg_shared_owner import _owner
    await _owner(request, write=True)
    try:
        data=json.loads(await read_body_limited(request, 1024))
    except (ValueError, UnicodeError):
        raise HTTPException(400, "invalid_payload") from None
    if data == {"op":"status"}:
        try: status=await native.request("status")
        except native.NativeUnavailable: status={"state":"offline"}
        return JSONResponse({"ok":True,"selected":native.home_selected(),"state":status.get("state","offline"),
                             "model":native.home_model_choice()},headers=HEADERS)
    if data == {"op":"models"} or (isinstance(data,dict) and set(data)=={"op","model"} and data.get("op")=="model"):
        choosing=data.get("op")=="model"
        model=data.get("model")
        if choosing and model is not None and not native.valid_model_choice(model):
            raise HTTPException(400,"invalid_model_choice")
        if choosing and model is None:
            native.set_home_model(None)
            return JSONResponse({"ok":True,"model":None},headers=HEADERS)
        try:
            directory=await native.request("models")
        except native.NativeUnavailable:
            raise HTTPException(503,"native_models_unavailable") from None
        if not directory.get("ok"):
            raise HTTPException(409,directory.get("error","native_models_unavailable"))
        if choosing:
            if model not in {row["id"] for row in directory["models"]}:
                raise HTTPException(409,"native_model_unavailable")
            native.set_home_model(model)
        return JSONResponse({**directory,"model":native.home_model_choice()},headers=HEADERS)
    if data == {"op":"original"}:
        native.set_home_selected(False)
        return JSONResponse({"ok":True,"selected":False,"model":native.home_model_choice()},headers=HEADERS)
    if data != {"op":"native"}:
        raise HTTPException(400, "invalid_payload")
    try:
        status=await native.request("status")
        if status.get("state")=="disabled":
            status=await native.request("enable")
    except native.NativeUnavailable as e:
        raise HTTPException(503,str(e)) from None
    if not status.get("ok") or status.get("state")!="enabled":
        raise HTTPException(409,"native_service_offline")
    native.set_home_selected(True)
    return JSONResponse({"ok":True,"selected":True,"state":"enabled","model":native.home_model_choice()},headers=HEADERS)
