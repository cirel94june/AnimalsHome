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


async def execute(actor,request_id,policy,data,*,dispatch_allowed):
    installed=_installation
    if not ready(actor) or dispatch_allowed() is not True:
        raise budget.Refused("sdk_disabled")
    owner=int(os.environ["AIONSHOME_TG_SHARED_OWNER_ID"])
    bind=binding.private_scope if data["chat_kind"]=="private" else binding.group_scope
    scope=bind(installed.scope_secret,actor=actor,chat_kind=data["chat_kind"],
                paired_owner_id=owner,sender_id=int(data["sender_id"]),chat_id=int(data["chat_id"]))
    fixed,history=_prepare(data["messages"])
    # First release: new thread each request. No trusted TG save/receipt
    # interface exists yet. Never treat a model response as delivery.
    completed=await executor.execute(actor,request_id,policy["model_key"],policy["grant_revision"],
        policy["revision"],scope=scope,chat_kind=data["chat_kind"],fixed_context=fixed,messages=history,
        get_context=get_context,registry=sessions.Sessions(),supervisor=installed.supervisor,
        dispatch_allowed=lambda:_installation is installed and ready(actor) and dispatch_allowed() is True)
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
