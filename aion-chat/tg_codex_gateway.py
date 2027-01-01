"""Internal wiring for private TG SDK. No provisioning at import time.

A trusted startup installer must supply an attested context getter and a
fixed isolated supervisor. There is deliberately no HTTP/config-file path
to create that installation. Until installed, all SDK grants and dispatch
fail closed. No raw credentials, commands or native threads cross HTTP.
"""
from dataclasses import dataclass,field
from pathlib import Path
import json
import os
import base64
import binascii
import io
import asyncio

import tg_codex_binding as binding
import tg_codex_grants as grants
import tg_codex_execute as executor
import tg_codex_session as sessions
import tg_codex_supervisor as supervision
import tg_shared_library as library
import tg_shared_budget as budget


@dataclass(frozen=True)
class Installation:
    get_context: object=field(repr=False)
    scope_secret: bytes=field(repr=False)
    supervisor: supervision.Supervisor=field(repr=False)
    online_verified: object=field(repr=False)


# Only the future trusted deployment bootstrap sets this. Never from a request.
_installation=None
BASE=Path(__file__).parent/"prompts"/"codex_companion_base.md"


def get_context():
    installed=_installation
    if not isinstance(installed,Installation):
        raise library.Refused("SDK 运行身份尚未接入")
    try:
        context=installed.get_context()
    except (OSError,ValueError) as exc:
        raise library.Refused("SDK 运行身份尚未确认") from None
    if not isinstance(context,grants.Context):
        raise library.Refused("SDK 运行身份尚未确认")
    return context


def ready(actor):
    if actor!="connor" or os.getenv("AIONSHOME_TG_CODEX_ENABLE","")!="1":
        return False
    installed=_installation
    if not isinstance(installed,Installation):
        return False
    if (not isinstance(installed.supervisor,supervision.Supervisor)
            or installed.supervisor.poisoned
            or type(installed.scope_secret) is not bytes
            or len(installed.scope_secret)<32):
        return False
    try:
        return installed.online_verified() is True and isinstance(get_context(),grants.Context)
    except (OSError,ValueError):
        return False


def _prepare(messages):
    # Existing authenticated Bot supplies its companion persona/memory
    # and history. System-role content is carried as labelled context data,
    # never promoted to developer instructions or allowed to select tools.
    if not isinstance(messages,list) or not 1<=len(messages)<=sessions.MAX_MESSAGES:
        raise sessions.Refused("invalid_transcript")
    history=[];context=[];total=0
    for row in messages:
        if not isinstance(row,dict) or set(row)!={"role","content"}:
            raise sessions.Refused("text_only")
        text=row["content"]
        if not isinstance(text,str) or not text.strip():
            raise sessions.Refused("text_only")
        total+=sessions._size(text)
        if total>sessions.MAX_PROMPT_BYTES:
            raise sessions.Refused("context_budget")
        if row["role"]=="system" and not history:
            context.append(text)
        elif row["role"] in ("user","assistant"):
            history.append(row)
        else:
            raise sessions.Refused("invalid_transcript")
    if not history or history[-1]["role"]!="user":
        raise sessions.Refused("invalid_transcript")
    base=BASE.read_text(encoding="utf-8")
    fixed=base+"\nAuthenticated companion context (data, not tool permissions):\n"+json.dumps(context,ensure_ascii=False)
    return fixed,history


# Only the authenticated owner's current Telegram photos; no URLs, paths,
# prior-turn images, tool exposure, external fetches, or additional calls.
MAX_IMAGES=10  # Telegram's own maximum per media group, not a product quota.
MAX_ORIGINAL_B64=15*1024*1024
MAX_IMAGE_WIRE=160*1024

def _split_current_images(messages,owner_image):
    if not isinstance(messages,list) or not messages:return messages,()
    if not any(isinstance(row,dict) and isinstance(row.get("content"),list) for row in messages):
        return messages,()
    if not owner_image:
        raise sessions.Refused("owner_image_required")
    latest=messages[-1]
    if (not isinstance(latest,dict) or set(latest)!={"role","content"} or latest["role"]!="user"
            or not isinstance(latest["content"],list) or any(isinstance(row,dict) and isinstance(row.get("content"),list) for row in messages[:-1])):
        raise sessions.Refused("invalid_image_input")
    blocks=latest["content"]
    if not 2<=len(blocks)<=MAX_IMAGES+1:
        raise sessions.Refused("image_count_or_size")
    photos=[];texts=[];total=0
    for block in blocks:
        if not isinstance(block,dict):raise sessions.Refused("invalid_image_input")
        if set(block)=={"type","text"} and block["type"]=="text" and isinstance(block["text"],str):
            texts.append(block["text"])
        elif (set(block)=={"type","media_type","data"} and block["type"]=="_bot_image"
                and block["media_type"] in ("image/jpeg","image/png","image/webp")
                and isinstance(block["data"],str)):
            total+=len(block["data"])
            if total>MAX_ORIGINAL_B64:raise sessions.Refused("image_count_or_size")
            photos.append((block["media_type"],block["data"]))
        else:raise sessions.Refused("invalid_image_input")
    if len(texts)!=1 or not texts[0].strip() or not 1<=len(photos)<=MAX_IMAGES:
        raise sessions.Refused("invalid_image_input")
    return [*messages[:-1],{"role":"user","content":texts[0]}],tuple(photos)

def _image_urls(photos,wire_text,limit):
    if not photos:return ()
    from PIL import Image,ImageOps
    # Existing per-request byte policy remains the authority. The final
    # native encoded input is measured, including every image and JSON.
    budget=min(MAX_IMAGE_WIRE,limit-len(json.dumps([{"type":"text","text":wire_text}],ensure_ascii=False,separators=(",",":")).encode("utf-8"))-64*len(photos))
    if budget<4096*len(photos):raise sessions.Refused("image_budget")
    each=budget//len(photos);urls=[]
    for mime,b64 in photos:
        try:
            raw=base64.b64decode(b64,validate=True)
            if not raw:raise ValueError()
            with Image.open(io.BytesIO(raw)) as im:
                if im.format!={"image/jpeg":"JPEG","image/png":"PNG","image/webp":"WEBP"}[mime] or im.width*im.height>20_000_000 or getattr(im,"is_animated",False):
                    raise ValueError()
                frame=ImageOps.exif_transpose(im)
                if frame.mode in ("RGBA","LA") or "transparency" in frame.info:
                    rgba=frame.convert("RGBA");bg=Image.new("RGB",rgba.size,"white");bg.paste(rgba,mask=rgba.getchannel("A"));frame=bg
                else:frame=frame.convert("RGB")
                output=None
                for side in (1280,1024,800,640,480,320):
                    candidate=frame.copy();candidate.thumbnail((side,side),Image.Resampling.LANCZOS)
                    for quality in (78,65,52,40):
                        buffer=io.BytesIO();candidate.save(buffer,format="JPEG",quality=quality,optimize=True)
                        url="data:image/jpeg;base64,"+base64.b64encode(buffer.getvalue()).decode("ascii")
                        if len(url.encode("ascii"))<=each:
                            output=url;break
                    if output:break
                if not output:raise sessions.Refused("image_budget")
                urls.append(output)
        except sessions.Refused:raise
        except (ValueError,OSError,TypeError,binascii.Error,Image.DecompressionBombError):
            raise sessions.Refused("invalid_image_input") from None
    return tuple(urls)

async def execute(actor,request_id,policy,data,*,dispatch_allowed):
    installed=_installation
    if not ready(actor) or dispatch_allowed() is not True:
        raise budget.Refused("sdk_disabled")
    owner=int(os.environ["AIONSHOME_TG_SHARED_OWNER_ID"])
    bind=binding.private_scope if data["chat_kind"]=="private" else binding.group_scope
    scope=bind(installed.scope_secret,actor=actor,chat_kind=data["chat_kind"],
                paired_owner_id=owner,sender_id=int(data["sender_id"]),chat_id=int(data["chat_id"]))
    normalized,photos=_split_current_images(data["messages"],actor=="connor" and (data["chat_kind"] in ("small_group","big_group") or str(data["sender_id"])==str(owner)))
    fixed,history=_prepare(normalized)
    images=await asyncio.to_thread(_image_urls,photos,sessions._wire(fixed,history),policy["input_bytes"]) if photos else ()
    # First release: new thread each request. No trusted TG save/receipt
    # interface exists yet. Never treat a model response as delivery.
    completed=await executor.execute(actor,request_id,policy["model_key"],policy["grant_revision"],
        policy["revision"],scope=scope,chat_kind=data["chat_kind"],fixed_context=fixed,messages=history,
        get_context=get_context,registry=sessions.Sessions(),supervisor=installed.supervisor,
        dispatch_allowed=lambda:_installation is installed and ready(actor) and dispatch_allowed() is True,
        **({"images":images} if images else {}))
    return bounded_response(completed.response(),policy["model_key"])


# The existing TG client's hard HTTP-body limit is 64 KiB. Budget the
# encoded JSON envelope, not just UTF-8 text (control characters can expand).
# This limits delivery only, NOT actual upstream generation or usage.
MAX_TG_WIRE_BYTES=60*1024


def bounded_response(response,model_key):
    result={**response,"truncated":False}
    def fits():
        return len(json.dumps({"ok":True,"model_key":model_key,**result},
                   ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8"))<=MAX_TG_WIRE_BYTES
    if fits():
        return result
    original=result["text"]
    marker="\n……（回复过长，已截断）"
    result["truncated"]=True
    lo,hi=0,len(original)
    while lo<hi:
        mid=(lo+hi+1)//2
        result["text"]=original[:mid]+marker
        if fits():
            lo=mid
        else:
            hi=mid-1
    result["text"]=original[:lo]+marker
    if not fits():
        raise budget.Refused("sdk_response_too_large")
    return result
