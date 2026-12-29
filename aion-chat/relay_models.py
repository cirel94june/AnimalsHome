"""
从中转站拉取模型列表（设置页「拉取模型列表」按钮用）。

服务器替页面去问一个用户填的地址，所以这里按「对方可能不可信」来写：
  - 只连公网地址：本机、内网、链路本地、保留地址一律拒绝（先解析域名，再直接连解析出的那个 IP，
    不给「检查时是公网、连接时换成内网」的 DNS 重绑定留窗口）；
    要用同机或内网的中转站（比如本机的 CLIProxyAPI），在 AIONSHOME_RELAY_ALLOW 里写明 主机:端口；
  - 不要压缩（Accept-Encoding: identity），对方仍压缩就拒绝；按原始字节计数，超过上限立刻停，
    不会先解压出一大块再检查；
  - 整个过程 20 秒总时限（不是「每块数据之间」的空闲时限）；同时最多 2 个在拉，多的直接拒绝不排队；
  - 不跟随跳转，只返回模型 ID。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import hashlib
import hmac
import secrets
import time

import httpx

MAX_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 1000
TOTAL_SECONDS = 20.0
MAX_CONCURRENT = 2

_active = 0

# Short-lived, credential-bound directory observations shared across settings,
# cards and market. Never send credentials or a digest to the browser.
_DIRECTORY_KEY = secrets.token_bytes(32)
_DIRECTORY_OBSERVATIONS = {}
DIRECTORY_TTL = 3600


def _identity(url, api_key):
    payload = json.dumps([str(url), api_key.strip()], ensure_ascii=False, separators=(",",":")).encode()
    return hmac.new(_DIRECTORY_KEY, payload, hashlib.sha256).hexdigest()


def _observe(url, api_key, ids):
    identity = _identity(url, api_key)
    now = int(time.time())
    old = _DIRECTORY_OBSERVATIONS.get(identity,{})
    if len(_DIRECTORY_OBSERVATIONS) >= 128 and identity not in _DIRECTORY_OBSERVATIONS:
        oldest = min(_DIRECTORY_OBSERVATIONS, key=lambda k:_DIRECTORY_OBSERVATIONS[k]["attempted_at"])
        _DIRECTORY_OBSERVATIONS.pop(oldest,None)
    _DIRECTORY_OBSERVATIONS[identity] = {
        "ids": frozenset(ids) if ids is not None else old.get("ids"),
        "checked_at": now if ids is not None else old.get("checked_at"),
        "attempted_at": now, "failed":ids is None,
    }


def catalog_state(base_url, api_key=""):
    try:
        value = _DIRECTORY_OBSERVATIONS.get(_identity(models_url(base_url),api_key))
    except (RelayModelsError, TypeError, ValueError):
        value = None
    if not value:
        return {"source":"unknown","status":"unknown","checked_at":None,"refresh_failed":False}
    checked = value["checked_at"]
    valid = not value["failed"] and checked is not None and 0 <= time.time()-checked <= DIRECTORY_TTL
    return {"source":"relay_directory","status":"current" if valid else "stale" if checked is not None else "unknown",
            "checked_at":checked,"refresh_failed":value["failed"]}


def catalog_evidence(base_url, api_key, model):
    state = catalog_state(base_url,api_key)
    if state["status"] == "current":
        ids = _DIRECTORY_OBSERVATIONS[_identity(models_url(base_url),api_key)]["ids"]
        name = model.strip().removeprefix("models/")
        state["status"] = "listed" if name in ids else "not_listed"
    return state


def _complete_directory(payload):
    # Only a fully understood, complete list can support an absence claim.
    # A permissive picker parser remains usable for partial/legacy payloads.
    items = payload
    if isinstance(payload,dict):
        if (payload.get("success") is False or payload.get("error") or
                payload.get("has_more") or payload.get("next") or payload.get("next_page")
                or payload.get("nextCursor") or payload.get("nextPageToken")):
            return None
        items = payload.get("data")
        if not isinstance(items,list):
            items = payload.get("models")
    if not isinstance(items,list) or len(items)>MAX_ITEMS:
        return None
    ids = set()
    for item in items:
        name = (item.get("id") or item.get("name")) if isinstance(item,dict) else item
        if not isinstance(name,str) or not name.strip() or len(name.strip())>200:
            return None
        ids.add(name.strip().removeprefix("models/"))
    if "" in ids:
        return None
    return ids


class RelayModelsError(Exception):
    """给用户看的错误说明。"""


def models_url(base_url: str) -> httpx.URL:
    """和发聊天请求同一套补全规则：…/v1 → …/v1/models，否则补 /v1/models。"""
    base = (base_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/messages"):
        if base.endswith(suffix):
            base = base[:-len(suffix)].rstrip("/")
            break
    try:
        parsed = httpx.URL(base)
    except httpx.InvalidURL:
        raise RelayModelsError("Base URL 格式不对")
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo or parsed.query or parsed.fragment:
        raise RelayModelsError("Base URL 须为 http(s) 地址，不能带账号、查询参数或 #")
    return httpx.URL(f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models")


def model_ids(payload) -> list[str]:
    items = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(payload, dict) and not isinstance(items, list):
        items = payload.get("models")
    ids: list[str] = []
    for item in items if isinstance(items, list) else []:
        model_id = item.get("id") or item.get("name") if isinstance(item, dict) else item
        if isinstance(model_id, str):
            model_id = model_id.strip()
            if model_id.startswith("models/"):  # Gemini 风格
                model_id = model_id[len("models/"):]
            if model_id and len(model_id) <= 200 and model_id not in ids:
                ids.append(model_id)
        if len(ids) >= MAX_ITEMS:
            break
    return sorted(ids, key=str.lower)


def _allowed_private() -> set[str]:
    """管理员明确放行的 主机:端口（逗号分隔），例如 127.0.0.1:8317。"""
    raw = os.environ.get("AIONSHOME_RELAY_ALLOW", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _port(url: httpx.URL) -> int:
    return url.port or (443 if url.scheme == "https" else 80)


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def _pick_address(url: httpx.URL, *, public_only: bool = False) -> str:
    """解析出要连的 IP；任何一个解析结果不是公网就拒绝（除非 主机:端口 被明确放行）。"""
    host, port = url.host, _port(url)
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            addresses = await _resolve(host, port)
        except OSError:
            raise RelayModelsError("找不到这个中转站的地址，检查一下拼写")
    if not addresses:
        raise RelayModelsError("找不到这个中转站的地址，检查一下拼写")
    allowed = _allowed_private()
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if ip.is_global and (not public_only or not (ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local)):
            continue
        if not public_only and (f"{host.lower()}:{port}" in allowed or f"{ip}:{port}" in allowed or f"[{ip}]:{port}" in allowed):
            continue
        raise RelayModelsError("这个地址在本机或内网，出于安全不替你去问；"
                               "如果是你自己的中转站，请让小克把它加进白名单")
    return addresses[0]


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TOTAL_SECONDS, follow_redirects=False, trust_env=False)


def gemini_models_url(base_url: str) -> httpx.URL:
    base = (base_url or 'https://generativelanguage.googleapis.com').strip().rstrip('/')
    try:
        parsed = httpx.URL(base)
        if parsed.scheme not in ('http','https') or not parsed.host or parsed.userinfo or parsed.query or parsed.fragment:
            raise ValueError()
    except (httpx.InvalidURL, ValueError):
        raise RelayModelsError('Gemini 地址须为 HTTP(S)，不能带账号、查询参数或片段') from None
    if not base.endswith(('/v1','/v1beta')): base += '/v1beta'
    return httpx.URL(base + '/models')


async def fetch(base_url: str, api_key: str = "", *, protocol: str = 'openai') -> list[str]:
    global _active
    url = gemini_models_url(base_url) if protocol == 'gemini' else models_url(base_url)
    if _active >= MAX_CONCURRENT:
        raise RelayModelsError("正在拉取别的线路，等一下再点")
    _active += 1
    try:
        async with asyncio.timeout(TOTAL_SECONDS):
            return await _fetch(url, api_key, gemini=True) if protocol == 'gemini' else await _fetch(url, api_key)
    except TimeoutError:
        if protocol != "gemini": _observe(url,api_key,None)
        raise RelayModelsError("中转站 20 秒内没有给完回应")
    except RelayModelsError:
        if protocol != "gemini": _observe(url,api_key,None)
        raise
    finally:
        _active -= 1


async def _fetch(url: httpx.URL, api_key: str, *, gemini: bool = False) -> list[str]:
    address = await _pick_address(url)
    # 直接连检查过的 IP；Host 头和 TLS 证书校验仍用原来的域名
    target = url.copy_with(host=address)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity",
               "Host": url.netloc.decode("ascii")}
    if api_key.strip():
        if gemini: headers['x-goog-api-key'] = api_key.strip()
        else: headers["Authorization"] = f"Bearer {api_key.strip()}"
    extensions = {"sni_hostname": url.host} if url.scheme == "https" else {}
    try:
        async with _client() as client:
            request = client.build_request("GET", target, headers=headers, extensions=extensions)
            response = await client.send(request, stream=True)
            try:
                body = await _read_limited(response)
            finally:
                await response.aclose()
    except httpx.HTTPError:
        raise RelayModelsError("连不上这个中转站，检查一下地址")
    try:
        payload = json.loads(body)
    except ValueError:
        raise RelayModelsError("中转站返回的不是模型列表，请手动添加模型")
    ids = model_ids(payload)
    complete = _complete_directory(payload)
    if not ids and complete is None:
        raise RelayModelsError("中转站没有返回可核实的模型，请手动添加模型")
    if not gemini:
        _observe(url,api_key,complete)
    return ids


async def _read_limited(response: httpx.Response) -> bytes:
    if response.status_code in (401, 403):
        raise RelayModelsError("中转站拒绝了：Key 不对或没有权限")
    if response.status_code == 404:
        raise RelayModelsError("这个中转站不支持拉取模型列表，请手动添加模型")
    if response.status_code >= 400:
        raise RelayModelsError(f"中转站返回错误（{response.status_code}）")
    if 300 <= response.status_code < 400:
        raise RelayModelsError("中转站要求跳转到别的地址，请直接填最终地址")
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise RelayModelsError("中转站返回了压缩内容，无法安全读取")
    length = response.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_BYTES:
        raise RelayModelsError("中转站返回的内容太大")
    chunks, size = [], 0
    async for chunk in response.aiter_raw():  # 原始字节，不经过解压
        size += len(chunk)
        if size > MAX_BYTES:
            raise RelayModelsError("中转站返回的内容太大")
        chunks.append(chunk)
    return b"".join(chunks)

async def fetch_market_list(base_url: str, api_key: str) -> frozenset[str]:
    """Opt-in, exact OpenAI model directory; no generation or credential forwarding.

    Caller must authorize the saved route and exact current supplier origin.
    Never use a private-address allowlist for this market-specific operation.
    """
    global _active
    url = models_url(base_url)
    if url.scheme != "https" or _port(url) != 443 or url.path != "/v1/models" or not api_key.strip():
        raise RelayModelsError("此线路不支持安全目录核验")
    if _active >= MAX_CONCURRENT:
        raise RelayModelsError("正在读取其他线路目录")
    _active += 1
    try:
        async with asyncio.timeout(TOTAL_SECONDS):
            address = await _pick_address(url, public_only=True)
            target = url.copy_with(host=address)
            headers = {"Accept":"application/json","Accept-Encoding":"identity",
                       "Host":url.netloc.decode("ascii"),"Authorization":"Bearer "+api_key.strip()}
            async with _client() as client:
                request = client.build_request("GET", target, headers=headers,
                                               extensions={"sni_hostname":url.host})
                response = await client.send(request, stream=True)
                try:
                    raw = await _read_limited(response)
                finally:
                    await response.aclose()
            ids = _exact_market_ids(json.loads(raw))
            _observe(url,api_key,ids)
            return ids
    except (TimeoutError,httpx.HTTPError,ValueError,TypeError):
        _observe(url,api_key,None)
        raise RelayModelsError("暂时无法读取目录") from None
    except RelayModelsError:
        _observe(url,api_key,None)
        raise
    finally:
        _active -= 1


def _exact_market_ids(payload) -> frozenset[str]:
    """Accept an entire bounded OpenAI-style list, never a partial or guessed list."""
    rows = payload.get("data") if isinstance(payload,dict) else None
    if (not isinstance(rows,list) or len(rows)>MAX_ITEMS or
            payload.get("success") is False or payload.get("error") or
            payload.get("has_more") is True or payload.get("next") or payload.get("next_page")):
        raise RelayModelsError("目录格式无法核实")
    ids = set()
    for item in rows:
        value = item.get("id") if isinstance(item,dict) else None
        if not isinstance(value,str) or not value or value != value.strip() or len(value)>200:
            raise RelayModelsError("目录格式无法核实")
        ids.add(value)
    return frozenset(ids)
