"""Internal, one-attempt text relay adapter. No public endpoint.

Only trusted server callers may invoke this with an authenticated actor,
stable request ID and assembled context. The caller must enforce the current
TG selection and chat scope before calling. The budget policy binds the
exact granted route. SDKs, tools and streaming are not enabled here; authenticated current-owner photos use the existing image encoder.
"""
from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import urlsplit

import httpx
from cache_read_usage import reported_cache_read
import relay_models
import relay_protocol
import tg_shared_library as library
import tg_shared_budget as budget

_relay_log=logging.getLogger(__name__)

TOTAL_SECONDS = 120
MAX_MESSAGES = 256
MAX_REPLY_BYTES = 512 * 1024


class ExecutionError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _prepare(auth, messages, output_tokens, *, image_input_budget=None):
    cfg = auth.snapshot
    protocol = cfg.get("protocol", "openai")
    if protocol not in ("openai","anthropic") or cfg.get("provider") != "custom_openai":
        raise ExecutionError("unsupported_protocol")
    if not isinstance(messages,list) or not 1 <= len(messages) <= MAX_MESSAGES:
        raise ExecutionError("invalid_messages")
    budget._int(output_tokens,1,budget.MAX_OUTPUT_TOKENS)
    photos=()
    if image_input_budget is not None:
        from tg_codex_gateway import _split_current_images
        messages,photos=_split_current_images(messages,True)
    cleaned=[]
    chars=0
    for message in messages:
        if not isinstance(message,dict) or set(message) != {"role","content"}:
            raise ExecutionError("text_only")
        role, text = message["role"],message["content"]
        if role not in ("system","user","assistant") or not isinstance(text,str) or not text.strip():
            raise ExecutionError("text_only")
        chars += len(text)
        if chars > budget.MAX_INPUT_BYTES:
            raise ExecutionError("input_too_large")
        cleaned.append({"role":role,"content":text})
    if cleaned[-1]["role"] != "user":
        raise ExecutionError("invalid_messages")
    base = cfg["base_url"]
    try:
        # Keep the existing saved relay prefix. Reject protocol mismatch,
        # escaped paths and path navigation rather than guess another route.
        parsed = urlsplit(base)
        if (parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.port not in (None,443) or parsed.query or parsed.fragment
                or "%" in parsed.path or chr(92) in parsed.path
                or any(x in (".","..") for x in parsed.path.split("/"))
                or (protocol=="openai" and parsed.path.endswith("/messages"))
                or (protocol=="anthropic" and parsed.path.endswith("/chat/completions"))):
            raise ValueError()
        url = relay_protocol.protocol_url(base,protocol)
        if url.scheme!="https" or url.port not in (None,443) or url.host!=httpx.URL(base).host:
            raise ValueError()
    except (ValueError,httpx.InvalidURL,relay_models.RelayModelsError):
        raise ExecutionError("unsupported_address") from None
    if protocol=="anthropic":
        payload=relay_protocol.native_payload(cleaned,cfg["model"],max_tokens=output_tokens)
        payload["stream"]=False
    else:
        payload={"model":cfg["model"],"messages":cleaned,"max_tokens":output_tokens,"stream":False}
    try:
        wire=json.dumps(payload,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")
    except (ValueError,UnicodeError):
        raise ExecutionError("invalid_messages") from None
    if photos:
        if cfg.get("vision") is not True:raise ExecutionError("image_route_unsupported")
        from tg_codex_gateway import _image_urls
        limit=min(image_input_budget,budget.MAX_INPUT_BYTES)
        # Existing final-body byte policy includes these encoded photos.
        # No extra upstream call, no URL fetch, no alternate model.
        urls=_image_urls(photos,"",limit-len(wire)-128*len(photos))
        cleaned[-1]={"role":"user","content":[{"type":"text","text":cleaned[-1]["content"]},
                         *[{"type":"image_url","image_url":{"url":u}} for u in urls]]}
        if protocol=="anthropic":
            payload=relay_protocol.native_payload(cleaned,cfg["model"],max_tokens=output_tokens)
            payload["stream"]=False
        else:
            payload={"model":cfg["model"],"messages":cleaned,"max_tokens":output_tokens,"stream":False}
        wire=json.dumps(payload,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")
        if len(wire)>limit:raise ExecutionError("image_budget")
    if len(wire)>budget.MAX_INPUT_BYTES:
        raise ExecutionError("input_too_large")
    return url,protocol,wire


def _client():
    # HTTPX default transport retries=0; no environment proxy or redirects.
    return httpx.AsyncClient(timeout=TOTAL_SECONDS,follow_redirects=False,trust_env=False,
                             transport=httpx.AsyncHTTPTransport(retries=0,trust_env=False))


async def _response(response):
    status=response.status_code
    if status != 200:
        _relay_log.warning("tg_shared_upstream_http status=%d",status)
        code = ("authorization_failed" if status in (401,403) else
                "payment_required" if status==402 else "rate_limited" if status==429 else
                "model_or_endpoint_missing" if status==404 else
                "redirect_refused" if 300<=status<400 else "upstream_error")
        raise ExecutionError(code)
    if response.headers.get("content-encoding","identity").strip().lower() not in ("","identity"):
        raise ExecutionError("unsupported_encoding")
    length=response.headers.get("content-length","")
    if length.isdigit() and int(length)>MAX_REPLY_BYTES:
        raise ExecutionError("response_too_large")
    chunks=[]
    size=0
    async for chunk in response.aiter_raw():
        size+=len(chunk)
        if size>MAX_REPLY_BYTES:
            raise ExecutionError("response_too_large")
        chunks.append(chunk)
    try:
        data=json.loads(b"".join(chunks))
    except (ValueError,UnicodeError):
        raise ExecutionError("invalid_response") from None
    if not isinstance(data,dict) or data.get("error"):
        raise ExecutionError("upstream_error")
    return data


def _result(data,protocol):
    if protocol=="anthropic":
        blocks=data.get("content")
        reason=data.get("stop_reason")
        if (not isinstance(blocks,list) or any(not isinstance(x,dict) or x.get("type") not in
                ("text","thinking","redacted_thinking") for x in blocks)
                or reason not in ("end_turn","max_tokens","stop_sequence")):
            raise ExecutionError("unsupported_response")
        text="".join(x["text"] for x in blocks if x.get("type")=="text" and isinstance(x.get("text"),str))
        truncated=reason=="max_tokens"
    else:
        choices=data.get("choices")
        if not isinstance(choices,list) or len(choices)!=1 or not isinstance(choices[0],dict):
            raise ExecutionError("invalid_response")
        choice=choices[0]
        msg=choice.get("message")
        if (not isinstance(msg,dict) or msg.get("tool_calls") or msg.get("function_call")
                or choice.get("finish_reason") not in ("stop","length")
                or not isinstance(msg.get("content"),str)):
            raise ExecutionError("unsupported_response")
        text=msg["content"]
        truncated=choice["finish_reason"]=="length"
    if not text.strip():
        raise ExecutionError("empty_response")
    # Only explicitly reported numeric usage; no token estimate treated as actual.
    usage=data.get("usage")
    names=("input_tokens","output_tokens","cache_read_input_tokens","cache_creation_input_tokens") if protocol=="anthropic" else ("prompt_tokens","completion_tokens","total_tokens")
    safe={k:usage[k] for k in names if isinstance(usage,dict) and type(usage.get(k)) is int and 0<=usage[k]<=10**9}
    if protocol=="openai" and isinstance(usage,dict):
        cached=reported_cache_read(usage,max_tokens=10**9,ints_only=True)
        if cached is not None and ("prompt_tokens" not in safe or cached<=safe["prompt_tokens"]):
            safe["cached_tokens"]=cached
    return {"text":text,"truncated":truncated,"reported_usage":safe}


async def execute(actor,request_id,model_key,grant_revision,policy_revision,messages,*,output_tokens,dispatch_allowed=None,image_input_budget=None):
    """No automatic retries, alternate models, extra tools or implicit calls.
    Never accept URL/key/protocol or user-supplied token counts from clients.
    A future authenticated handler must own request IDs and selection checks.
    """
    auth=budget._authorize(actor,model_key,grant_revision)
    if image_input_budget is None:
        url,protocol,wire=_prepare(auth,messages,output_tokens)
    else:
        url,protocol,wire=await asyncio.to_thread(_prepare,auth,messages,output_tokens,image_input_budget=image_input_budget)
    with budget.execution_lease(actor) as lease:
        return await _execute_leased(actor,request_id,model_key,grant_revision,
                    policy_revision,output_tokens,dispatch_allowed,auth,url,protocol,wire,lease)


async def _execute_leased(actor,request_id,model_key,grant_revision,policy_revision,
                          output_tokens,dispatch_allowed,auth,url,protocol,wire,lease):
    admission=budget.claim(actor,request_id,model_key,grant_revision,policy_revision,
                           input_bytes=len(wire),output_tokens=output_tokens,lease=lease)
    started=False
    outcome="not_sent"
    try:
        if admission.authorization!=auth:
            raise ExecutionError("route_changed")
        async with asyncio.timeout(TOTAL_SECONDS):
            # Public-only DNS guard; pin the IP while preserving original TLS
            # identity. A private relay allowlist does not extend to this path.
            address=await relay_models._pick_address(url,public_only=True)
            target=url.copy_with(host=address)
            headers={**relay_protocol.headers_for(auth.snapshot["api_key"],protocol),
                     "Host":url.netloc.decode("ascii"),"Accept":"application/json","Accept-Encoding":"identity"}
            async with _client() as client:
                request=client.build_request("POST",target,headers=headers,content=wire,
                                             extensions={"sni_hostname":url.host})
                if dispatch_allowed is not None and dispatch_allowed() is not True:
                    raise ExecutionError("dispatch_disabled")
                budget.begin(admission)
                started=True
                outcome="failed"
                response=await client.send(request,stream=True)
                try:
                    data=await _response(response)
                    result=_result(data,protocol)
                finally:
                    await response.aclose()
            outcome="completed"
            return result
    except asyncio.CancelledError:
        if started:
            outcome="cancelled"
        raise
    except (TimeoutError,httpx.TimeoutException):
        if started:
            outcome="timeout"
        raise ExecutionError("timeout") from None
    except relay_models.RelayModelsError:
        raise ExecutionError("address_refused") from None
    except (httpx.HTTPError,OSError):
        raise ExecutionError("transport_error") from None
    finally:
        # Fail closed if writing the receipt fails: the unresolved record
        # continues to occupy the slot. Never retry a network attempt.
        budget.finish(admission,outcome)

async def execute_agy(actor,request_id,policy,data,*,dispatch_allowed):
    import tg_codex_grants as grants
    import tg_codex_budget as sdk_budget
    import tg_codex_gateway as gateway
    import jasper_agent_client as native
    import hashlib,os
    if actor!="ai3" or not grants.agy_route(actor,policy["model_key"]):
        raise ExecutionError("agy_not_selected")
    owner=data["sender_id"]==os.getenv("AIONSHOME_TG_SHARED_OWNER_ID","")
    messages,photos=gateway._split_current_images(data["messages"],owner or data.get("chat_kind") in ("small_group","big_group"))
    if not isinstance(messages,list) or not 1<=len(messages)<=MAX_MESSAGES or any(
        not isinstance(m,dict) or set(m)!={"role","content"} or m["role"] not in ("system","user","assistant")
        or not isinstance(m["content"],str) or not m["content"].strip() for m in messages
    ) or messages[-1]["role"]!="user":
        raise ExecutionError("invalid_messages")
    # No Home owner prompt construction, callbacks or native tools. Context is
    # the already scope-filtered Telegram input, explicitly marked as history.
    prompt="Telegram turn. Reply using only the supplied context and current request. Do not use native tools, terminal, filesystem or unrelated sessions. Existing Home tool tags are handled by the bot.\n"+json.dumps(messages,ensure_ascii=False,separators=(",",":"))
    if len(prompt.encode())>131072:raise ExecutionError("input_too_large")
    images=[]
    if photos:
        urls=await asyncio.to_thread(gateway._image_urls,photos,prompt,policy["input_bytes"])
        images=[{"mimeType":"image/jpeg","data":url.split(",",1)[1]} for url in urls]
    size=len(json.dumps({"text":prompt,"images":images},ensure_ascii=False,separators=(",",":")).encode())
    if size>policy["input_bytes"]:raise ExecutionError("input_too_large")
    get_context=lambda:None
    with budget.execution_lease(actor) as lease:
        a=sdk_budget.claim(actor,request_id,policy["model_key"],policy["grant_revision"],policy["revision"],input_bytes=size,lease=lease,get_context=get_context)
        outcome="not_sent";usage=None
        def dispatch():
            nonlocal outcome
            if not dispatch_allowed():return False
            sdk_budget.check(a,lease,get_context,transition=True)
            outcome="uncertain"
            return True
        try:
            result=await native.request("tg_shared",origin="tg",selected_mode=True,
                      request_id="shared-"+hashlib.sha256(request_id.encode()).hexdigest(),text=prompt,
                      shared_model=a.authorization.snapshot["model"],shared_owner=owner,
                      images=images or None,dispatch_allowed=dispatch)
            if not result.get("ok"):raise ExecutionError("agy_execution_unconfirmed")
            usage=result.get("usage");outcome="completed"
            return gateway.bounded_response({"text":result["text"],"reported_usage":usage},policy["model_key"])
        except native.NativeUnavailable:
            raise ExecutionError("agy_execution_unconfirmed") from None
        finally:
            sdk_budget.finish(a,lease,outcome,agy_usage=usage if outcome=="completed" else None)
