"""只读模型行情目录：仅访问代码内固定的公开价格接口，不接触用户凭据。"""
from __future__ import annotations

import asyncio
import json
import math
import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

import relay_models
from config import SETTINGS, SEAT_ROUTES_KEY, normalize_custom_model_routes

router = APIRouter()

# 价格页、监控页来自主人提供的收藏清单。只有经过匿名 GET 验证的站点才配置 pricing_api。
PROVIDERS = (
    {"id": "dzzi", "name": "大肘子", "base": "https://api.dzzi.ai", "price_url": "https://api.dzzi.ai/pricing", "monitor_url": "https://status.dzzi.ai", "pricing_api": "https://api.dzzi.ai/api/pricing"},
    {"id": "jiushi", "name": "玖时", "base": "https://api.jiushi.xin", "price_url": "https://api.jiushi.xin/pricing", "monitor_url": "https://monitor.jiushi.xin/embed.html", "pricing_api": "https://api.jiushi.xin/api/pricing"},
    {"id": "ebutterfly", "name": "电子蝴蝶", "base": "https://api.ebutterfly.cc", "price_url": "https://api.ebutterfly.cc/pricing", "monitor_url": "https://status.ebutterfly.cc", "pricing_api": "https://api.ebutterfly.cc/api/pricing"},
    {"id": "selart", "name": "赛艺", "base": "https://open.selart.cc", "price_url": "https://open.selart.cc/pricing", "monitor_url": "https://sub.selart.cc/", "pricing_api": "https://open.selart.cc/api/pricing"},
    {"id": "cc-coding", "name": "cc-coding", "base": "https://cc-coding.cn", "price_url": "https://cc-coding.cn/pricing", "monitor_url": "", "initial_status": "connection"},
    {"id": "kbq", "name": "空悲切", "base": "https://xn--vduyey89e.com", "price_url": "https://xn--vduyey89e.com/pricing", "monitor_url": "https://kbq-model-status.sharkielab.com/model-status", "pricing_api": "https://xn--vduyey89e.com/api/pricing"},
    {"id": "ekan8", "name": "Ekan8", "base": "https://api2.ekan8.com", "price_url": "https://api2.ekan8.com/pricing", "monitor_url": "https://model.ekan8.com/embed.html", "pricing_api": "https://api2.ekan8.com/api/pricing"},
    {"id": "zhaolian", "name": "宅恋", "base": "https://az.zlapi.pro", "price_url": "https://az.zlapi.pro/console", "monitor_url": "", "pricing_api": "https://az.zlapi.pro/api/pricing"},
    {"id": "linkapi", "name": "Link", "base": "https://linkapi.ai", "price_url": "https://linkapi.ai/pricing", "monitor_url": "", "pricing_api": "https://linkapi.ai/api/pricing"},
    {"id": "tuturu", "name": "tuturu", "base": "https://api.tuturu.dev", "price_url": "https://api.tuturu.dev/pricing", "monitor_url": "", "pricing_api": "https://api.tuturu.dev/api/pricing"},
    {"id": "codeflow", "name": "codeflow", "base": "https://codeflow.asia", "price_url": "https://codeflow.asia/pricing", "monitor_url": "", "initial_status": "redirect"},
    {"id": "4router", "name": "4router", "base": "https://4router.net", "price_url": "https://4router.net/pricing", "monitor_url": "", "pricing_api": "https://4router.net/api/pricing"},
    {"id": "55", "name": "55", "base": "https://api.55.al", "price_url": "https://api.55.al/pricing", "monitor_url": "", "pricing_api": "https://api.55.al/api/pricing"},
    {"id": "jumeng", "name": "聚梦", "base": "https://api.jumengai.net", "price_url": "https://api.jumengai.net/pricing", "monitor_url": "https://api.jumengai.net/model-status", "initial_status": "auth"},
    {"id": "jixiang", "name": "即享", "base": "https://cn.jixiangai.xyz", "price_url": "https://cn.jixiangai.xyz/pricing", "monitor_url": "http://online.jixiangai.xyz", "pricing_api": "https://cn.jixiangai.xyz/api/pricing"},
    {"id": "xingya", "name": "星芽", "base": "https://xingya.site", "price_url": "https://xingya.site/pricing", "monitor_url": "", "pricing_api": "https://xingya.site/api/pricing"},
    {"id": "apistar", "name": "星辰", "base": "https://api1.apistar.com.cn", "price_url": "https://api1.apistar.com.cn/pricing", "monitor_url": "https://channels.apistar.com.cn", "initial_status": "auth"},
    {"id": "micu", "name": "米醋", "base": "https://www.micuapi.ai", "price_url": "https://www.micuapi.ai/pricing", "monitor_url": "https://www.micuapi.ai/monitoring", "initial_status": "auth"},
    {"id": "timi", "name": "TIMI", "base": "https://timicc.com", "price_url": "https://timicc.com/timi/models", "monitor_url": "https://status.timicc.com/", "initial_status": "not_found"},
    {"id": "shuaiapi", "name": "帅API", "base": "https://api.shuaiapi.com", "price_url": "https://api.shuaiapi.com/pricing", "monitor_url": "https://api.shuaiapi.com/performance", "pricing_api": "https://api.shuaiapi.com/api/pricing"},
)

CACHE_SECONDS = 600
MAX_BYTES = 3 * 1024 * 1024
MAX_MODELS = 2500
TOTAL_SECONDS = 10
MAX_CONCURRENT = 4
_fetch_semaphore = asyncio.Semaphore(MAX_CONCURRENT)
_catalog_lock = asyncio.Lock()
_provider_cache: dict[str, dict] = {}
_last_force_refresh = 0.0


def _text(value, limit: int = 500) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result) or abs(result) > 1e12:
        return None
    return result


def _groups(value) -> list[str]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        name = _text(item, 120)
        if name and name not in result:
            result.append(name)
        if len(result) >= 80:
            break
    return result


def _configured_routes() -> dict[str, set[str]]:
    """仅在服务端用地址和模型 ID 做匹配；不把 Key 或完整线路配置返回浏览器。"""
    configured: dict[str, set[str]] = {}
    for key in ("custom_model_routes", SEAT_ROUTES_KEY):
        try:
            routes = normalize_custom_model_routes(SETTINGS.get(key))
        except Exception:
            routes = []
        for route in routes:
            host = (urlsplit(str(route.get("base_url") or "")).hostname or "").lower()
            if not host:
                continue
            names = configured.setdefault(host, set())
            for model in route.get("models") or []:
                if not isinstance(model, dict):
                    continue
                for field in ("model", "key"):
                    value = _text(model.get(field), 200)
                    if value:
                        names.add(value.casefold())
    return configured


def _normalize_payload(provider: dict, payload: dict, fetched_at: int) -> list[dict]:
    raw_rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_rows, list):
        raise ValueError("价格接口没有返回模型目录")
    if len(raw_rows) > MAX_MODELS:
        raise ValueError("模型目录条目超过安全上限")
    group_ratios = payload.get("group_ratio") if isinstance(payload.get("group_ratio"), dict) else {}
    usable_groups = payload.get("usable_group") if isinstance(payload.get("usable_group"), dict) else {}
    group_names = payload.get("group_names") if isinstance(payload.get("group_names"), dict) else {}
    auto_groups = set(_groups(payload.get("auto_groups")))
    vendors = payload.get("vendors") if isinstance(payload.get("vendors"), list) else []
    vendor_names = {}
    for vendor in vendors[:300]:
        if isinstance(vendor, dict):
            vendor_id = vendor.get("id")
            vendor_name = _text(vendor.get("name"), 120)
            if vendor_id is not None and vendor_name:
                vendor_names[str(vendor_id)] = vendor_name

    host = (urlsplit(provider["base"]).hostname or "").lower()
    configured_models = _configured_routes().get(host, set())
    rows = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        model_name = _text(item.get("model_name"), 200)
        if not model_name:
            continue
        groups = _groups(item.get("enable_groups")) or ["未注明分组"]
        protocols = _groups(item.get("supported_endpoint_types"))
        quota_type = item.get("quota_type")
        if type(quota_type) is not int or quota_type not in (0, 1):
            quota_type = None
        for group in groups:
            ratio = _number(group_ratios.get(group))
            group_desc = usable_groups.get(group) if isinstance(usable_groups.get(group), str) else ""
            if not group_desc:
                group_desc = group_names.get(group) if isinstance(group_names.get(group), str) else ""
            rows.append({
                "id": f"{provider['id']}|{model_name}|{group}",
                "provider_id": provider["id"],
                "provider": provider["name"],
                "model_name": model_name,
                "group": group,
                "group_ratio": ratio,
                "group_description": _text(group_desc, 500),
                "group_listed": group in usable_groups if usable_groups else None,
                "auto_group": group in auto_groups,
                "quota_type": quota_type,
                "model_ratio": _number(item.get("model_ratio")),
                "model_price": _number(item.get("model_price")),
                "completion_ratio": _number(item.get("completion_ratio")),
                "cache_ratio": _number(item.get("cache_ratio")),
                "create_cache_ratio": _number(item.get("create_cache_ratio")),
                "billing_mode": _text(item.get("billing_mode"), 80),
                "billing_expr": _text(item.get("billing_expr"), 2000),
                "ordinary_pricing": item.get("ordinary_pricing") is True,
                "protocols": protocols,
                "vendor": vendor_names.get(str(item.get("vendor_id")), ""),
                "tags": _text(item.get("tags"), 300),
                "description": _text(item.get("description"), 500),
                "configured": model_name.casefold() in configured_models,
                "fetched_at": fetched_at,
                "price_url": provider["price_url"],
                "monitor_url": provider["monitor_url"],
            })
    return rows


async def _read_public_json(url_value: str) -> dict:
    url = httpx.URL(url_value)
    if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
        raise ValueError("价格接口地址不符合安全要求")
    address = await relay_models._pick_address(url)
    target = url.copy_with(host=address)
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Host": url.netloc.decode("ascii"),
        "User-Agent": "AnimalsHome-ModelMarket/1.0",
    }
    extensions = {"sni_hostname": url.host}
    async with asyncio.timeout(TOTAL_SECONDS):
        async with httpx.AsyncClient(timeout=httpx.Timeout(TOTAL_SECONDS), follow_redirects=False, trust_env=False) as client:
            request = client.build_request("GET", target, headers=headers, extensions=extensions)
            response = await client.send(request, stream=True)
            try:
                if response.status_code in (401, 403):
                    raise PermissionError("价格接口需要授权或当前路径不公开")
                if 300 <= response.status_code < 400:
                    raise RuntimeError(f"价格接口要求跳转（HTTP {response.status_code}），尚未自动跟随")
                if response.status_code == 404:
                    raise LookupError("未找到公开价格接口")
                if response.status_code >= 400:
                    raise RuntimeError(f"价格接口返回 HTTP {response.status_code}")
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("", "identity"):
                    raise ValueError("价格接口返回压缩内容，已停止读取")
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > MAX_BYTES:
                    raise ValueError("价格数据超过安全读取上限")
                body = bytearray()
                async for chunk in response.aiter_raw():
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        raise ValueError("价格数据超过安全读取上限")
            finally:
                await response.aclose()
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise ValueError("价格接口没有返回有效目录")
    return payload


def _status_for_error(error: Exception) -> tuple[str, str]:
    if isinstance(error, PermissionError):
        return "auth_or_private", str(error)
    if isinstance(error, LookupError):
        return "not_found", str(error)
    if isinstance(error, TimeoutError):
        return "timeout", "读取超时"
    if isinstance(error, httpx.ConnectError):
        return "connection_error", "暂时连接不上"
    if isinstance(error, ValueError):
        return "invalid_data", str(error)
    if isinstance(error, RuntimeError):
        return "upstream_error", str(error)
    return "unavailable", "暂时无法读取公开报价"


async def _load_provider(provider: dict, force: bool) -> dict:
    provider_id = provider["id"]
    cached = _provider_cache.get(provider_id)
    now = int(time.time())
    if not force and cached and now - cached["fetched_at"] < CACHE_SECONDS:
        return cached
    if not provider.get("pricing_api"):
        status_map = {
            "auth": ("auth_or_private", "上次匿名接口返回 401；登录后再确认是否可读取"),
            "redirect": ("needs_review", "价格入口发生跳转，待确认最终地址"),
            "connection": ("connection_error", "上次检查时暂时无法连接"),
            "not_found": ("not_found", "上次检查的公开接口路径不存在"),
        }
        status, message = status_map.get(provider.get("initial_status"), ("not_integrated", "尚未接入公开价格接口"))
        return {
            "provider_id": provider_id, "status": status, "message": message,
            "rows": cached.get("rows", []) if cached else [],
            "fetched_at": cached.get("fetched_at", 0) if cached else 0,
            "model_count": cached.get("model_count", 0) if cached else 0,
        }
    async with _fetch_semaphore:
        try:
            payload = await _read_public_json(provider["pricing_api"])
            fetched_at = int(time.time())
            rows = _normalize_payload(provider, payload, fetched_at)
            result = {"provider_id": provider_id, "status": "ok", "message": "",
                      "rows": rows, "fetched_at": fetched_at,
                      "model_count": len({row["model_name"] for row in rows}),
                      "pricing_version": _text(payload.get("pricing_version"), 200)}
            _provider_cache[provider_id] = result
            return result
        except Exception as error:
            status, message = _status_for_error(error)
            if cached and cached.get("rows"):
                return {**cached, "status": "stale", "message": f"本次更新失败：{message}；显示上次成功报价"}
            return {"provider_id": provider_id, "status": status, "message": message,
                    "rows": [], "fetched_at": 0, "model_count": 0}


def _same_origin(request: Request):
    if request.headers.get("x-ah-request") != "1" or request.headers.get("sec-fetch-site") not in (None, "same-origin"):
        raise HTTPException(403, "请从模型行情页面发起请求")
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower():
        raise HTTPException(403, "仅允许同源请求")


async def build_catalog(force: bool = False) -> dict:
    global _last_force_refresh
    async with _catalog_lock:
        now = time.time()
        limited = False
        if force and now - _last_force_refresh < 30:
            force = False
            limited = True
        if force:
            _last_force_refresh = now
        results = await asyncio.gather(*(_load_provider(provider, force) for provider in PROVIDERS))
        result_by_id = {result["provider_id"]: result for result in results}
        configured_hosts = set(_configured_routes())
        providers = []
        models = []
        for provider in PROVIDERS:
            result = result_by_id[provider["id"]]
            host = (urlsplit(provider["base"]).hostname or "").lower()
            providers.append({
                "id": provider["id"], "name": provider["name"],
                "price_url": provider["price_url"], "monitor_url": provider["monitor_url"],
                "status": result["status"], "message": result["message"],
                "model_count": result["model_count"], "fetched_at": result["fetched_at"],
                "configured": host in configured_hosts,
            })
            models.extend(result["rows"])
        return {
            "providers": providers,
            "models": models,
            "generated_at": int(time.time()),
            "cache_seconds": CACHE_SECONDS,
            "refresh_limited": limited,
            "note": "报价保留站点原始计价规则；不同站点的币种、倍率和计费单位未必相同，不能直接按数字排名。",
        }


@router.get("/api/model-market/catalog")
async def get_catalog(request: Request):
    _same_origin(request)
    return JSONResponse(await build_catalog(False), headers={"Cache-Control": "no-store"})


@router.post("/api/model-market/refresh")
async def refresh_catalog(request: Request):
    _same_origin(request)
    return JSONResponse(await build_catalog(True), headers={"Cache-Control": "no-store"})
