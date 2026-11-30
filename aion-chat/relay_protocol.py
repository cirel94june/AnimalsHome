"""Protocol detection uses synthetic inputs only; never probes automatically."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import secrets
import time

import httpx
import relay_models

PROTOCOLS = ("openai", "anthropic")
_active = False
_last_probe = 0.0


def protocol_url(base_url, protocol):
    base = str(base_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/messages"):
        if base.endswith(suffix):
            base = base[:-len(suffix)].rstrip("/")
            break
    url = relay_models.models_url(base)
    return url.copy_with(path=url.path.removesuffix("/models") + ("/messages" if protocol == "anthropic" else "/chat/completions"))


def fingerprint(base, key, model):
    return hashlib.sha256(json.dumps([base.rstrip("/"), key, model], ensure_ascii=False).encode()).hexdigest()


def recommendation(model):
    return "anthropic" if "claude" in str(model).lower() else "openai"


def headers_for(key, protocol):
    headers = {"Content-Type":"application/json"}
    if protocol == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = "Bearer " + key
    return headers


def native_payload(messages, model, *, max_tokens=8192):
    """Preserve order and supported image/cache blocks; never send OpenAI-only media."""
    system, result = [], []
    for m in messages:
        content=m.get("content")
        source=content if isinstance(content,list) else [{"type":"text","text":str(content or "")}]
        parts=[]
        for p in source:
            if not isinstance(p,dict):
                continue
            kind=p.get("type")
            if kind=="text":
                block={"type":"text","text":str(p.get("text") or "")}
                if p.get("cache_control"):
                    block["cache_control"]=p["cache_control"]
                if block["text"].strip():
                    parts.append(block)
            elif kind=="image_url":
                uri=(p.get("image_url") or {}).get("url","")
                match=re.fullmatch(r"data:(image/(?:jpeg|png|gif|webp));base64,([A-Za-z0-9+/=]+)",uri)
                if match:
                    parts.append({"type":"image","source":{"type":"base64","media_type":match[1],"data":match[2]}})
                else:
                    parts.append({"type":"text","text":"[原生接口无法传输此图片；没有看到图片，不要猜测。]"})
            elif kind in ("input_audio","video_url"):
                parts.append({"type":"text","text":"[此原生接口未传输音频或视频，不要声称已观看或收听。]"})
        if not parts:
            continue
        role=m.get("role")
        if role=="system" and not result and all(p["type"]=="text" for p in parts):
            system.extend(parts)
            continue
        if role=="system":
            # A later context notice stays at its original position, not promoted.
            role="user"
            parts.insert(0,{"type":"text","text":"[系统提示]"})
        elif role not in ("user","assistant"):
            continue
        if not result and role=="assistant":
            result.append({"role":"user","content":[{"type":"text","text":"[对话开始]"}]})
        result.append({"role":role,"content":parts})
    payload={"model":model,"messages":result,"max_tokens":max_tokens,"stream":True}
    if system:
        payload["system"]=system
    return payload


def _probe_image():
    from PIL import Image, ImageDraw
    colors={"red":"#e62121","blue":"#245be8","green":"#18993b","yellow":"#f4d522"}
    left,right=secrets.SystemRandom().sample(list(colors),2)
    im=Image.new("RGB",(160,120),"white")
    draw=ImageDraw.Draw(im)
    draw.rectangle((8,8,74,112),fill=colors[left])
    draw.rectangle((85,8,152,112),fill=colors[right])
    buf=io.BytesIO();im.save(buf,format="PNG")
    return base64.b64encode(buf.getvalue()).decode(), [left,right]


async def _request(base,key,protocol,payload):
    url=protocol_url(base,protocol)
    # Reuse saved-route SSRF guard and pin DNS; never follow redirects.
    if url.scheme != "https" and f"{url.host.lower()}:{relay_models._port(url)}" not in relay_models._allowed_private():
        raise relay_models.RelayModelsError("检测需要 HTTPS，内网地址须先明确放行")
    async with asyncio.timeout(5):
        address=await relay_models._pick_address(url)
    target=url.copy_with(host=address)
    headers={**headers_for(key,protocol),"Accept":"application/json","Accept-Encoding":"identity","Host":url.netloc.decode("ascii")}
    extensions={"sni_hostname":url.host} if url.scheme=="https" else {}
    async with asyncio.timeout(30):
        async with httpx.AsyncClient(timeout=25,follow_redirects=False,trust_env=False) as client:
            request=client.build_request("POST",target,headers=headers,extensions=extensions,json=payload)
            response=await client.send(request,stream=True)
            try:
                status=response.status_code
                if status!=200:
                    return status,{}
                data=json.loads(await relay_models._read_limited(response))
                return status,data if isinstance(data,dict) else {}
            finally:
                await response.aclose()


def _result_text(data,protocol):
    if data.get("error"):
        return ""
    if protocol=="anthropic":
        blocks = data.get("content")
        return " ".join(p["text"] for p in blocks if isinstance(p,dict) and p.get("type")=="text" and isinstance(p.get("text"),str)) if isinstance(blocks,list) else ""
    choices=data.get("choices") or []
    if isinstance(choices,list) and choices and isinstance(choices[0],dict):
        message=choices[0].get("message") or {}
        if isinstance(message,dict) and isinstance(message.get("content"),str):
            return message["content"]
    return ""


async def detect(base,key,model,*,vision,check_cache=False,cache_ttl="1h"):
    """Try preferred protocol first; at most two billable requests, no blind switch."""
    global _active,_last_probe
    now=time.monotonic()
    if _active or (_last_probe and now-_last_probe<8):
        raise relay_models.RelayModelsError("正在检测或刚检测过，请稍后再试")
    _active=True
    attempts=[];selected=None
    try:
        preferred=recommendation(model)
        image,expected=_probe_image() if vision else ("",["ok"])
        prompt="Name the two large rectangles from left to right. Reply with only the two English color names." if vision else "Reply only OK."
        for protocol in (preferred, next(p for p in PROTOCOLS if p!=preferred)):
            blocks=[{"type":"text","text":prompt}]
            if vision:
                if protocol=="anthropic":
                    blocks.insert(0,{"type":"image","source":{"type":"base64","media_type":"image/png","data":image}})
                else:
                    blocks.append({"type":"image_url","image_url":{"url":"data:image/png;base64,"+image}})
            payload={"model":model,"max_tokens":128,"stream":False,"messages":[{"role":"user","content":blocks}]}
            if protocol=="openai" and not vision:
                payload["messages"][0]["content"]=prompt
            try:
                status,data=await _request(base,key,protocol,payload)
                answer=_result_text(data,protocol) if status==200 else ""
                words=re.findall(r"[a-z]+",answer.lower())
                verified=words==expected
                attempts.append({"protocol":protocol,"http_status":status,"verified":verified,
                                 "result":"verified" if verified else "unverified" if status==200 else "http_error"})
                # Probe usage is counted separately by the endpoint, no prompts/keys returned.
                attempts[-1]["usage"]=data.get("usage") if isinstance(data.get("usage"),dict) else {}
                if verified:
                    selected=protocol;break
                if status==429:
                    break
            except (TimeoutError,httpx.HTTPError,relay_models.RelayModelsError,ValueError):
                attempts.append({"protocol":protocol,"verified":False,"result":"unreachable"})
        cache=[]
        if selected and check_cache:
            # The same synthetic prefix twice; never use real conversation data.
            # The unique nonce prevents accidentally hitting an old probe's cache.
            prefix="Cache test "+secrets.token_hex(8)+". Ignore these synthetic records.\n"+"\n".join(
                f"Record {i:04d}: the sample container holds a blue ceramic tile, a small wooden cube, and a paper label for inspection." for i in range(195))
            marker={"type":"ephemeral"}
            if cache_ttl=="1h":marker["ttl"]="1h"
            payload={"model":model,"max_tokens":128,"stream":False,"messages":[
                {"role":"user","content":[{"type":"text","text":prefix,"cache_control":marker}]},
                {"role":"assistant","content":"Understood."},{"role":"user","content":"Reply only OK."}]}
            for i in (1,2):
                try:
                    status,data=await _request(base,key,selected,payload)
                    usage=data.get("usage") if isinstance(data.get("usage"),dict) else {}
                    cache.append({"protocol":selected,"http_status":status,"verified":bool(status==200 and _result_text(data,selected)),"usage":usage})
                    if not cache[-1]["verified"]:break
                except (TimeoutError,httpx.HTTPError,relay_models.RelayModelsError,ValueError):
                    cache.append({"protocol":selected,"verified":False,"result":"unreachable"});break
        return {"recommended":selected,"attempts":attempts,"cache":cache,"mode":"vision" if vision else "text",
                "checked_at":int(time.time()),"fingerprint":fingerprint(base,key,model)}
    finally:
        _last_probe=time.monotonic();_active=False
