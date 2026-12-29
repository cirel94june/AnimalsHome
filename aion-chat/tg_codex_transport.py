"""Strict private-TG Codex App Server protocol adapter, internal only.

A future trusted runtime supervisor must supply an isolated process and an
admission callback (including current account/route and spending checks).
No default process launcher, no public API, no implicit credentials, no
automatic retries. This is intentionally not wired to the household CLI.
The supervisor owns process-group cleanup and actual resource enforcement.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import tg_codex_session as sessions

MAX_LINE = 1024*1024
MAX_REPLY_BYTES = 128*1024
MAX_EVENTS = 4096
TIMEOUT = 85  # Leave time for confirmed local teardown and the TG HTTP response.
USAGE_KEYS = ("inputTokens","outputTokens","cachedInputTokens","reasoningOutputTokens")

class Refused(ValueError):
    pass


_log = logging.getLogger(__name__)
_SAFE_FAILURE_REASONS = frozenset(["invalid_usage","request_too_large","event_limit","response_limit","invalid_response","server_request_refused","remote_control_not_disabled","configuration_warning","rpc_failed","unexpected_setup_event","invalid_plan","model_mismatch","runtime_not_ready","runtime_admission_refused","thread_configuration_mismatch","thread_not_ephemeral","thread_mismatch","admission_refused","turn_mismatch","unexpected_rpc","event_scope_mismatch","invalid_text","reply_too_large","tool_or_unknown_item","reply_mismatch","turn_failed","empty_reply","unexpected_event","timeout","transport_failed"])


def _error_class(value):
    """Return only a fixed category, never native error text or payload."""
    if not isinstance(value,dict) or not isinstance(value.get("message"),str):
        return "unknown"
    message=value["message"][:2048].lower()
    if any(s in message for s in ("unauthorized","authentication","token expired","invalid token","401","403","sign in","login")):
        return "auth"
    if any(s in message for s in ("rate limit","quota","usage limit","429","capacity")):
        return "quota"
    if "model" in message and any(s in message for s in ("not found","not supported","unavailable","invalid","unknown","does not exist")):
        return "model_unavailable"
    if any(s in message for s in ("connection","network","dns","timed out","timeout","tls","failed to connect","stream disconnected")):
        return "network"
    if any(s in message for s in ("invalid param","invalid request","unsupported","deserialize")):
        return "protocol"
    if any(s in message for s in ("sandbox","permission","approval")):
        return "permission"
    return "unknown"


@dataclass(frozen=True)
class Result:
    text: str = field(repr=False)
    thread_id: str = field(repr=False)
    thread_total: dict | None = field(repr=False)


def _ident(value):
    return isinstance(value,str) and sessions.THREAD.fullmatch(value) is not None


def _usage(value):
    if not isinstance(value,dict):
        raise Refused("invalid_usage")
    safe={}
    for key in USAGE_KEYS:
        if key in value:
            n=value[key]
            if type(n) is not int or not 0<=n<=10**9:
                raise Refused("invalid_usage")
            safe[key]=n
    if not {"inputTokens","outputTokens"}<=set(safe):
        raise Refused("invalid_usage")
    return safe


class _Protocol:
    def __init__(self, process):
        self.process=process
        self.events=0
        self.pending=[]
        self.error_class="none"
        self.bound_thread=None

    async def write(self, payload):
        raw=json.dumps(payload,ensure_ascii=False,separators=(",",":")).encode("utf-8")
        if len(raw)>MAX_LINE:
            raise Refused("request_too_large")
        self.process.stdin.write(raw+b"\n")
        await self.process.stdin.drain()

    async def read(self):
        self.events+=1
        if self.events>MAX_EVENTS:
            raise Refused("event_limit")
        raw=await self.process.stdout.readline()
        if not raw or len(raw)>MAX_LINE:
            raise Refused("response_limit")
        try:
            value=json.loads(raw)
        except (ValueError,UnicodeError):
            raise Refused("invalid_response") from None
        if not isinstance(value,dict):
            raise Refused("invalid_response")
        # Never answer server-initiated approval, tool, or other requests.
        if "method" in value and "id" in value:
            raise Refused("server_request_refused")
        return value

    @staticmethod
    def metadata(msg):
        method=msg.get("method")
        p=msg.get("params")
        if method=="remoteControl/status/changed":
            if not isinstance(p,dict) or p.get("status")!="disabled":
                raise Refused("remote_control_not_disabled")
            return True
        if method=="configWarning":
            # Observed with the authentic pinned CLI: it uses its bundled
            # bubblewrap. This warning alone is not a sandbox attestation.
            # Do not ignore unknown configuration or permission warnings.
            if not isinstance(p,dict) or not isinstance(p.get("summary"),str) or not p["summary"].startswith("Codex could not find bubblewrap on PATH."):
                raise Refused("configuration_warning")
            return True
        return method in ("account/rateLimits/updated","account/updated")

    def late_thread_metadata(self,msg):
        """The native CLI may send thread/started after thread/start returned.
        Accept only the previously verified thread and one known warning that
        explicitly means disabled code mode; never enable tools or another model.
        """
        method=msg.get("method")
        if method not in ("thread/started","warning") or self.bound_thread is None:
            return False
        tid,model=self.bound_thread
        params=msg.get("params")
        if not isinstance(params,dict):
            raise Refused("event_scope_mismatch")
        if method=="thread/started":
            thread=params.get("thread")
            if (not isinstance(thread,dict) or thread.get("id")!=tid
                    or thread.get("model",model) not in (None,model)
                    or thread.get("modelProvider","openai") not in (None,"openai")):
                raise Refused("event_scope_mismatch")
            return True
        # Codex 0.177.1 emits this on a text-only turn when its optional code
        # mode host is absent. It states that code mode stays fail-closed.
        known=("Code Mode is unavailable because failed to spawn code-mode host "
               "/opt/animalshome-tg-codex/bin/codex-code-mode-host: host executable was not found. "
               "Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`.")
        if params.get("threadId")!=tid or params.get("message")!=known:
            raise Refused("configuration_warning")
        return True

    async def request(self, rid, method, params):
        await self.write({"id":rid,"method":method,"params":params})
        while True:
            msg=await self.read()
            if "id" in msg:
                if type(msg["id"]) is not int or msg["id"]!=rid or msg.get("error"):
                    self.error_class=_error_class(msg.get("error"))
                    raise Refused("rpc_failed")
                if not isinstance(msg.get("result"),dict):
                    raise Refused("invalid_response")
                return msg["result"]
            if self.metadata(msg) or self.late_thread_metadata(msg):
                continue
            name=msg.get("method")
            if name=="error":
                params=msg.get("params")
                self.error_class=_error_class(params.get("error") if isinstance(params,dict) else None)
            if name in ("thread/started","thread/status/changed") and method in ("thread/start","thread/resume"):
                continue
            # Real app-server may emit turn notifications before its RPC
            # response. Keep them in order and apply the same scope and
            # item validation after the authoritative turn ID arrives.
            if method=="turn/start" and name in (
                "turn/started","turn/completed","thread/status/changed",
                "item/started","item/completed","item/agentMessage/delta",
                "thread/tokenUsage/updated","item/reasoning/summaryTextDelta",
                "item/reasoning/summaryPartAdded"):
                self.pending.append(msg)
                continue
            raise Refused("unexpected_setup_event")


async def execute(plan, *, model, cwd, isolated_process, check_runtime, authorize_turn):
    """Run one protocol turn through a trusted, already-isolated supervisor.

    isolated_process is an async context-manager factory, not a path or a
    caller-selected command. It MUST stop/reap the process before exiting,
    even on cancellation. authorize_turn is a synchronous, one-use admission
    guard run immediately before turn/start. check_runtime is a separate,
    side-effect-free current authorization check before process and thread
    setup. No automatic resume fallback.
    This adapter bounds visible output bytes, not upstream output tokens.
    """
    if not isinstance(plan,sessions.Plan) or not isinstance(model,str) or not model.strip() or len(model)>200:
        raise Refused("invalid_plan")
    if plan.model!=model:
        raise Refused("model_mismatch")
    if not isinstance(cwd,str) or not cwd.startswith("/") or not callable(authorize_turn) or not callable(check_runtime):
        raise Refused("runtime_not_ready")
    if check_runtime() is not True:
        raise Refused("runtime_admission_refused")
    phase="runner_start"
    rpc=None
    try:
        async with asyncio.timeout(TIMEOUT):
            async with isolated_process() as process:
                rpc=_Protocol(process)
                phase="initialize"
                await rpc.request(1,"initialize",{"clientInfo":{"name":"animalshome_tg_private","version":"1.0"}})
                await rpc.write({"method":"initialized","params":{}})
                if check_runtime() is not True:
                    raise Refused("runtime_admission_refused")
                phase="thread_setup"
                params={"model":model,"cwd":cwd,"approvalPolicy":"never","sandbox":"read-only"}
                if plan.resume_thread_id:
                    result=await rpc.request(2,"thread/resume",{**params,"threadId":plan.resume_thread_id,"excludeTurns":True})
                else:
                    result=await rpc.request(2,"thread/start",{**params,"ephemeral":True})
                sandbox=result.get("sandbox")
                if (result.get("model")!=model or result.get("modelProvider")!="openai"
                        or result.get("approvalPolicy")!="never"
                        or not isinstance(sandbox,dict) or sandbox.get("type")!="readOnly"
                        or sandbox.get("networkAccess") is not False):
                    raise Refused("thread_configuration_mismatch")
                thread=result.get("thread")
                if not plan.resume_thread_id and (not isinstance(thread,dict) or thread.get("ephemeral") is not True):
                    raise Refused("thread_not_ephemeral")
                tid=thread.get("id") if isinstance(thread,dict) else None
                if not _ident(tid) or (plan.resume_thread_id and tid!=plan.resume_thread_id):
                    raise Refused("thread_mismatch")
                rpc.bound_thread=(tid,model)
                # The actual trusted runtime must also enforce the selected
                # model/provider and output budget. Do not equate this with
                # upstream token-cap support.
                phase="admission"
                if authorize_turn() is not True:
                    raise Refused("admission_refused")
                # Any early events remain untrusted until the returned
                # authoritative thread and turn IDs have been checked.
                phase="turn_start"
                result=await rpc.request(3,"turn/start",{"threadId":tid,"input":[{"type":"text","text":plan.prompt}],"summary":"none"})
                turn=result.get("turn")
                turn_id=turn.get("id") if isinstance(turn,dict) else None
                if not _ident(turn_id):
                    raise Refused("turn_mismatch")
                phase="turn_events"
                chunks=[];size=0;total=None;final=None;item_id=None
                while True:
                    msg=rpc.pending.pop(0) if rpc.pending else await rpc.read()
                    if "id" in msg:
                        raise Refused("unexpected_rpc")
                    method=msg.get("method");p=msg.get("params")
                    if method=="error":
                        rpc.error_class=_error_class(p.get("error") if isinstance(p,dict) else None)
                    if rpc.metadata(msg) or rpc.late_thread_metadata(msg):
                        continue
                    # Completion may carry the turn ID in the nested turn
                    # object; no other event may omit its explicit turn ID.
                    if not isinstance(p,dict) or p.get("threadId")!=tid:
                        raise Refused("event_scope_mismatch")
                    if method=="thread/status/changed":
                        continue
                    if method in ("turn/completed","turn/started"):
                        if "turnId" in p and p["turnId"]!=turn_id:
                            raise Refused("event_scope_mismatch")
                    elif p.get("turnId")!=turn_id:
                        raise Refused("event_scope_mismatch")
                    if method=="item/agentMessage/delta":
                        delta=p.get("delta");iid=p.get("itemId")
                        if not _ident(iid) or (item_id is not None and iid!=item_id) or final is not None or not isinstance(delta,str):
                            raise Refused("invalid_text")
                        item_id=iid
                        size+=len(delta.encode("utf-8"))
                        if size>MAX_REPLY_BYTES:
                            raise Refused("reply_too_large")
                        chunks.append(delta)
                    elif method in ("item/started","item/completed"):
                        item=p.get("item")
                        if not isinstance(item,dict) or item.get("type") not in ("agentMessage","reasoning","userMessage"):
                            raise Refused("tool_or_unknown_item")
                        if method=="item/completed" and item["type"]=="agentMessage":
                            text=item.get("text");iid=item.get("id")
                            if not _ident(iid) or (item_id is not None and iid!=item_id) or final is not None or not isinstance(text,str):
                                raise Refused("invalid_text")
                            if len(text.encode("utf-8"))>MAX_REPLY_BYTES or not text.startswith("".join(chunks)):
                                raise Refused("reply_mismatch")
                            item_id=iid;final=text
                    elif method=="thread/tokenUsage/updated":
                        usage=p.get("tokenUsage")
                        total=_usage(usage.get("total") if isinstance(usage,dict) else None)
                    elif method=="turn/started":
                        turn=p.get("turn")
                        if not isinstance(turn,dict) or turn.get("id")!=turn_id:
                            raise Refused("turn_mismatch")
                    elif method in ("item/reasoning/summaryTextDelta","item/reasoning/summaryPartAdded"):
                        continue
                    elif method=="turn/completed":
                        turn=p.get("turn")
                        if not isinstance(turn,dict) or turn.get("id")!=turn_id or turn.get("status")!="completed":
                            rpc.error_class=_error_class(turn.get("error") if isinstance(turn,dict) else None)
                            raise Refused("turn_failed")
                        if not isinstance(final,str) or not final.strip():
                            raise Refused("empty_reply")
                        phase="cleanup"
                        return Result(final,tid,total)
                    else:
                        raise Refused("unexpected_event")
    except TimeoutError:
        _log.warning("TG_CODEX_FAILURE phase=%s reason=timeout native=%s",phase,rpc.error_class if rpc else "none")
        raise Refused("timeout") from None
    except (OSError,ValueError,UnicodeError) as error:
        # Local Refused messages are fixed literals; never print foreign errors.
        reason=str(error) if isinstance(error,Refused) else "transport_failed"
        if reason not in _SAFE_FAILURE_REASONS:
            reason="transport_failed"
        _log.warning("TG_CODEX_FAILURE phase=%s reason=%s native=%s",phase,reason,rpc.error_class if rpc else "none")
        if isinstance(error,Refused):
            raise
        raise Refused("transport_failed") from None
