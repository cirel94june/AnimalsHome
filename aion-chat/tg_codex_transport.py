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
from dataclasses import dataclass, field

import tg_codex_session as sessions

MAX_LINE = 1024*1024
MAX_REPLY_BYTES = 128*1024
MAX_EVENTS = 4096
TIMEOUT = 85  # Leave time for confirmed local teardown and the TG HTTP response.
USAGE_KEYS = ("inputTokens","outputTokens","cachedInputTokens","reasoningOutputTokens")

class Refused(ValueError):
    pass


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

    async def request(self, rid, method, params):
        await self.write({"id":rid,"method":method,"params":params})
        while True:
            msg=await self.read()
            if "id" in msg:
                if type(msg["id"]) is not int or msg["id"]!=rid or msg.get("error"):
                    raise Refused("rpc_failed")
                if not isinstance(msg.get("result"),dict):
                    raise Refused("invalid_response")
                return msg["result"]
            if self.metadata(msg):
                continue
            name=msg.get("method")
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
    try:
        async with asyncio.timeout(TIMEOUT):
            async with isolated_process() as process:
                rpc=_Protocol(process)
                await rpc.request(1,"initialize",{"clientInfo":{"name":"animalshome_tg_private","version":"1.0"}})
                await rpc.write({"method":"initialized","params":{}})
                if check_runtime() is not True:
                    raise Refused("runtime_admission_refused")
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
                # The actual trusted runtime must also enforce the selected
                # model/provider and output budget. Do not equate this with
                # upstream token-cap support.
                if authorize_turn() is not True:
                    raise Refused("admission_refused")
                # Any early events remain untrusted until the returned
                # authoritative thread and turn IDs have been checked.
                result=await rpc.request(3,"turn/start",{"threadId":tid,"input":[{"type":"text","text":plan.prompt}],"summary":"none"})
                turn=result.get("turn")
                turn_id=turn.get("id") if isinstance(turn,dict) else None
                if not _ident(turn_id):
                    raise Refused("turn_mismatch")
                chunks=[];size=0;total=None;final=None;item_id=None
                while True:
                    msg=rpc.pending.pop(0) if rpc.pending else await rpc.read()
                    if "id" in msg:
                        raise Refused("unexpected_rpc")
                    method=msg.get("method");p=msg.get("params")
                    if rpc.metadata(msg):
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
                            raise Refused("turn_failed")
                        if not isinstance(final,str) or not final.strip():
                            raise Refused("empty_reply")
                        return Result(final,tid,total)
                    else:
                        raise Refused("unexpected_event")
    except TimeoutError:
        raise Refused("timeout") from None
    except (OSError,ValueError,UnicodeError) as error:
        if isinstance(error,Refused):
            raise
        raise Refused("transport_failed") from None
