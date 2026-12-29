"""公开行情与手动目录核验：刷新不使用凭据；确认后仅向已保存且同源的线路读取模型目录。"""
from __future__ import annotations

import asyncio
import json
import math
import hmac
import sqlite3
import re
import time
from urllib.parse import urlsplit
from datetime import datetime

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import relay_models
import market_identity
import market_catalog_history
from config import SETTINGS, SEAT_ROUTES_KEY, normalize_custom_model_routes

router = APIRouter()

# 价格页、监控页来自主人提供的收藏清单。只有经过匿名 GET 验证的站点才配置 pricing_api。
PROVIDERS = (
    {"id": "dzzi", "name": "大肘子", "base": "https://api.dzzi.ai", "price_url": "https://api.dzzi.ai/pricing", "monitor_url": "https://status.dzzi.ai", "pricing_api": "https://api.dzzi.ai/api/pricing", "monitor_type": "dzzi"},
    {"id": "jiushi", "name": "玖时", "base": "https://api.jiushi.xin", "price_url": "https://api.jiushi.xin/pricing", "monitor_url": "https://monitor.jiushi.xin/embed.html", "pricing_api": "https://api.jiushi.xin/api/pricing", "monitor_type": "embed", "monitor_base": "https://monitor.jiushi.xin"},
    {"id": "ebutterfly", "name": "电子蝴蝶", "base": "https://api.ebutterfly.cc", "price_url": "https://api.ebutterfly.cc/pricing", "monitor_url": "https://status.ebutterfly.cc", "pricing_api": "https://api.ebutterfly.cc/api/pricing", "monitor_type": "embed", "monitor_base": "https://status.ebutterfly.cc"},
    {"id": "selart", "name": "赛艺", "base": "https://open.selart.cc", "price_url": "https://open.selart.cc/pricing", "monitor_url": "https://sub.selart.cc/", "pricing_api": "https://open.selart.cc/api/pricing", "monitor_type": "embed", "monitor_base": "https://sub.selart.cc"},
    {"id": "cc-coding", "name": "Model Proxy（原cc-coding）", "base": "https://modelrouter.fun", "price_url": "https://modelrouter.fun/pricing", "monitor_url": "https://modelrouter.fun/pricing", "pricing_api": "https://modelrouter.fun/api/pricing"},
    {"id": "kbq", "name": "空悲切", "base": "https://xn--vduyey89e.com", "price_url": "https://xn--vduyey89e.com/pricing", "monitor_url": "https://kbq-model-status.sharkielab.com/model-status", "monitor_note": "公开监控目录匿名读取被拒绝，待确认可用访问方式", "pricing_api": "https://xn--vduyey89e.com/api/pricing"},
    {"id": "ekan8", "name": "Ekan8", "base": "https://api2.ekan8.com", "price_url": "https://api2.ekan8.com/pricing", "monitor_url": "https://model.ekan8.com/embed.html", "pricing_api": "https://api2.ekan8.com/api/pricing", "monitor_type": "embed", "monitor_base": "https://model.ekan8.com"},
    {"id": "zhaolian", "name": "宅恋", "base": "https://az.zlapi.pro", "price_url": "https://az.zlapi.pro/pricing", "monitor_url": "https://az.zlapi.pro/pricing", "pricing_api": "https://az.zlapi.pro/api/pricing"},
    {"id": "linkapi", "name": "Link", "base": "https://linkapi.ai", "price_url": "https://linkapi.ai/pricing", "monitor_url": "https://linkapi.ai/pricing", "pricing_api": "https://linkapi.ai/api/pricing"},
    {"id": "tuturu", "name": "tuturu", "base": "https://api.tuturu.dev", "price_url": "https://api.tuturu.dev/pricing", "monitor_url": "https://api.tuturu.dev/pricing", "pricing_api": "https://api.tuturu.dev/api/pricing"},
    {"id": "codeflow", "name": "Codeflow", "base": "https://codeflow.sh", "price_url": "https://codeflow.sh/pricing", "monitor_url": "https://codeflow.sh/pricing", "pricing_api": "https://codeflow.sh/api/pricing", "pricing_type": "codeflow", "monitor_note": "价格页显示官方供应商状态，非本站线路实测"},
    {"id": "4router", "name": "4router", "base": "https://4router.net", "price_url": "https://4router.net/pricing", "monitor_url": "https://status.4router.net", "pricing_api": "https://4router.net/api/pricing", "monitor_type": "4router"},
    {"id": "55", "name": "55", "base": "https://api.55.al", "price_url": "https://api.55.al/pricing", "monitor_url": "https://api.55.al/pricing", "pricing_api": "https://api.55.al/api/pricing"},
    {"id": "jumeng", "name": "聚梦", "base": "https://api.jumengai.net", "price_url": "https://api.jumengai.net/pricing", "monitor_url": "https://api.jumengai.net/model-status", "initial_status": "auth", "monitor_type": "jumeng"},
    {"id": "jixiang", "name": "即享", "base": "https://cn.jixiangai.xyz", "price_url": "https://cn.jixiangai.xyz/pricing", "monitor_url": "https://online.jixiangai.xyz", "pricing_api": "https://cn.jixiangai.xyz/api/pricing", "monitor_type": "jixiang_logs"},
    {"id": "xingya", "name": "星芽", "base": "https://xingya.site", "price_url": "https://xingya.site/pricing", "monitor_url": "https://xingya.site/pricing", "pricing_api": "https://xingya.site/api/pricing"},
    {"id": "apistar", "name": "星辰", "base": "https://api1.apistar.com.cn", "price_url": "https://api1.apistar.com.cn/pricing", "monitor_url": "https://channels.apistar.com.cn", "initial_status": "auth", "monitor_type": "apistar"},
    {"id": "micu", "name": "米醋", "base": "https://www.micuapi.ai", "price_url": "https://www.micuapi.ai/pricing", "monitor_url": "https://www.micuapi.ai/monitoring", "initial_status": "auth", "monitor_type": "micu_performance"},
    {"id": "timi", "name": "TIMI", "base": "https://timicc.com", "price_url": "https://timicc.com/timi/models", "monitor_url": "https://status.timicc.com/", "initial_status": "login_page", "monitor_type": "timi_probe"},
    {"id": "switchbase", "name": "Switchbase", "base": "https://switchbase.vip", "price_url": "https://switchbase.vip/pricing", "monitor_url": "https://switchbase.vip/pricing", "initial_status": "auth"},
    {"id": "shuaiapi", "name": "帅API", "base": "https://api.shuaiapi.com", "price_url": "https://api.shuaiapi.com/pricing", "monitor_url": "https://api.shuaiapi.com/performance", "pricing_api": "https://api.shuaiapi.com/api/pricing"},
)

CACHE_SECONDS = 600
MONITOR_CACHE_SECONDS = 90
MAX_BYTES = 3 * 1024 * 1024
MAX_MODELS = 2500
TOTAL_SECONDS = 10
MAX_CONCURRENT = 4
_fetch_semaphore = asyncio.Semaphore(MAX_CONCURRENT)
_catalog_lock = asyncio.Lock()
_provider_cache: dict[str, dict] = {}
_monitor_cache: dict[str, dict] = {}
_last_force_refresh = 0.0
# Ephemeral opt-in model-list observations only; never persist credentials or raw lists.
DIRECTORY_TTL = 600
DIRECTORY_COOLDOWN = 60
_directory_cache: dict[str, dict] = {}
_directory_busy = False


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


def _origin_key(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(str(value or ""))
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if scheme == "https" else 80 if scheme == "http" else 0)
        has_userinfo = bool(parsed.username or parsed.password)
    except ValueError:
        return None
    if scheme not in ("https", "http") or not host or has_userinfo:
        return None
    return scheme, host, port


def _configured_routes() -> dict[tuple[str, str, int], set[str]]:
    """仅在服务端按精确 origin 和模型 ID 匹配；不返回 Key 或完整线路配置。"""
    configured: dict[tuple[str, str, int], set[str]] = {}
    for key in ("custom_model_routes", SEAT_ROUTES_KEY):
        try:
            routes = normalize_custom_model_routes(SETTINGS.get(key))
        except Exception:
            routes = []
        for route in routes:
            origin = _origin_key(route.get("base_url"))
            if not origin:
                continue
            names = configured.setdefault(origin, set())
            for model in route.get("models") or []:
                if isinstance(model, dict):
                    value = _text(model.get("model"), 200)
                    if value:
                        names.add(value.casefold())
    return configured


def _configured_route_index() -> dict[tuple[tuple[str, str, int], str], list[dict]]:
    """精确关联站点 origin + 上游模型 ID；只返回非敏感线路标识，不返回 Key/base URL。"""
    index: dict[tuple[str, str], list[dict]] = {}
    for setting_key in (SEAT_ROUTES_KEY, "custom_model_routes"):
        try:
            routes = normalize_custom_model_routes(SETTINGS.get(setting_key))
        except Exception:
            routes = []
        for route in routes:
            origin = _origin_key(route.get("base_url"))
            if not origin:
                continue
            route_id = _text(route.get("id"), 200)
            route_name = _text(route.get("name"), 120) or route_id
            for model in route.get("models") or []:
                if not isinstance(model, dict):
                    continue
                model_id = _text(model.get("model"), 200)
                model_key = _text(model.get("key"), 200)
                if not model_id or not model_key:
                    continue
                key = (origin, model_id.casefold())
                entry = {
                    "route_id": route_id,
                    "route_name": route_name,
                    "model_key": model_key,
                    "protocol": "anthropic" if model.get("protocol") == "anthropic" else "openai",
                    "route_scope": "角色专属线路" if route_id.startswith("seat_") else "自定义线路",
                }
                bucket = index.setdefault(key, [])
                if not any(x["route_id"] == route_id and x["model_key"] == model_key for x in bucket):
                    bucket.append(entry)
    for entries in index.values():
        entries.sort(key=lambda item: (item["route_name"], item["model_key"]))
    return index


def _binding_candidates() -> dict[tuple[str, str], tuple[dict, dict]]:
    """Only unambiguous ordinary routes; never make role-private routes assignable."""
    from collections import Counter
    all_routes = [(setting, route) for setting in (SEAT_ROUTES_KEY, "custom_model_routes")
                  for route in normalize_custom_model_routes(SETTINGS.get(setting))]
    route_counts = Counter(route["id"] for _, route in all_routes)
    key_counts = Counter(model["key"] for _, route in all_routes for model in route["models"])
    result = {}
    for setting, route in all_routes:
        for model in route["models"]:
            if (setting == "custom_model_routes" and not route["id"].startswith("seat_")
                    and route.get("api_key") and not model["key"].startswith("seat_")
                    and route_counts[route["id"]] == 1 and key_counts[model["key"]] == 1):
                result[(route["id"], model["key"])] = (route, model)
    return result


def _concrete_group(row: dict) -> bool:
    return bool(row.get("group")) and row["group"] not in ("auto", "未注明分组") and row.get("pricing_available") is True


def _association(row: dict, provider: dict, route: dict, model: dict, saved: dict | None,
                 *, fresh: bool) -> dict | None:
    if _origin_key(route["base_url"]) != _origin_key(provider["base"]) or model["model"] != row["model_name"]:
        return None
    if not _concrete_group(row):
        return None
    result = market_identity.describe(saved, route, model, provider["id"], row["group"])
    if fresh:
        result["ticket"] = market_identity.ticket(route, model, provider["id"], row["group"], market_identity.revision(saved))
    return result


class GroupDeclaration(BaseModel):
    provider_id: str = Field(min_length=1, max_length=80)
    group: str = Field(min_length=1, max_length=120)
    route_id: str = Field(min_length=1, max_length=200)
    model_key: str = Field(min_length=1, max_length=300)
    model_name: str = Field(min_length=1, max_length=200)
    ticket: str = Field(pattern=r"^[0-9a-f]{1,16}\.[0-9a-f]{64}$", min_length=66, max_length=81)
    clear: bool = False
    scope: str = Field(default="model", pattern=r"^(model|route|inventory_clear)$")


@router.post("/api/model-market/group-declaration")
async def declare_group(request: Request, body: GroupDeclaration):
    _same_origin(request)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "需要 JSON 请求")
    async with _catalog_lock:
        provider = next((p for p in PROVIDERS if p["id"] == body.provider_id), None)
        cached = _provider_cache.get(body.provider_id) or {}
        if body.scope == "inventory_clear":
            # An explicitly registered group may disappear from the catalogue.
            # Clearing the owner's own record needs no network or new group proof.
            candidates = _binding_candidates()
            candidate = candidates.get((body.route_id, body.model_key))
            if not body.clear or not provider or candidate is None:
                raise HTTPException(409, "线路身份已改变，请刷新")
            route, model = candidate
            if (model["model"] != body.model_name
                    or _origin_key(route["base_url"]) != _origin_key(provider["base"])
                    or any((route["id"],m["key"]) not in candidates for m in route["models"])):
                raise HTTPException(409, "线路身份已改变，请刷新")
            try:
                saved = market_identity.read_routes().get(body.route_id)
                legacy = market_identity.read_all()
                current = market_identity.route_description(saved,route,provider["id"],body.group)
                if ((current or {}).get("status") != "owner_declared"
                        or not market_identity.verify_inventory_clear_ticket(route,provider["id"],body.group,saved,legacy,body.ticket)):
                    raise HTTPException(409, "登记已改变，请刷新")
                market_identity.set_route_binding(route,provider["id"],body.group,market_identity.revision(saved),clear=True)
            except market_identity.Conflict:
                raise HTTPException(409, "关联已改变，请刷新") from None
            except (sqlite3.Error,OSError):
                raise HTTPException(503, "分组档案暂不可读写，未确认保存") from None
            return {"ok":True,"status":"unassigned","scope":"route"}
        # No upstream call or credential use here. Require current public evidence.
        if (not provider or cached.get("status") != "ok"
                or time.time() - (cached.get("fetched_at") or 0) > CACHE_SECONDS):
            raise HTTPException(409, "公开目录已过期，请先刷新")
        rows = [r for r in cached.get("rows", []) if r.get("model_name") == body.model_name
                and r.get("group") == body.group and _concrete_group(r)]
        candidate = _binding_candidates().get((body.route_id, body.model_key))
        if len(rows) != 1 or candidate is None:
            raise HTTPException(409, "线路或分组已改变，请刷新")
        route, model = candidate
        try:
            route_saved = market_identity.read_routes().get(body.route_id)
            legacy = market_identity.read_all()
            if body.scope == "route":
                if not market_identity.verify_route_ticket(route, provider["id"], body.group, route_saved, legacy, body.ticket):
                    raise HTTPException(409, "线路身份或整条线路登记已改变，请刷新")
                if route["base_url"] is None or _association(rows[0], provider, route, model, None, fresh=False) is None:
                    raise HTTPException(409, "线路或报价分组已改变，请刷新")
                # Do not silently include ambiguous model keys or role-private models.
                eligible = _binding_candidates()
                if any((route["id"], m["key"]) not in eligible for m in route["models"]):
                    raise HTTPException(409, "线路包含不明确的模型配置，不能整条登记")
                current = market_identity.route_description(route_saved, route, provider["id"], body.group)
                if body.clear and (current or {}).get("status") != "owner_declared":
                    raise HTTPException(409, "该线路没有当前分组登记")
                market_identity.set_route_binding(route, provider["id"], body.group,
                                                  market_identity.revision(route_saved), clear=body.clear)
                return {"ok": True, "status": "unassigned" if body.clear else "owner_declared", "scope": "route"}
            if route_saved is not None:
                raise HTTPException(409, "这条线路已采用统一分组管理，请刷新")
            saved = legacy.get((body.route_id, body.model_key))
            association = _association(rows[0], provider, route, model, saved, fresh=True)
            if association is None or not market_identity.verify_ticket(
                    route, model, provider["id"], body.group,
                    market_identity.revision(saved), body.ticket):
                raise HTTPException(409, "线路身份或关联已改变，请刷新")
            if body.clear and association["status"] != "owner_declared":
                raise HTTPException(409, "该分组没有当前关联")
            market_identity.set_binding(route, model, provider["id"], body.group,
                                        market_identity.revision(saved), clear=body.clear)
        except market_identity.Conflict:
            raise HTTPException(409, "关联已改变，请刷新") from None
        except (sqlite3.Error, OSError):
            raise HTTPException(503, "分组档案暂不可读写，未确认保存") from None
        return {"ok": True, "status": "unassigned" if body.clear else "owner_declared"}


def _directory_candidate(provider: dict, route: dict, model: dict, model_name: str) -> bool:
    if model["model"] != model_name or _origin_key(route["base_url"]) != _origin_key(provider["base"]):
        return False
    try:
        url = relay_models.models_url(route["base_url"])
        approved = httpx.URL(provider["base"])
        return (url.scheme == "https" and url.host == approved.host
                and relay_models._port(url) == relay_models._port(approved) == 443
                and url.path == "/v1/models")
    except (relay_models.RelayModelsError, ValueError):
        return False


def _directory_evidence(provider: dict, route: dict, model: dict, model_name: str,
                        *, fresh: bool) -> dict | None:
    if not _directory_candidate(provider, route, model, model_name):
        return None
    result = {"status":"unchecked"}
    now = time.time()
    cached = _directory_cache.get(route["id"])
    if (cached and hmac.compare_digest(cached["identity"], market_identity.directory_identity(route))
            and 0 <= now-cached["checked_at"] <= DIRECTORY_TTL):
        ids = cached["ids"]
        result = {"status":"unavailable" if ids is None else "listed" if model_name in ids else "not_listed",
                  "checked_at":cached["checked_at"]}
    # Ordinary Settings / card pulls and the explicit market check share the
    # same bounded, credential-bound observation. No upstream call here.
    shared = relay_models.catalog_evidence(route.get("base_url",""),route.get("api_key",""),model_name)
    if shared["source"] == "relay_directory":
        label = shared["status"]
        result = {"status":"unavailable" if label=="unknown" and shared["refresh_failed"] else
                  "unchecked" if label=="unknown" else label,
                  "checked_at":shared["checked_at"],"refresh_failed":shared["refresh_failed"]}
    if fresh:
        result["ticket"] = market_identity.directory_ticket(route,model,provider["id"])
    return result


class DirectoryCheck(BaseModel):
    provider_id: str = Field(min_length=1,max_length=80)
    route_id: str = Field(min_length=1,max_length=200)
    model_key: str = Field(min_length=1,max_length=300)
    model_name: str = Field(min_length=1,max_length=200)
    ticket: str = Field(pattern=r"^[0-9a-f]{1,16}\.[0-9a-f]{64}$",min_length=66,max_length=81)
    confirmed: bool = False
    scope: str = Field(default="catalog",pattern=r"^(catalog|inventory)$")


@router.post("/api/model-market/directory-check")
async def check_directory(request: Request, body: DirectoryCheck):
    """Explicit owner action. One GET to a saved matching origin, no chat or setting mutation."""
    global _directory_busy
    _same_origin(request)
    if request.headers.get("content-type","").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415,"需要 JSON 请求")
    if not body.confirmed:
        raise HTTPException(400,"请先确认只读目录核验")
    async with _catalog_lock:
        provider = next((p for p in PROVIDERS if p["id"] == body.provider_id),None)
        catalog = _provider_cache.get(body.provider_id) or {}
        candidate = _binding_candidates().get((body.route_id,body.model_key))
        if not provider or candidate is None:
            raise HTTPException(409,"线路已改变，请刷新")
        if body.scope == "catalog" and (catalog.get("status") != "ok"
                or not 0 <= time.time()-(catalog.get("fetched_at") or 0) <= CACHE_SECONDS
                or not any(r.get("model_name")==body.model_name for r in catalog.get("rows",[]))):
            raise HTTPException(409,"线路或公开目录已改变，请刷新")
        route, model = candidate
        def verify(r,m):
            if body.scope == "inventory":
                return market_identity.verify_ticket(r,m,"inventory-directory:"+provider["id"],"","",body.ticket)
            return market_identity.verify_directory_ticket(r,m,body.provider_id,body.ticket)
        if not _directory_candidate(provider,route,model,body.model_name) or not verify(route,model):
            raise HTTPException(409,"线路身份已改变，请刷新")
        identity = market_identity.directory_identity(route)
        previous = _directory_cache.get(route["id"])
        if previous and hmac.compare_digest(previous["identity"],identity) and 0 <= time.time()-previous["checked_at"] < DIRECTORY_COOLDOWN:
            return _directory_evidence(provider,route,model,body.model_name,fresh=False)
        if _directory_busy:
            raise HTTPException(429,"正在核验其他线路，请稍后再试")
        _directory_busy = True
    try:
        try:
            ids = await relay_models.fetch_market_list(route["base_url"],route["api_key"])
        except relay_models.RelayModelsError:
            ids = None
        async with _catalog_lock:
            current = _binding_candidates().get((body.route_id,body.model_key))
            if (current is None or not _directory_candidate(provider,*current,body.model_name)
                    or not verify(*current)
                    or not hmac.compare_digest(market_identity.directory_identity(current[0]),identity)):
                raise HTTPException(409,"核验期间线路身份已改变，结果已丢弃")
            now = int(time.time())
            for key, value in list(_directory_cache.items()):
                if not 0 <= now-value["checked_at"] <= DIRECTORY_TTL:
                    _directory_cache.pop(key,None)
            if route["id"] not in _directory_cache and len(_directory_cache)>=128:
                _directory_cache.pop(min(_directory_cache,key=lambda k:_directory_cache[k]["checked_at"]))
            _directory_cache[route["id"]] = {"identity":identity,"checked_at":now,"ids":ids}
            return _directory_evidence(provider,*current,body.model_name,fresh=False)
    finally:
        _directory_busy = False


def _safe_route_activity(activity: dict | None, prices: dict | None = None, usage_module=None) -> dict | None:
    if not isinstance(activity, dict):
        return None
    keys = ("requests", "prompt", "completion", "estimated", "cache_read", "cache_write",
            "cache_write_1h", "completed", "failed", "interrupted", "last_seen")
    result = {key: max(0, int(activity.get(key) or 0)) for key in keys}
    result["last_day"] = _text(activity.get("last_day"), 10)
    raw_errors = activity.get("error_types")
    if isinstance(raw_errors, dict):
        safe_errors = {}
        for name, count in sorted(raw_errors.items(), key=lambda item: (-int(item[1] or 0), str(item[0])))[:6]:
            safe_name = "".join(ch for ch in str(name) if ch.isascii() and (ch.isalnum() or ch == "_"))[:80]
            if safe_name:
                safe_errors[safe_name] = max(0, int(count or 0))
        result["error_types"] = safe_errors
    else:
        result["error_types"] = {}
    if isinstance(prices, dict) and usage_module is not None:
        token_cost = usage_module.token_cost(result, prices)
        call_cost = usage_module.call_cost(result, prices)
        chosen = usage_module.chosen_cost(token_cost, call_cost, prices.get("billing", ""))
        if chosen is not None:
            result["cost_cny"] = round(chosen, 4)
            result["cost_basis"] = prices.get("billing") or ("token" if token_cost is not None else "call")
    return result


def _nonnegative(value):
    n = _number(value)
    return n if n is not None and n >= 0 else None


def _price_basis(status: dict) -> dict | None:
    data = status.get("data") if isinstance(status, dict) else None
    if not isinstance(data, dict) or _number(data.get("quota_per_unit")) != 500000:
        return None
    # Public New API top-up reference, not the user's coupon/subscription price.
    rate = _nonnegative(data.get("price"))
    return {"cny_rate": rate if data.get("quota_display_type") == "CNY" and rate and rate > 0 else None}


def _line_quote(row: dict, basis: dict | None, raw_expr) -> dict | None:
    """Only uniform New API rates or fully recognized single-tier expressions.
    Never evaluate upstream expressions or infer a missing coefficient as zero.
    """
    group = _nonnegative(row.get("group_ratio"))
    # auto_groups lists concrete groups eligible for an automatic chain.
    # Their concrete quotes are valid; only the automatic pseudo-group itself is ambiguous.
    if basis is None or group is None or row.get("group") in ("auto", "未注明分组"):
        return None
    kind = row.get("quota_type")
    mode = row.get("billing_mode")
    rates = {}
    if raw_expr not in (None, ""):
        if not isinstance(raw_expr, str) or len(raw_expr) > 2000 or mode not in ("", "tiered_expr"):
            return None
        match = re.fullmatch(r'\s*(?:v1:\s*)?tier\(\s*"[^"\\]{1,120}"\s*,\s*(.*?)\s*\)\s*', raw_expr, re.DOTALL)
        if not match:
            return None
        expression = match.group(1)
        decimal = r'(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)'
        fixed = re.fullmatch(r'fixed\(\s*(' + decimal + r')\s*\)', expression)
        if fixed and kind == 1:
            rates["request"] = _nonnegative(fixed.group(1))
        elif kind == 0 and not fixed:
            names = {"p": "input", "c": "output", "cr": "cache_read",
                     "cc": "cache_write", "cc1h": "cache_write_1h", "cc12h": "cache_write_12h",
                     "img": "image_input", "img_cr": "image_cache", "img_o": "image_output",
                     "ai": "audio_input", "ao": "audio_output"}
            for term in expression.split("+"):
                part = re.fullmatch(r'\s*([a-z0-9_]+)\s*\*\s*(' + decimal + r')\s*', term)
                if not part or part.group(1) not in names:
                    return None
                name = names[part.group(1)]
                if name in rates:
                    return None
                rates[name] = _nonnegative(part.group(2))
            if "input" not in rates or "output" not in rates:
                return None
        else:
            return None
    elif mode:
        return None
    elif kind == 1:
        rates["request"] = _nonnegative(row.get("model_price"))
    elif kind == 0:
        model = _nonnegative(row.get("model_ratio"))
        if model is None:
            return None
        rates["input"] = model * 2
        for key, field in (("output", "completion_ratio"), ("cache_read", "cache_ratio"),
                           ("cache_write", "create_cache_ratio")):
            ratio = _nonnegative(row.get(field))
            rates[key] = model * 2 * ratio if ratio is not None else None
    else:
        return None
    nominal = {key: _nonnegative(value * group) if value is not None else None for key, value in rates.items()}
    if not any(value is not None for value in nominal.values()):
        return None
    rate = basis["cny_rate"]
    cny = {key: _nonnegative(value * rate) if value is not None else None for key, value in nominal.items()} if rate else None
    return {"nominal": nominal, "cny": cny, "cny_rate": rate}


def _comparison_profile(summary: dict) -> dict:
    """One shared text-request workload, not a promise of future charges."""
    fallback = {"source": "example", "days": 0, "samples": 0, "estimated": 0,
                "prompt": 10000, "completion": 500, "cache_read": 0,
                "cache_write": 0, "cache_write_1h": 0, "cache_profile_available": False}
    for row in summary.get("by_kind", []) if isinstance(summary, dict) else []:
        if not isinstance(row, dict) or row.get("name") != "聊天":
            continue
        keys = ("requests", "prompt", "completion", "estimated", "cache_read", "cache_write", "cache_write_1h")
        values = {k: _nonnegative(row.get(k)) for k in keys}
        if any(v is None for v in values.values()):
            return fallback
        n = values["requests"]
        if n < 1 or values["prompt"] <= 0 or values["completion"] <= 0 or values["estimated"] > n:
            return fallback
        result = {"source": "home_chat", "days": 7, "samples": int(n), "estimated": int(values["estimated"])}
        for key in ("prompt", "completion", "cache_read", "cache_write", "cache_write_1h"):
            result[key] = values[key] / n
        result["cache_profile_available"] = (
            values["estimated"] == 0
            and values["cache_read"] + values["cache_write"] <= values["prompt"]
            and values["cache_write_1h"] <= values["cache_write"]
            and values["cache_read"] + values["cache_write"] > 0
        )
        return result
    return fallback


def _comparison_quote(row: dict, profile: dict) -> dict:
    """Price exactly 100 text requests on a common workload; no missing-rate guesses."""
    result = {}
    if row.get("price_scope") == "public_base":
        return result
    for currency in ("cny", "nominal"):
        rates = (row.get("price_quote") or {}).get(currency)
        if not isinstance(rates, dict) or row.get("pricing_available") is False:
            continue
        modes = {}
        for mode in ("plain", "cached"):
            if mode == "cached" and not profile["cache_profile_available"]:
                continue
            if row.get("quota_type") == 1:
                rate = _nonnegative(rates.get("request"))
                cost = None if rate is None else rate * 100
            elif row.get("quota_type") == 0:
                read = profile["cache_read"] if mode == "cached" else 0
                write = profile["cache_write"] if mode == "cached" else 0
                long_write = profile["cache_write_1h"] if mode == "cached" else 0
                # A published generic write rate is not proof of the 1h rate.
                amounts = {"input": max(0, profile["prompt"] - read - write),
                           "output": profile["completion"], "cache_read": read,
                           "cache_write": write - long_write, "cache_write_1h": long_write}
                cost = 0.0
                for field, amount in amounts.items():
                    if amount <= 0:
                        continue
                    rate = _nonnegative(rates.get(field))
                    if rate is None:
                        cost = None
                        break
                    cost += amount * rate * 100 / 1e6
            else:
                cost = None
            if cost is not None and math.isfinite(cost):
                modes[mode] = cost
        if modes:
            result[currency] = modes
    return result


def _normalize_payload(provider: dict, payload: dict, fetched_at: int, basis: dict | None = None) -> list[dict]:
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

    origin = _origin_key(provider["base"])
    configured_models = _configured_routes().get(origin, set())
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
                "configured_routes": [],
                "pricing_available": True,
                "monitor": None,
                "fetched_at": fetched_at,
                "price_url": provider["price_url"],
                "monitor_url": provider["monitor_url"],
            })
            rows[-1]["price_quote"] = _line_quote(rows[-1], basis, item.get("billing_expr"))
    return rows


def _normalize_codeflow(provider: dict, payload: dict, fetched_at: int) -> list[dict]:
    """Codeflow publishes per-million-token prices and its own CNY/USD credit rate.

    Its conditional rules are not equivalent to New API group multipliers.
    Only explicitly unconditional, nonnegative rates enter price comparisons.
    No invented group, protocol, account access, or cache price.
    """
    raw = payload.get("models")
    if not isinstance(raw, list) or not raw or len(raw) > MAX_MODELS:
        raise ValueError("Codeflow 未返回有效模型目录")
    rate = _nonnegative(payload.get("cnyPerUsd"))
    if not rate:
        rate = None
    names = set()
    rows = []
    fields = {"input": "inputPricePerMillionTokens", "output": "outputPricePerMillionTokens",
              "cache_read": "cachedInputPricePerMillionTokens", "cache_write": "cacheWritePricePerMillionTokens"}
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Codeflow 模型目录格式未知")
        name = _text(item.get("model"), 200)
        if not name or name in names:
            raise ValueError("Codeflow 模型 ID 缺失或重复")
        names.add(name)
        # Reuse the normal safe row envelope, without assuming a New API group.
        row = _normalize_payload(provider, {"data": [{
            "model_name": name, "quota_type": 0, "description": item.get("displayName"),
        }]}, fetched_at)[0]
        row["price_scope"] = "public_base"
        if item.get("rules") != []:
            row["billing_expr"] = "Codeflow 条件计费规则，请查看站方详情"
        else:
            nominal = {key: _nonnegative(item.get(field)) for key, field in fields.items()}
            if nominal["input"] is not None and nominal["output"] is not None:
                cny = {k: _nonnegative(v * rate) if v is not None else None
                       for k, v in nominal.items()} if rate else None
                row["price_quote"] = {"nominal": nominal, "cny": cny, "cny_rate": rate}
        rows.append(row)
    return rows


async def _read_public_json(url_value: str) -> dict:
    url = httpx.URL(url_value)
    if url.scheme != "https" or not url.host or url.userinfo or url.fragment:
        raise ValueError("价格接口地址不符合安全要求")
    async with asyncio.timeout(5):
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


async def _request_public_json(url_value: str, payload) -> dict:
    """向固定公开监控端点发起只读状态批量查询；不发送模型提示词或账户凭据。"""
    url = httpx.URL(url_value)
    if url.scheme != "https" or not url.host or url.userinfo or url.fragment:
        raise ValueError("监控接口地址不符合安全要求")
    if not isinstance(payload, list) or len(payload) > 500 or any(not isinstance(x, str) or len(x) > 220 for x in payload):
        raise ValueError("监控查询模型目录不符合安全要求")
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > 160 * 1024:
        raise ValueError("监控查询目录超过安全上限")
    address = await relay_models._pick_address(url)
    target = url.copy_with(host=address)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
        "Host": url.netloc.decode("ascii"),
        "User-Agent": "AnimalsHome-ModelMarket/1.0",
    }
    extensions = {"sni_hostname": url.host}
    async with asyncio.timeout(TOTAL_SECONDS):
        async with httpx.AsyncClient(timeout=httpx.Timeout(TOTAL_SECONDS), follow_redirects=False, trust_env=False) as client:
            request = client.build_request("POST", target, headers=headers, content=body, extensions=extensions)
            response = await client.send(request, stream=True)
            try:
                if response.status_code in (401, 403):
                    raise PermissionError("监控接口需要授权")
                if 300 <= response.status_code < 400:
                    raise RuntimeError(f"监控接口要求跳转（HTTP {response.status_code}）")
                if response.status_code >= 400:
                    raise RuntimeError(f"监控接口返回 HTTP {response.status_code}")
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("", "identity"):
                    raise ValueError("监控接口返回压缩内容，已停止读取")
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > MAX_BYTES:
                    raise ValueError("监控数据超过安全读取上限")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError("监控数据超过安全读取上限")
            finally:
                await response.aclose()
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("success") is False:
        raise ValueError("监控接口没有返回有效数据")
    return result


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
            "login_page": ("auth_or_private", "模型广场页面要求登录；尚未接入价格接口"),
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
            if provider.get("pricing_type") == "codeflow":
                rows = _normalize_codeflow(provider, payload, fetched_at)
            else:
                basis = None
                try:
                    status_payload = await asyncio.wait_for(_read_public_json(provider["base"] + "/api/status"), timeout=5)
                    basis = _price_basis(status_payload)
                except Exception:
                    # A pricing source remains usable even if its display/top-up metadata fails.
                    pass
                rows = _normalize_payload(provider, payload, fetched_at, basis)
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


def _monitor_status(raw: str) -> tuple[str, str]:
    value = _text(raw, 40).lower()
    mapping = {
        "healthy": ("healthy", "正常"), "up": ("healthy", "正常"), "ok": ("healthy", "正常"), "green": ("healthy", "正常"),
        "warning": ("warning", "波动"), "degraded": ("warning", "波动"), "yellow": ("warning", "波动"),
        "error": ("error", "异常"), "down": ("error", "异常"), "outage": ("error", "异常"), "red": ("error", "异常"),
    }
    return mapping.get(value, ("unknown", "未知"))


def _normalize_4router_monitor(payload: dict, now: int, source_name: str = "4router") -> list[dict]:
    """Parse public Check CX probes, never treat checks as customer requests."""
    timelines = payload.get("providerTimelines")
    stats = payload.get("availabilityStats")
    if not isinstance(timelines, list) or not isinstance(stats, dict) or len(timelines) > MAX_MODELS:
        raise ValueError("4router 监控目录格式未知")
    rows = []
    statuses = {"operational": ("healthy", "正常"), "degraded": ("warning", "波动"),
                "failed": ("error", "异常"), "error": ("error", "异常")}
    for timeline in timelines:
        if not isinstance(timeline, dict) or not isinstance(timeline.get("latest"), dict):
            continue
        latest = timeline["latest"]
        model, name = _text(latest.get("model"), 200), _text(latest.get("name"), 120)
        if not model or not name:
            continue
        try:
            checked = datetime.fromisoformat(_text(latest.get("checkedAt"), 50).replace("Z", "+00:00"))
            updated = int(checked.timestamp()) if checked.tzinfo else None
        except (ValueError, OverflowError, OSError):
            updated = None
        status, label = statuses.get(latest.get("status"), ("unknown", "未知"))
        if updated is None or not -30 <= now - updated <= 600:
            status, label = "unknown", "探测时间过旧或未知"
        windows = stats.get(timeline.get("id"), []) if isinstance(timeline.get("id"), str) else []
        week = [x for x in windows if isinstance(x, dict) and x.get("period") == "7d"] if isinstance(windows, list) else []
        count, rate = None, None
        if len(week) == 1:
            total, normal = week[0].get("totalChecks"), week[0].get("operationalCount")
            if type(total) is int and type(normal) is int and 0 <= normal <= total <= 10**8:
                count = total
                rate = round(normal * 100 / total, 2) if total else None
        rows.append({"model_name": model, "group": name,
                     "status": status, "label": label,
                     "success_rate": rate, "probe_checks": count, "total_requests": None,
                     "sample_kind": "probe", "sample_sufficient": bool(count),
                     "latency_ms": _nonnegative(latest.get("latencyMs")), "average_use_time_sec": None,
                     "updated_at": updated, "time_window": "近7天探测",
                     "source": source_name + " 公开探测（探测名称匹配）"})
    if not rows:
        raise ValueError("公开监控目录没有有效探测条目")
    return rows


def _normalize_jixiang_logs(payload: dict, now: int) -> list[dict]:
    """Published log statistics, not probes or per-key entitlement evidence."""
    items = payload.get("models")
    window = payload.get("window_minutes")
    collected = _nonnegative(payload.get("collected_at"))
    if (payload.get("metric_source") != "logs" or not isinstance(items, list)
            or len(items) > MAX_MODELS or type(window) is not int or not 1 <= window <= 1440):
        raise ValueError("即享监控日志格式或统计口径未知")
    fresh = collected is not None and -30 <= now - collected <= 600
    rows = []
    statuses = {"available": ("healthy", "正常"), "unavailable": ("error", "异常")}
    for item in items:
        if not isinstance(item, dict) or item.get("count_source") != "logs":
            continue
        model = _text(item.get("model"), 200)
        if not model:
            continue
        total, normal = item.get("calls"), item.get("successes")
        valid = type(total) is int and type(normal) is int and 0 <= normal <= total <= 10**8
        count = total if valid else None
        rate = round(normal * 100 / total, 2) if valid and total else None
        status, label = statuses.get(_text(item.get("current_status"), 40), ("unknown", "未知"))
        if not fresh:
            status, label = "unknown", "日志采集时间过旧或未知"
        group = _text(item.get("group"), 120)
        p50 = _nonnegative(item.get("response_p50"))
        first = _nonnegative(item.get("first_token_p50"))
        rows.append({"model_name": model, "group": group or "跨分组日志汇总",
                     "exact_billing_group": group or None,
                     "status": status, "label": label,
                     "success_rate": rate, "total_requests": count,
                     "sample_sufficient": bool(count),
                     "latency_ms": p50 * 1000 if p50 is not None else None,
                     "first_token_p50_ms": first * 1000 if first is not None else None,
                     "average_use_time_sec": None, "updated_at": collected,
                     "time_window": str(window) + "分钟日志",
                     "source": "即享公开调用日志"})
    if not rows:
        raise ValueError("即享未返回有效调用日志")
    return rows


def _public_percent(value):
    value = _number(value)
    return value if value is not None and 0 <= value <= 100 else None


def _normalize_micu_performance(payload: dict, now: int) -> list[dict]:
    """Published group/model aggregates; no request denominator or source timestamp."""
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("enabled") is not True:
        raise ValueError("米醋公开模型性能尚未启用")
    groups, window = data.get("groups"), data.get("window_hours")
    if (not isinstance(groups, dict) or len(groups) > 200 or type(window) is not int
            or not 1 <= window <= 168):
        raise ValueError("米醋模型性能格式未知")
    rows = []
    for group, items in groups.items():
        if not isinstance(group, str) or not group or len(group)>120 or not isinstance(items,list):
            continue
        if len(items)>MAX_MODELS or len(rows)+len(items)>MAX_MODELS:
            raise ValueError("米醋公开模型目录超过上限")
        for item in items:
            if not isinstance(item,dict):
                continue
            name = item.get("model_name")
            rate = _public_percent(item.get("success_rate"))
            if not isinstance(name,str) or not name or len(name)>200 or rate is None:
                continue
            rows.append({"model_name":name,"group":group,"exact_billing_group":group,
                         "status":"unknown","label":"站方统计，样本数未知",
                         "reported_success_rate":rate,"success_rate":None,"total_requests":None,
                         "sample_kind":"reported","sample_sufficient":False,
                         "latency_ms":_nonnegative(item.get("avg_latency_ms")),
                         "first_token_avg_ms":_nonnegative(item.get("avg_ttft_ms")) if item.get("has_ttft") is True else None,
                         "updated_at":None,"observed_at":now,
                         "time_window":str(window)+"小时站方汇总",
                         "source":"米醋公开模型性能（未公布样本数及统计更新时间）"})
    if not rows:
        raise ValueError("米醋公开模型性能暂未返回有效记录")
    return rows


def _normalize_micu_groups(payload: dict, now: int) -> list[dict]:
    items = payload.get("data")
    if not isinstance(items,list) or len(items)>200:
        return []
    rows = []
    for item in items:
        if not isinstance(item,dict):
            continue
        name,stamp = item.get("group_name"),_number(item.get("updated_at"))
        if not isinstance(name,str) or not name or len(name)>120:
            continue
        fresh = stamp is not None and -30 <= now-stamp <= 900
        rows.append({"group":name,"reported_rate":_public_percent(item.get("availability_rate")),
                     "updated_at":stamp,"fresh":fresh,
                     "reported_online":item.get("is_online") if type(item.get("is_online")) is bool else None})
    return rows


async def _load_monitor(provider: dict, force: bool = False) -> dict:
    provider_id = provider["id"]
    monitor_type = provider.get("monitor_type")
    cached = _monitor_cache.get(provider_id)
    now = int(time.time())
    if not monitor_type:
        return {"status": "not_integrated", "rows": [], "fetched_at": 0, "message": provider.get("monitor_note", "")}
    if not force and cached and 0 <= now - cached.get("attempted_at", cached.get("fetched_at",0)) < MONITOR_CACHE_SECONDS:
        return cached
    try:
        async with _fetch_semaphore:
            if monitor_type == "dzzi":
                page, heartbeat = await asyncio.gather(
                    _read_public_json("https://status.dzzi.ai/api/status-page/a"),
                    _read_public_json("https://status.dzzi.ai/api/status-page/heartbeat/a"),
                )
                heartbeats = heartbeat.get("heartbeatList") if isinstance(heartbeat.get("heartbeatList"), dict) else {}
                rows = []
                for group in page.get("publicGroupList", []) if isinstance(page.get("publicGroupList"), list) else []:
                    if not isinstance(group, dict):
                        continue
                    group_name = _text(group.get("name"), 120)
                    for monitor in group.get("monitorList", []) if isinstance(group.get("monitorList"), list) else []:
                        if not isinstance(monitor, dict) or monitor.get("type") == "group":
                            continue
                        monitor_id = str(monitor.get("id") or "")
                        history = heartbeats.get(monitor_id, [])
                        history = history if isinstance(history, list) else []
                        latest = history[-1] if history and isinstance(history[-1], dict) else {}
                        raw_status = latest.get("status")
                        status = "healthy" if raw_status == 1 else "error" if raw_status == 0 else "unknown"
                        recent = [x for x in history[-24:] if isinstance(x, dict) and x.get("status") in (0, 1)]
                        rate = round(sum(1 for x in recent if x.get("status") == 1) * 100 / len(recent), 1) if recent else None
                        rows.append({
                            "model_name": _text(monitor.get("name"), 180),
                            "group": group_name,
                            "status": status,
                            "label": {"healthy": "正常", "error": "异常", "unknown": "未知"}[status],
                            "success_rate": rate,
                            "total_requests": None,
                            "sample_kind": "probe", "probe_checks": len(recent),
                            "sample_sufficient": bool(recent),
                            "latency_ms": _nonnegative(latest.get("ping")),
                            "average_use_time_sec": None,
                            "updated_at": _text(latest.get("time"), 40),
                            "time_window": "最近24次探测",
                            "source": "大肘子公开监控",
                        })
                result = {"status": "ok", "rows": rows, "fetched_at": now, "message": ""}
            elif monitor_type == "jumeng":
                payload = await _read_public_json("https://api.jumengai.net/model-status/api/model-status?window=6h&source=auto")
                rows = []
                for item in payload.get("data", []) if isinstance(payload.get("data"), list) else []:
                    if not isinstance(item, dict):
                        continue
                    status, label = _monitor_status(item.get("current_status"))
                    for group in _groups(item.get("enable_groups")) or ["监控目录"]:
                        rows.append({
                            "model_name": _text(item.get("model_name"), 200),
                            "group": group,
                            "status": status,
                            "label": _text(item.get("current_status_label"), 40) or label,
                            "success_rate": _number(item.get("success_rate")),
                            "total_requests": _number(item.get("total_requests")),
                            "latency_ms": None,
                            "average_use_time_sec": _number(item.get("average_use_time_sec")),
                            "updated_at": _number(payload.get("updated_at")),
                            "time_window": _text(payload.get("time_window"), 20) or "6h",
                            "source": "聚梦公开模型监控",
                            "quota_type": item.get("quota_type") if type(item.get("quota_type")) is int else None,
                        })
                result = {"status": "ok", "rows": rows, "fetched_at": now,
                          "message": "", "source_updated_at": _number(payload.get("updated_at"))}
            elif monitor_type == "embed":
                base = provider.get("monitor_base", "")
                config = await _read_public_json(base + "/api/model-status/embed/config/selected")
                selected = config.get("data") if isinstance(config.get("data"), list) else []
                if not selected:
                    result = {"status": "ok", "rows": [], "fetched_at": now, "message": ""}
                else:
                    window = _text(config.get("time_window"), 12)
                    if window not in ("30m", "1h", "6h", "12h", "24h"):
                        window = "1h"
                    payload = await _request_public_json(
                        base + "/api/model-status/embed/status/batch?window=" + window,
                        selected,
                    )
                    group_by_model = {}
                    for group in config.get("custom_groups", []) if isinstance(config.get("custom_groups"), list) else []:
                        if not isinstance(group, dict):
                            continue
                        group_name = _text(group.get("name"), 120)
                        for model_name in _groups(group.get("models")):
                            group_by_model[model_name] = group_name
                    rows = []
                    for item in payload.get("data", []) if isinstance(payload.get("data"), list) else []:
                        if not isinstance(item, dict):
                            continue
                        status, label = _monitor_status(item.get("current_status"))
                        slots = item.get("slot_data") if isinstance(item.get("slot_data"), list) else []
                        slot_requests = sum((_number(slot.get("total_requests")) or 0) for slot in slots if isinstance(slot, dict))
                        slot_success = sum((_number(slot.get("success_count")) or 0) for slot in slots if isinstance(slot, dict))
                        total_requests = _number(item.get("total_requests"))
                        if total_requests is None:
                            total_requests = slot_requests or None
                        success_rate = _number(item.get("success_rate"))
                        if success_rate is None and slot_requests > 0:
                            success_rate = round(slot_success * 100 / slot_requests, 2)
                        model_name = _text(item.get("model_name") or item.get("display_name"), 200)
                        if not model_name:
                            continue
                        rows.append({
                            "model_name": model_name,
                            "group": group_by_model.get(model_name, "监控目录"),
                            "status": status,
                            "label": label,
                            "success_rate": success_rate,
                            "total_requests": total_requests,
                            "latency_ms": _number(item.get("response_time_p50_ms")),
                            "first_token_p50_ms": _number(item.get("first_token_p50_ms")),
                            "empty_rate": _number(item.get("empty_rate")),
                            "average_use_time_sec": None,
                            "updated_at": now,
                            "time_window": _text(item.get("time_window"), 20) or window,
                            "sample_sufficient": item.get("sample_sufficient") if isinstance(item.get("sample_sufficient"), bool) else None,
                            "source": provider["name"] + "公开模型监控",
                        })
                    result = {"status": "ok", "rows": rows, "fetched_at": now, "message": ""}
            elif monitor_type in ("4router", "timi_probe"):
                url = ("https://status.4router.net/api/dashboard?trendPeriod=7d" if monitor_type == "4router"
                       else "https://status.timicc.com/api/dashboard?trendPeriod=7d")
                payload = await _read_public_json(url)
                rows = _normalize_4router_monitor(payload, now, provider["name"])
                result = {"status": "ok", "rows": rows, "fetched_at": now, "message": ""}
            elif monitor_type == "jixiang_logs":
                payload = await _read_public_json("https://online.jixiangai.xyz/api/status")
                rows = _normalize_jixiang_logs(payload, now)
                result = {"status": "ok", "rows": rows, "fetched_at": now, "message": ""}
            elif monitor_type == "micu_performance":
                base = provider["base"] + "/api/monitoring/public/"
                performance, groups = await asyncio.gather(_read_public_json(base+"model-performance"),
                                                           _read_public_json(base+"groups"),return_exceptions=True)
                if isinstance(performance,Exception):
                    raise performance
                rows = _normalize_micu_performance(performance,now)
                group_rows = _normalize_micu_groups(groups,now) if isinstance(groups,dict) else []
                result = {"status":"ok","rows":rows,"fetched_at":now,
                          "group_observations":group_rows,"message":"站方性能汇总未公布模型请求次数"}
            elif monitor_type == "apistar":
                payload = await _read_public_json("https://channels.apistar.com.cn/status.json")
                rows = []
                for tab in payload.get("tabs", []) if isinstance(payload.get("tabs"), list) else []:
                    if not isinstance(tab, dict):
                        continue
                    for item in tab.get("channels", []) if isinstance(tab.get("channels"), list) else []:
                        if not isinstance(item, dict):
                            continue
                        status, label = _monitor_status(item.get("status"))
                        rows.append({
                            "model_name": _text(item.get("name"), 180),
                            "group": _text(tab.get("name"), 120),
                            "status": status,
                            "label": label,
                            "success_rate": _number(item.get("success_rate")),
                            "total_requests": _number(item.get("calls")),
                            "latency_ms": _number(item.get("ms")),
                            "average_use_time_sec": None,
                            "updated_at": _number(item.get("last_probe")) or _number(payload.get("updated_at")),
                            "time_window": str(payload.get("calls_window_days") or "") + "天调用统计",
                            "source": "星辰公开渠道监控",
                        })
                result = {"status": "ok", "rows": rows, "fetched_at": now, "message": "",
                          "source_updated_at": _number(payload.get("updated_at"))}
            else:
                result = {"status": "not_integrated", "rows": [], "fetched_at": 0, "message": ""}
        # Empty upstream payloads are not evidence of a working live source.
        if result.get("status") == "ok" and not result.get("rows"):
            raise ValueError("公开监控暂未返回有效条目")
        result["attempted_at"] = now
        _monitor_cache[provider_id] = result
        return result
    except Exception as error:
        message = "监控数据暂时无法读取"
        if isinstance(error, PermissionError):
            message = "监控接口需要登录"
        elif isinstance(error, TimeoutError):
            message = "监控接口读取超时"
        elif isinstance(error, (ValueError, LookupError, RuntimeError)):
            message = str(error)
        if cached and cached.get("rows"):
            result = {**cached, "status": "stale", "message": message, "attempted_at":now}
        else:
            result = {"status": "unavailable", "rows": [], "fetched_at": 0, "message": message, "attempted_at":now}
        _monitor_cache[provider_id] = result
        return result


def _current_monitor_observation(provider_id, row, source_status, now):
    observed = dict(row)
    if observed.get("total_requests") == 0 or observed.get("sample_sufficient") is False:
        observed.update(status="unknown", label="样本不足" if observed.get("sample_kind")!="reported" else "站方统计，样本数未知", success_rate=None)
    if source_status != "ok":
        observed.update(status="unknown", label="旧监控数据", success_rate=None, reported_success_rate=None)
    if provider_id in ("jumeng","apistar"):
        stamp = _number(observed.get("updated_at"))
        max_age = 1800 if provider_id=="apistar" else 600
        if stamp is None or not -30 <= now-stamp <= max_age:
            observed.update(status="unknown",label="站方观测时间过旧或未知",success_rate=None)
    if provider_id=="dzzi":
        try:
            from datetime import timezone
            stamp = datetime.fromisoformat(observed.get("updated_at") or "")
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            fresh = -30 <= now-stamp.timestamp() <= 600
        except (TypeError,ValueError,OverflowError,OSError):
            fresh = False
        if not fresh:
            observed.update(status="unknown",label="探测时间过旧或未知",success_rate=None)
    return observed


def _monitor_match_key(value: str) -> str:
    text = _text(value, 220).casefold()
    text = re.sub(r"^\[[^\]]+\]\s*|^【[^】]+】\s*", "", text)
    text = text.replace("claude-", "")
    return re.sub(r"[^a-z0-9]+", "", text)


def _match_monitor(provider_id: str, model_name: str, monitor_rows: list[dict], group: str | None = None) -> dict | None:
    if provider_id in ("4router", "timi"):
        # Probe name is only a naming match, not independent proof of group access.
        exact = [r for r in monitor_rows if r.get("model_name") == model_name and r.get("group") == group]
        return exact[0] if len(exact) == 1 else None
    if provider_id == "micu":
        exact = [r for r in monitor_rows if r.get("model_name")==model_name and r.get("exact_billing_group")==group]
        return exact[0] if len(exact)==1 else None
    if provider_id == "jixiang":
        # Prefer exact group rows; use one model-wide aggregate only when unambiguous.
        matching = [r for r in monitor_rows if r.get("model_name") == model_name]
        exact = [r for r in matching if r.get("exact_billing_group") == group and group]
        aggregate = [r for r in matching if not r.get("exact_billing_group")]
        selected = exact or aggregate
        return selected[0] if len(selected) == 1 else None
    candidates = []
    exact = []
    wanted = _text(model_name, 220).casefold()
    key = _monitor_match_key(model_name)
    for item in monitor_rows:
        candidate_name = _text(item.get("model_name"), 220)
        if not candidate_name:
            continue
        if candidate_name.casefold() == wanted:
            exact.append(item)
        elif key and _monitor_match_key(candidate_name) == key:
            candidates.append(item)
    matches = exact if exact else (candidates if provider_id == "dzzi" else [])
    if provider_id == "dzzi":
        # 大肘子的 Opus 探测条目明确属于「官KEY-Claude」组；不把它误套到 Kiro 按次模型。
        matches = [m for m in matches if m.get("group") == "官KEY-Claude" and model_name.startswith("[官KEY]")]
    if len(matches) != 1:
        return None
    return matches[0]


def _monitor_only_rows(provider: dict, monitor_rows: list[dict], configured_models: set[str]) -> list[dict]:
    rows = []
    # Preserve public monitoring evidence even when the price catalogue is incomplete.
    # A monitoring name is not an entitlement, a billing group, or a quote.
    counts = {}
    for item in monitor_rows:
        key = (_text(item.get("model_name"), 200), _text(item.get("group"), 120) or "监控目录")
        counts[key] = counts.get(key, 0) + 1
    for item in monitor_rows:
        model_name = _text(item.get("model_name"), 200)
        group = _text(item.get("group"), 120) or "监控目录"
        if not model_name:
            continue
        key = (model_name, group)
        if counts[key] != 1:
            continue
        rows.append({
            "id": provider["id"] + "|monitor|" + model_name + "|" + group,
            "provider_id": provider["id"], "provider": provider["name"],
            "model_name": model_name, "group": group, "group_ratio": None,
            "group_description": "监控目录名称，非已验证的计费分组",
            "group_listed": None, "auto_group": False,
            "quota_type": item.get("quota_type") if type(item.get("quota_type")) is int else None,
            "model_ratio": None, "model_price": None, "completion_ratio": None,
            "cache_ratio": None, "create_cache_ratio": None, "billing_mode": "",
            "billing_expr": "", "ordinary_pricing": False, "protocols": [],
            "vendor": "", "tags": "", "description": "该条记录来自公开监控目录；没有匹配到独立报价",
            "configured": model_name.casefold() in configured_models,
            "configured_routes": [],
            "pricing_available": False, "monitor": item,
            "fetched_at": 0, "price_url": provider["price_url"], "monitor_url": provider["monitor_url"],
        })
    return rows


def _own_feed_inventory(providers, rows, declarations, route_declarations, binding_candidates, activity, configured_prices, usage_module,
                        recent_activity=None, source_status=None):
    """Read-only inventory of saved ordinary routes, independent of catalogue presence.
    Never expose endpoint URLs, credentials, or raw upstream lists. Only scoped, expiring action receipts.
    """
    from collections import Counter
    routes = normalize_custom_model_routes(SETTINGS.get("custom_model_routes"))
    all_ids = Counter(r["id"] for setting in ("custom_model_routes", SEAT_ROUTES_KEY)
                      for r in normalize_custom_model_routes(SETTINGS.get(setting)))
    all_origins = {}
    for provider in providers:
        all_origins.setdefault(_origin_key(provider["base"]), []).append(provider)
    price_rows = {}
    actions_by_route = {}
    for row in rows:
        if row.get("pricing_available") is True and row.get("provider_id") and row.get("model_name"):
            price_rows.setdefault((row["provider_id"],row["model_name"]), []).append(row)
            for entry in row.get("configured_routes",[]):
                association = entry.get("group_association") or {}
                if not association.get("route_ticket") or (association.get("status")=="owner_declared" and association.get("scope")=="route"):
                    continue
                route_id = entry.get("route_id")
                if not route_id:
                    continue
                action = {"provider_id":row["provider_id"],"route_id":route_id,"model_key":entry["model_key"],
                          "model_name":row["model_name"],"group":row["group"],"scope":"route","clear":False,
                          "ticket":association["route_ticket"],"coverage":association["route_coverage"],
                          "total":association["route_total"],"description":row.get("group_description","")}
                actions_by_route.setdefault(route_id,{}).setdefault((row["provider_id"],row["group"]),action)
    recent_activity = recent_activity or {}
    source_status = source_status or {}
    result = []
    for route in routes:
        if route["id"].startswith("seat_"):
            continue
        found = all_origins.get(_origin_key(route.get("base_url")), [])
        provider = found[0] if len(found)==1 else None
        unique = all_ids[route["id"]]==1
        whole = route_declarations.get(route["id"]) if unique else None
        models = []
        check = None
        for model in route["models"]:
            key = (route["id"],model["key"])
            candidate = binding_candidates.get(key)
            eligible = unique and candidate is not None
            matches = price_rows.get((provider["id"],model["model"]),[]) if provider else []
            group = None
            status = "unknown"
            if eligible and provider:
                saved = whole or declarations.get(key)
                if saved and saved.get("group_name"):
                    declared = saved["group_name"]
                    described = (market_identity.route_description(whole,route,provider["id"],declared)
                                 if whole is not None else market_identity.describe(saved,route,model,provider["id"],declared))
                    status = described["status"]
                    if status == "owner_declared":
                        group = declared
                else:
                    status = "unassigned"
            exact = [r for r in matches if r.get("group")==group and _concrete_group(r)] if group else []
            if group and len(exact)!=1:
                status = "group_not_in_catalog"
            # Only a fresh, unique, explicitly declared group may supply the
            # price on a saved model. Never pick the lowest same-name quote.
            quote = None
            if group and provider and source_status.get(provider["id"])=="ok" and len(exact)==1:
                row = exact[0]
                if row.get("price_scope") != "public_base":
                    quote = {k:row.get(k) for k in ("price_quote","comparison_quote","quota_type","billing_expr",
                                                  "group_ratio","group_description","fetched_at","monitor")}
            group_price_status = ("unassigned" if not group else
                                  "source_unknown" if source_status.get(provider["id"])!="ok" else
                                  "ambiguous" if len(exact)>1 else
                                  "not_listed" if not exact else
                                  "quoted" if quote and quote.get("price_quote") else "unknown_price")
            usage = _safe_route_activity(activity.get(key),configured_prices.get(route["id"]),usage_module) if eligible else None
            recent = _safe_route_activity(recent_activity.get(key)) if eligible else None
            evidence = None
            if eligible and provider:
                evidence = _directory_evidence(provider,route,model,model["model"],fresh=False)
                if evidence is not None and check is None:
                    check = {"provider_id":provider["id"],"route_id":route["id"],"model_key":model["key"],
                             "model_name":model["model"],"scope":"inventory","confirmed":True,
                             "ticket":market_identity.ticket(route,model,"inventory-directory:"+provider["id"],"","")}
            public = "unknown"
            if provider and source_status.get(provider["id"]) == "ok":
                public = "listed" if matches else "not_listed"
            models.append({"model_name":_text(model["model"],200),
                           "model_key":_text(model["key"],200),
                           "protocol":"anthropic" if model.get("protocol")=="anthropic" else "openai",
                           "catalog_count":len(matches),"public_directory":public,"directory_evidence":evidence,
                           "group":group,"group_status":status,"group_price_status":group_price_status,
                           "group_quote":quote,"activity":usage,"recent_activity":recent})
        cache = _directory_cache.get(route["id"]) if check else None
        discovery = None
        if cache and hmac.compare_digest(cache["identity"],market_identity.directory_identity(route)) and 0 <= time.time()-cache["checked_at"] <= DIRECTORY_TTL:
            ids = cache["ids"]
            if ids is not None:
                saved_ids = {m["model"] for m in route["models"]}
                new_ids = ids-saved_ids
                # Only expose new IDs independently present in a fresh public price
                # catalogue; arbitrary upstream strings remain server-side.
                known = sorted(name for pid,name in price_rows if pid==provider["id"] and name in new_ids) if source_status.get(provider["id"])=="ok" else []
                discovery = {"directory_count":len(ids),"new_count":len(new_ids),
                             "public_new_ids":known[:60],"public_new_count":len(known),
                             "checked_at":cache["checked_at"]}
        management = None
        if unique and provider and route["models"] and all((route["id"],m["key"]) in binding_candidates for m in route["models"]):
            current_group = whole.get("group_name") if whole else None
            current = market_identity.route_description(whole,route,provider["id"],current_group or "")
            legacy_groups = sorted({m["group"] for m in models if m["group"]}) if whole is None else []
            choices = [action for (pid,_),action in actions_by_route.get(route["id"],{}).items()
                       if pid==provider["id"] and source_status.get(pid)=="ok"]
            clear = None
            if (current or {}).get("status")=="owner_declared":
                m = route["models"][0]
                clear = {"provider_id":provider["id"],"route_id":route["id"],"model_key":m["key"],"model_name":m["model"],
                         "group":current_group,"scope":"inventory_clear","clear":True,
                         "ticket":market_identity.inventory_clear_ticket(route,provider["id"],current_group,whole,declarations)}
            management = {"current_group":current_group if clear else None,"status":(current or {}).get("status","unassigned"),
                          "legacy_groups":legacy_groups,"choices":sorted(choices,key=lambda a:a["group"]),"clear":clear}
        result.append({"route_id":_text(route["id"],200),"route_name":_text(route.get("name"),120) or _text(route["id"],200),
                       "endpoint_bucket":market_identity.endpoint_bucket(route["base_url"]),
                       "provider_id":provider["id"] if provider else None,
                       "provider":provider["name"] if provider else "未匹配收录站点",
                       "ambiguous":not unique,"models":models,"directory_check":check,"discovery":discovery,
                       "group_management":management})
    return result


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
        results, monitor_results = await asyncio.gather(
            asyncio.gather(*(_load_provider(provider, force) for provider in PROVIDERS)),
            asyncio.gather(*(_load_monitor(provider, force) for provider in PROVIDERS)),
        )
        public_history = await asyncio.to_thread(market_catalog_history.update_and_read,
                                                   PROVIDERS,results,int(time.time()),CACHE_SECONDS)
        result_by_id = {result["provider_id"]: result for result in results}
        monitor_by_id = {provider["id"]: result for provider, result in zip(PROVIDERS, monitor_results)}
        configured_by_origin = _configured_routes()
        configured_origins = set(configured_by_origin)
        route_index = _configured_route_index()
        usage_module = None
        try:
            import usage_log as usage_module
            activity_rows = usage_module.route_model_activity(30)
            configured_prices = usage_module.load_prices().get("routes", {})
        except Exception:
            activity_rows = []
            configured_prices = {}
        activity_by_route_model = {
            (str(item.get("route") or ""), str(item.get("model") or "")): item
            for item in activity_rows if isinstance(item, dict)
        }
        try:
            recent_rows = usage_module.route_model_activity(2) if usage_module else []
        except Exception:
            recent_rows = []
        recent_by_route_model = {(str(item.get("route") or ""),str(item.get("model") or "")):item
                                 for item in recent_rows if isinstance(item,dict)}
        try:
            profile = _comparison_profile(usage_module.summary(7) if usage_module else {})
        except Exception:
            profile = _comparison_profile({})
        try:
            declarations = market_identity.read_all()
            route_declarations = market_identity.read_routes()
            binding_candidates = _binding_candidates()
        except (sqlite3.Error, OSError):
            declarations = {}
            route_declarations = {}
            binding_candidates = {}
        providers = []
        models = []
        for provider in PROVIDERS:
            result = result_by_id[provider["id"]]
            monitor = monitor_by_id[provider["id"]]
            origin = _origin_key(provider["base"])
            monitor_rows = monitor.get("rows") or []
            rows = [dict(row) for row in result["rows"]]
            group_counts = {}
            for listed in rows:
                if _concrete_group(listed):
                    key = (listed["group"],listed["model_name"])
                    group_counts[key] = group_counts.get(key,0) + 1
            for row in rows:
                row["configured"] = row["model_name"].casefold() in configured_by_origin.get(origin, set())
                matches = route_index.get((origin, row["model_name"].casefold()), [])
                row["configured_routes"] = []
                row["group_configured"] = False
                for route_info in matches:
                    route_copy = dict(route_info)
                    activity = activity_by_route_model.get((route_info["route_id"], route_info["model_key"]))
                    route_copy["activity"] = _safe_route_activity(
                        activity, configured_prices.get(route_info["route_id"]), usage_module
                    )
                    pair = (route_info["route_id"], route_info["model_key"])
                    candidate = binding_candidates.get(pair)
                    if candidate:
                        route_copy["directory_evidence"] = _directory_evidence(
                            provider,*candidate,row["model_name"],
                            fresh=result["status"] == "ok" and 0 <= time.time()-(result.get("fetched_at") or 0) <= CACHE_SECONDS)
                        route_copy["group_association"] = _association(
                            row, provider, *candidate, declarations.get(pair),
                            fresh=result["status"] == "ok" and time.time() - (result.get("fetched_at") or 0) <= CACHE_SECONDS,
                        )
                    association = route_copy.get("group_association") or {}
                    if candidate and association and group_counts.get((row["group"],row["model_name"])) != 1:
                        association = {"status":"ambiguous_quote"}
                        route_copy["group_association"] = association
                    if candidate and association and association["status"] != "ambiguous_quote":
                        saved_route, saved_model = candidate
                        whole = route_declarations.get(saved_route["id"])
                        current = market_identity.route_description(whole, saved_route, provider["id"], row["group"])
                        if current is not None:
                            association = current
                        else:
                            association = {**association, "scope": "model"}
                        # Expose an explicit route-wide action, not an inferred group.
                        complete = all((saved_route["id"], m["key"]) in binding_candidates for m in saved_route["models"])
                        if complete and result["status"] == "ok" and 0 <= time.time()-(result.get("fetched_at") or 0) <= CACHE_SECONDS:
                            association["route_ticket"] = market_identity.route_ticket(saved_route, provider["id"], row["group"], whole, declarations)
                            legacy_groups = set()
                            for m in saved_route["models"]:
                                record = declarations.get((saved_route["id"],m["key"]))
                                if record and record.get("group_name") and market_identity.describe(record,saved_route,m,provider["id"],record["group_name"])["status"] == "owner_declared":
                                    legacy_groups.add(record["group_name"])
                            association["legacy_groups"] = sorted(legacy_groups) if whole is None else []
                            association["route_coverage"] = sum(group_counts.get((row["group"],m["model"])) == 1 for m in saved_route["models"])
                            association["route_total"] = len(saved_route["models"])
                        route_copy["group_association"] = association
                    route_copy["group_match"] = association.get("status", "unknown")
                    if association.get("status") == "owner_declared":
                        row["group_configured"] = True
                    elif association.get("status") == "declared_elsewhere":
                        route_copy["activity"] = None
                        route_copy["directory_evidence"] = None
                    row["configured_routes"].append(route_copy)
                row["monitor"] = _match_monitor(provider["id"], row["model_name"], monitor_rows, row["group"])
            matched_monitor_ids = {id(row["monitor"]) for row in rows if row.get("monitor") is not None}
            unmatched = [item for item in monitor_rows if id(item) not in matched_monitor_ids]
            rows.extend(_monitor_only_rows(provider, unmatched, configured_by_origin.get(origin, set())))
            for row in rows:
                if row.get("monitor"):
                    row["monitor"] = _current_monitor_observation(provider["id"],row["monitor"],monitor.get("status"),time.time())
            providers.append({
                "id": provider["id"], "name": provider["name"],
                "price_url": provider["price_url"], "monitor_url": provider["monitor_url"],
                "status": result["status"], "message": result["message"],
                "model_count": result["model_count"], "fetched_at": result["fetched_at"],
                "configured": origin in configured_origins,
                "monitor_status": monitor.get("status", "not_integrated"),
                "monitor_message": monitor.get("message", ""),
                "monitor_count": len(monitor_rows),
                "monitor_fetched_at": monitor.get("fetched_at", 0),
                "monitor_attempted_at": monitor.get("attempted_at", 0),
                "monitor_group_observations": monitor.get("group_observations",[]) if monitor.get("status")=="ok" else [],
            })
            for row in rows:
                row["comparison_quote"] = _comparison_quote(row, profile) if result["status"] == "ok" and row.get("pricing_available") is not False else {}
            models.extend(rows)
        return {
            "providers": providers,
            "models": models,
            "comparison_profile": profile,
            "public_history": public_history,
            "own_routes": _own_feed_inventory(PROVIDERS, models, declarations, route_declarations, binding_candidates,
                                              activity_by_route_model, configured_prices, usage_module,
                                              recent_by_route_model, {p["id"]:p["status"] for p in providers}),
            "generated_at": int(time.time()),
            "cache_seconds": CACHE_SECONDS,
            "refresh_limited": limited,
            "note": "单价按已验证的站点公开计费格式计算；人民币仅为公开充值参考价，不含账户优惠；未知和条件价格不排名。",
        }

@router.get("/api/model-market/catalog")
async def get_catalog(request: Request):
    _same_origin(request)
    return JSONResponse(await build_catalog(False), headers={"Cache-Control": "no-store"})


@router.post("/api/model-market/refresh")
async def refresh_catalog(request: Request):
    _same_origin(request)
    return JSONResponse(await build_catalog(True), headers={"Cache-Control": "no-store"})
