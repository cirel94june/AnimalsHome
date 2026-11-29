"""Narrow TG completion bridge; no arbitrary URL, key, model or tools from bot."""
import asyncio
import json
import re
import time

import httpx
from fastapi import HTTPException

import relay_models
import usage_log

MAX_RESPONSE = 64 * 1024
MAX_TEXT = 500_000
MAX_IMAGES = 8
MAX_TOKENS = 4096
_running = set()
_recent = {}
MAX_PER_MINUTE = 12


def clean_messages(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 160:
        raise HTTPException(400, "消息数量不正确")
    result, size, images = [], 0, 0
    for msg in value:
        if not isinstance(msg, dict) or msg.get("role") not in ("system", "user", "assistant"):
            raise HTTPException(400, "消息角色不正确")
        content = msg.get("content")
        if isinstance(content, str):
            size += len(content)
            clean = content
        elif isinstance(content, list) and 1 <= len(content) <= 32:
            clean = []
            for part in content:
                if not isinstance(part, dict):
                    raise HTTPException(400, "消息格式不正确")
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    size += len(part["text"])
                    clean.append({"type": "text", "text": part["text"]})
                elif part.get("type") == "image_url" and msg["role"] == "user":
                    image = part.get("image_url")
                    url = image.get("url") if isinstance(image, dict) else None
                    if not isinstance(url, str) or not re.fullmatch(
                            r"data:image/(?:jpeg|png|webp|gif);base64,[A-Za-z0-9+/=]+", url):
                        raise HTTPException(400, "只接受内嵌图片，不接受外部图片地址")
                    images += 1
                    if images > MAX_IMAGES:
                        raise HTTPException(400, "图片数量超限")
                    clean.append({"type": "image_url", "image_url": {"url": url}})
                else:
                    raise HTTPException(400, "不支持的消息内容")
        else:
            raise HTTPException(400, "消息内容不正确")
        if size > MAX_TEXT:
            raise HTTPException(413, "文字内容过长")
        result.append({"role": msg["role"], "content": clean})
    return result


async def upstream(route, payload):
    # Reuse the relay catalog's DNS pinning, TLS hostname validation,
    # allowlist, and no-redirect/no-environment-proxy transport.
    url = relay_models.models_url(route["base_url"])
    url = url.copy_with(path=url.path.removesuffix("/models") + "/chat/completions")
    if url.scheme != "https" and f"{url.host.lower()}:{relay_models._port(url)}" not in relay_models._allowed_private():
        raise HTTPException(400, "外出线路须使用 HTTPS 或已明确授权的内网地址")
    address = await relay_models._pick_address(url)
    headers = {"Host": url.netloc.decode("ascii"), "Accept-Encoding": "identity", "Accept": "application/json"}
    if route.get("api_key"):
        headers["Authorization"] = "Bearer " + route["api_key"]
    extensions = {"sni_hostname": url.host} if url.scheme == "https" else {}
    async with httpx.AsyncClient(timeout=45, follow_redirects=False, trust_env=False) as client:
        req = client.build_request("POST", url.copy_with(host=address), json=payload,
                                   headers=headers, extensions=extensions)
        resp = await client.send(req, stream=True)
        try:
            if resp.status_code != 200:
                raise HTTPException(429 if resp.status_code == 429 else 502, "中转站拒绝请求")
            if resp.headers.get("content-encoding", "identity").lower() != "identity":
                raise HTTPException(502, "不支持的响应编码")
            raw = bytearray()
            async for chunk in resp.aiter_raw():
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE:
                    raise HTTPException(502, "中转站响应过大")
            return json.loads(raw)
        finally:
            await resp.aclose()


async def complete(actor, route, model, messages, max_tokens):
    if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_TOKENS:
        raise HTTPException(400, "输出长度不正确")
    messages = clean_messages(messages)
    now = time.monotonic()
    recent = [t for t in _recent.get(actor, []) if now - t < 60]
    if actor in _running or len(_running) >= 3 or len(recent) >= MAX_PER_MINUTE:
        raise HTTPException(429, "外出线路繁忙")
    _recent[actor] = recent + [now]
    _running.add(actor)
    try:
        payload = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": False}
        # Use the same stable system-prefix cache marker as home where enabled.
        # Do not retry an already billed completion; route config controls this.
        if route.get("cache_marker") is not False:
            from ai_providers import _cache_breakpoint
            payload["messages"], _ = _cache_breakpoint(messages, route.get("cache_ttl", "1h"))
        async with asyncio.timeout(45):
            data = await upstream(route, payload)
        if not isinstance(data, dict):
            raise HTTPException(502, "中转站响应格式错误")
        # Return only the OpenAI-compatible reply and numeric usage;
        # no arbitrary upstream metadata/headers or provider error bodies.
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise HTTPException(502, "中转站没有返回回复")
        choice = choices[0]
        msg = choice.get("message")
        if not isinstance(msg, dict):
            raise HTTPException(502, "中转站没有返回回复")
        text = msg.get("content")
        reasoning = msg.get("reasoning_content")
        if not isinstance(text, str):
            text = ""
        if not isinstance(reasoning, str):
            reasoning = ""
        if not text.strip() and not reasoning.strip():
            raise HTTPException(502, "中转站返回空回复")
        prompt = "\n".join(m["content"] if isinstance(m["content"], str) else
                           " ".join(p.get("text", "") for p in m["content"]) for m in messages)
        try:
            usage_log.record_json(model, "tg_outing", data, prompt, text, route=route["id"])
        except Exception:
            pass  # accounting failure must not resend a billed completion
        return {"choices": [{"message": {"role": "assistant", "content": text,
                                          "reasoning_content": reasoning},
                             "finish_reason": str(choice.get("finish_reason") or "stop")[:40]}]}
    except HTTPException:
        raise
    except TimeoutError:
        raise HTTPException(504, "外出线路超时") from None
    except (ValueError, httpx.HTTPError, relay_models.RelayModelsError):
        raise HTTPException(502, "外出线路不可用") from None
    finally:
        _running.discard(actor)
