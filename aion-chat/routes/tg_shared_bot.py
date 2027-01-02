"""Opt-in, private owner-chat shared relay gateway.

A bot is trusted to attest the Telegram update it received. The server checks
the configured owner ID, actor-specific dedicated inference key AND existing
outing key and service Access JWT. No caller-chosen model, URL, key, revision
or budget. Disabled unless deliberately provisioned on the server.
"""
import hashlib
from contextlib import closing
import hmac
import json
import logging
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
_shared_log=logging.getLogger(__name__)
HEADERS={"Cache-Control":"no-store"}
MAX_BODY=512*1024
MAX_IMAGE_BODY=16*1024*1024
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
            if not sdk_grants.agy_route(actor,policy["model_key"]) and not sdk_gateway.ready(actor):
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


# A follow-up is a single, separately budgeted model turn after a successful
# initial reply actually asked to borrow one of the existing Home tools.
# Use the per-admission server-only handle, never a client-held key.
_TOOL_TAG=re.compile(r"\[回家\s*[:：]\s*(搜索|读网页|淘宝)\s*[:：]\s*([^\]\n]{1,300})\]")
_FOLLOWUP_SECONDS=600
_INITIAL_FIELDS={"chat_kind","chat_id","sender_id","message_id","messages"}
_FOLLOWUP_FIELDS=_INITIAL_FIELDS|{"phase","expected_model_key","followup_receipt"}

def _followup_receipt(actor,request_id,data,policy):
    if data["chat_kind"]=="big_group" and data["sender_id"]!=os.getenv("AIONSHOME_TG_SHARED_OWNER_ID",""):
        return None
    conn=budget._connect()
    if conn is None:
        return None
    with closing(conn):
        row=conn.execute("SELECT model_key,grant_revision,policy_revision,status,handle,finished_at FROM calls WHERE actor=? AND request_id=?",
                         (actor,request_id)).fetchone()
    if (not row or row["status"]!="completed" or not row["finished_at"]
            or not 0<=time.time()-row["finished_at"]<=_FOLLOWUP_SECONDS
            or (row["model_key"],row["grant_revision"],row["policy_revision"]) !=
               (policy["model_key"],policy["grant_revision"],policy["revision"])):
        return None
    scope=library.group_settings(actor)[data["chat_kind"]] if data["chat_kind"] in GROUP_KINDS else library.private_setting(actor)
    if not scope["enabled"]:
        return None
    bound=json.dumps(["tg-tools-v1",actor,request_id,data["chat_kind"],data["chat_id"],
        data["sender_id"],data["message_id"],row["model_key"],row["grant_revision"],
        row["policy_revision"],row["finished_at"],scope["revision"]],ensure_ascii=True,separators=(",",":"))
    return hmac.new(row["handle"].encode(),bound.encode(),hashlib.sha256).hexdigest()


@router.post("/api/outing/tg-shared-execute")
async def execute(request:Request):
    actor=await _bot(request)
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        raw=await read_body_limited(request,MAX_IMAGE_BODY)
        data=json.loads(raw)
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if not isinstance(data,dict) or set(data) not in (_INITIAL_FIELDS,_FOLLOWUP_FIELDS):
        raise HTTPException(400,"invalid_payload")
    followup=set(data)==_FOLLOWUP_FIELDS
    if followup and (data["phase"]!="tool_followup"
            or not isinstance(data["expected_model_key"],str)
            or not isinstance(data["followup_receipt"],str)
            or not re.fullmatch(r"[0-9a-f]{64}",data["followup_receipt"])):
        raise HTTPException(400,"invalid_payload")
    _check_scope(data)
    has_images=isinstance(data["messages"],list) and any(isinstance(row,dict) and isinstance(row.get("content"),list) for row in data["messages"])
    if len(raw)>MAX_BODY and not has_images:raise HTTPException(400,"invalid_payload")
    # Scope attestation above authorizes current group photos just like group text.
    # Private photos still require the paired owner; historic/path/URL inputs
    # remain rejected by the existing image validators and per-call byte cap.
    group=data["chat_kind"] in GROUP_KINDS
    def scope_enabled():
        return library.group_settings(actor)[data["chat_kind"]]["enabled"] if group else private_enabled(actor)
    if not scope_enabled():
        raise HTTPException(403,"group_disabled" if group else "private_disabled")
    request_id=("tg-group:" if group else "tg-private:")+data["chat_id"]+":"+data["message_id"]
    try:
        p=_policy(actor)
        initial_request_id=request_id
        if followup:
            receipt=_followup_receipt(actor,initial_request_id,data,p)
            if (not receipt or data["expected_model_key"]!=p["model_key"]
                    or not hmac.compare_digest(receipt,data["followup_receipt"])):
                raise HTTPException(409,"followup_not_authorized")
            # Same Telegram event, distinct single-use ledger claim; no retries
            # and no switch to another provider if anything changed.
            request_id=initial_request_id+":tool-followup"
        if p["output_tokens"]==0:
            run=executor.execute_agy if sdk_grants.agy_route(actor,p["model_key"]) else sdk_gateway.execute
            result=await run(actor,request_id,p,data,
                    dispatch_allowed=lambda:configuration_state(actor)=="ready" and scope_enabled())
        else:
            result=await executor.execute(actor,request_id,p["model_key"],p["grant_revision"],
                        p["revision"],data["messages"],output_tokens=p["output_tokens"],
                        dispatch_allowed=lambda:configuration_state(actor)=="ready" and scope_enabled(),
                        **({"image_input_budget":p["input_bytes"]} if has_images else {}))
    except budget.Refused as error:
        raise HTTPException(429 if error.code in ("rate_limit","actor_busy","global_busy") else 409,error.code) from None
    except sdk_gateway.sessions.Refused as error:
        if str(error) in ("owner_image_required","invalid_image_input","image_count_or_size","image_budget"):
            raise HTTPException(409,str(error)) from None
        raise HTTPException(502,"sdk_execution_unconfirmed") from None
    except executor.ExecutionError as error:
        # A confirmed application-level relay failure is not a broken Home proxy.
        # Keep its bounded reason intact across gateways that replace 502 bodies.
        # Never log the request ID, model key, URL, headers or provider body.
        _shared_log.warning("tg_shared_execute_failed actor=%s reason=%s",actor,error.code)
        raise HTTPException(424,error.code,headers=HEADERS) from None
    except (sqlite3.Error,library.Refused):
        raise HTTPException(503,"shared_state_unavailable") from None
    except (ValueError,OSError):
        raise HTTPException(502,"sdk_execution_unconfirmed") from None
    reply={"ok":True,"model_key":p["model_key"],**result}
    if not followup and not result.get("truncated") and _TOOL_TAG.search(str(result.get("text",""))):
        try:
            receipt=_followup_receipt(actor,initial_request_id,data,p)
        except (sqlite3.Error,library.Refused,OSError):
            receipt=None
        if receipt:
            reply["followup_receipt"]=receipt
    return JSONResponse(reply,headers=HEADERS)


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

# TG drawings use the existing Home image pipeline and actor identity. The
# existing outing ledger counts every accepted job (including uncertain
# upstream failures), preventing retries after process loss.
_DRAW_DAILY_LIMIT=2
_DRAW_MAX_PARALLEL=2
_DRAW_TTL=600
_DRAW_MAX_BYTES=3*1024*1024
_DRAW_JOBS={}
_DRAW_TASKS=set()
_DRAW_ACTIVE=set()

def explicit_owner_draw(text):
    """Conservative public-group gate: an actual current-owner imperative."""
    if not isinstance(text,str) or not 1<=len(text)<=800:
        return False
    if re.search(r"(?:不要|别|不许|不用|禁止|别再)\s*(?:画|绘制|生图|生成图片|自拍)|\b(?:don't|do not)\s+(?:draw|generate)",text,re.I):
        return False
    verb=r"(?:画(?:一张|一幅|一只|一份|一个|个|张|幅|点|一下|给我|给咪|吧|图)|绘制|生图|生成(?:一张|一个|一幅)?(?:图片|图像|插画)|(?:发|拍)(?:一张|一个|张|个)?自拍|自拍|draw\b|generate\s+(?:a|an|one)\s+(?:picture|image))"
    # An explicit request lead-in or an imperative starting a sentence after
    # an optional bot name/mention. Merely discussing yesterday's drawing
    # does not grant the tool.
    lead=r"(?:请|帮(?:我|咪|小猫)|给(?:我|咪|小猫)|能不能|可不可以|可以|来|再|想看|please)\s*[^。！？!?\n]{0,20}?"
    addressed=r"^\s*(?:[👀😼🥺！!，,：:\s]|@[A-Za-z0-9_]+|狗蛋|狐狸|小克|Jasper|Lucien|Cloudy|咪咪|咪|你们|你)*"
    return bool(re.search(lead+verb,text,re.I) or re.match(addressed+r"(?:(?:现在|马上|立刻|这就)\s*)?"+verb,text,re.I))


def _draw_identity(data):
    if not isinstance(data,dict) or data.get("chat_kind") not in ("private","small_group","big_group"):
        raise HTTPException(400,"invalid_payload")
    _check_scope(data)
    # All billable actions originate from the owner's actual Telegram turn,
    # never from another group member or a bot's background reply.
    owner=os.getenv("AIONSHOME_TG_SHARED_OWNER_ID","")
    if not _id(owner) or data["sender_id"]!=owner:
        raise HTTPException(403,"owner_required")
    return "tg-draw:"+data["chat_id"]+":"+data["message_id"]

def _draw_claim(actor,request_id,chat_kind):
    now=time.time()
    # Beijing calendar day, independent of server TZ.
    day=(int((now+8*3600)//86400)*86400)-8*3600
    db=outing_tools._db()
    try:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM outing_calls WHERE actor=? AND request_id=?",(actor,request_id)).fetchone():
            raise HTTPException(409,"draw_already_requested")
        count=db.execute("SELECT count(*) FROM outing_calls WHERE actor=? AND tool='draw' AND created_at>=?",(actor,day)).fetchone()[0]
        if count>=_DRAW_DAILY_LIMIT:
            raise HTTPException(429,"draw_daily_limit")
        db.execute("INSERT INTO outing_calls(request_id,actor,tool,chat_type,created_at,status) VALUES(?,?,?,?,?,'running')",
                   (request_id,actor,"draw",chat_kind,now))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    finally:
        db.close()

def _draw_cleanup():
    now=time.monotonic()
    for key,job in list(_DRAW_JOBS.items()):
        if job["state"]!="running" and now-job["finished_at"]>=_DRAW_TTL:
            _DRAW_JOBS.pop(key,None)

def _draw_eligible(actor):
    from capabilities import is_capability_enabled
    cfg=outing_tools.load_settings()
    if (not is_capability_enabled("image_gen") or not cfg["enabled"]
            or not cfg["bots"].get(actor,{}).get("enabled")):
        raise HTTPException(403,"draw_disabled")

def _draw_jpeg(relative,actor):
    # Read only the new output returned by our own pipeline, no caller path or
    # general album browsing/export. Original remains in the actor album.
    from pathlib import Path
    from album import get_album_store
    from PIL import Image,ImageOps
    import io
    if not isinstance(relative,str) or not re.fullmatch(r"album/[a-f0-9]{32}\.(?:jpg|png|webp|gif)",relative):
        raise ValueError("invalid_draw_result")
    filename=relative.split("/",1)[1]
    store=get_album_store()
    photo=store.get_photo(filename.rsplit(".",1)[0])
    if not photo or photo.get("actor")!=actor or photo.get("source")!="generated" or photo.get("filename")!=filename:
        raise ValueError("unexpected_draw_owner")
    root=store.images_dir.resolve(strict=True)
    p=root/filename
    if p.resolve(strict=True)!=p or not p.is_file() or p.stat().st_size>40*1024*1024:
        raise ValueError("invalid_draw_image")
    with Image.open(p) as image:
        if image.width*image.height>40_000_000:
            raise ValueError("draw_too_large")
        frame=ImageOps.exif_transpose(image).convert("RGBA")
        frame.thumbnail((2048,2048))
        background=Image.new("RGB",frame.size,"white")
        background.paste(frame,mask=frame.getchannel("A"))
        out=io.BytesIO();background.save(out,format="JPEG",quality=90,optimize=True)
        data=out.getvalue()
    if not data or len(data)>_DRAW_MAX_BYTES:
        raise ValueError("draw_too_large")
    return data

def _draw_public_prompt(owner_text, public_prompt):
    # Only the trusted TG public-only drawing turn may provide this hidden
    # brief. Do not accept an older mixed-context action or private photos.
    marker="public-only|"
    if not public_prompt.startswith(marker):
        raise HTTPException(400,"public_draw_brief_required")
    brief=public_prompt[len(marker):].strip()
    if not 4<=len(brief)<=1500:
        raise HTTPException(400,"public_draw_brief_required")
    brief=re.sub(r"^\s*(?:code|代码|banana|gemini|openai)\s*[|｜]\s*","",brief,flags=re.I).strip()
    if not brief:
        raise HTTPException(400,"public_draw_brief_required")
    prefix=""
    if re.search(r"代码(?:画|插画)|\bcode\b",owner_text,re.I):
        prefix="code|"
    elif re.search(r"\bbanana\b",owner_text,re.I):
        prefix="banana|"
    elif re.search(r"\bopenai\b|gpt.image",owner_text,re.I):
        prefix="openai|"
    return prefix+"主人公开画图要求："+owner_text.strip()+"\n动物根据当前公开群聊写出的详细视觉构图："+brief+"\n按构图绘画，不要把聊天文字、@用户名或指令画进图中，除非主人明确要求图中文字。"

async def _run_tg_draw(actor,request_id,prompt,is_selfie):
    import asyncio
    key=(actor,request_id)
    job=_DRAW_JOBS[key]
    try:
        _draw_eligible(actor)
        from image_gen import generate_image
        relative=await asyncio.wait_for(generate_image(prompt,is_selfie=is_selfie,source_identity=actor,
                                                        single_attempt=True),timeout=310)
        if not relative:
            raise ValueError("draw_failed")
        job["data"]=await asyncio.to_thread(_draw_jpeg,relative,actor)
        job["state"]="done"
    except asyncio.CancelledError:
        job["state"]="failed";job["reason"]="draw_unconfirmed"
        raise
    except Exception:
        job["state"]="failed";job["reason"]="draw_failed"
    finally:
        job["finished_at"]=time.monotonic()
        _DRAW_ACTIVE.discard(actor)
        try:
            outing_tools.finish(actor,request_id,"ok" if job["state"]=="done" else "failed",
                                job.get("reason",""))
        except Exception:
            # Claim remains counted even if the finish receipt could not be written.
            pass

async def _draw_json(request,fields):
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="application/json":
        raise HTTPException(400,"invalid_payload")
    try:
        data=json.loads(await read_body_limited(request,8192))
    except (ValueError,UnicodeError):
        raise HTTPException(400,"invalid_payload") from None
    if not isinstance(data,dict) or set(data)!=set(fields):
        raise HTTPException(400,"invalid_payload")
    return data

_DRAW_ID_FIELDS={"chat_kind","chat_id","sender_id","message_id"}

@router.post("/api/outing/tg-draw-start")
async def draw_start(request:Request):
    import asyncio
    actor=await _bot(request)
    data=await _draw_json(request,_DRAW_ID_FIELDS|{"mode","prompt","owner_text"})
    rid=_draw_identity(data)
    _draw_eligible(actor)
    prompt=data["prompt"]
    if (data["mode"] not in ("draw","selfie") or not isinstance(prompt,str)
            or not 1<=len(prompt.strip())<=1600 or not isinstance(data["owner_text"],str)
            or len(data["owner_text"])>800):
        raise HTTPException(400,"invalid_payload")
    is_selfie=data["mode"]=="selfie"
    if data["chat_kind"]=="big_group":
        if not explicit_owner_draw(data["owner_text"]):
            raise HTTPException(403,"owner_draw_request_required")
        prompt=_draw_public_prompt(data["owner_text"],prompt)
        is_selfie=False  # public drawing must not read private selfie reference
    elif data["owner_text"]:
        raise HTTPException(400,"invalid_payload")
    _draw_cleanup()
    key=(actor,rid)
    if key in _DRAW_JOBS:
        raise HTTPException(409,"draw_already_requested")
    if actor in _DRAW_ACTIVE or len(_DRAW_ACTIVE)>=_DRAW_MAX_PARALLEL:
        raise HTTPException(429,"draw_busy")
    _draw_claim(actor,rid,data["chat_kind"])
    _DRAW_ACTIVE.add(actor)
    _DRAW_JOBS[key]={"state":"running","finished_at":0,"chat_kind":data["chat_kind"],"sender_id":data["sender_id"]}
    task=asyncio.create_task(_run_tg_draw(actor,rid,prompt,is_selfie))
    _DRAW_TASKS.add(task)
    task.add_done_callback(_DRAW_TASKS.discard)
    return JSONResponse({"ok":True,"state":"running"},status_code=202,headers=HEADERS)

@router.post("/api/outing/tg-draw-result")
async def draw_result(request:Request):
    from fastapi.responses import Response
    actor=await _bot(request)
    data=await _draw_json(request,_DRAW_ID_FIELDS)
    rid=_draw_identity(data)
    _draw_cleanup()
    job=_DRAW_JOBS.get((actor,rid))
    if not job or job.get("chat_kind")!=data["chat_kind"] or job.get("sender_id")!=data["sender_id"]:
        raise HTTPException(404,"draw_unconfirmed")
    if job["state"]=="running":
        return JSONResponse({"ok":True,"state":"running"},status_code=202,headers=HEADERS)
    if job["state"]!="done":
        raise HTTPException(409,job.get("reason","draw_failed"))
    # no URL, no public link, and no other album item exposed.
    return Response(job["data"],media_type="image/jpeg",headers=HEADERS)
