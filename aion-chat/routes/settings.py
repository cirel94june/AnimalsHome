"""
设置、世界书、模型列表、TTS 路由
"""

import json
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, FileResponse
from pydantic import BaseModel, Field
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import httpx

from config import default_model_key, is_shared_model, normalize_sentinel_codex_model
from config import SEAT_ROUTE_PREFIX, SEAT_ROUTES_KEY, route_model_keys, SETTINGS, save_settings, get_key, get_sentinel_config, load_worldbook, save_worldbook, load_chat_status, TTS_CACHE_DIR, TTS_CACHE_MAX_BYTES, THEATER_TTS_CACHE_DIR, normalize_custom_model_routes, normalize_model_transport_modes, normalize_sentinel_route, refresh_custom_models, iter_visible_models, iter_selectable_models, resolve_model_transport_mode, model_supports_safe_live
from tts import cleanup_tts_cache_dir, _request_tts_audio, EDGE_VOICES, MINIMAX_TTS_MODELS, MINIMAX_VOICE_PREFIX
from ws import manager
import elevenlabs_tts
import antigravity_cli
import relay_models
from config import replace_antigravity_models
from asr import ASR_FIELDS, normalize_asr_settings

router = APIRouter()

RELAY_MODEL_PROVIDERS = {"aipro", "custom_openai"}

# Reserved write-only marker. It conveys presence, never characters of a credential.
STORED_SECRET = "__AH_STORED_SECRET__"
_SECRET_FIELDS = (
    "asr_api_key", "elevenlabs_tts_key", "gemini_key", "siliconflow_key",
    "minimax_tts_key", "gemini_free_key", "aipro_key", "tavily_api_key",
    "netease_music_u", "sentinel_api_key", "embedding_api_key",
    "image_gen_api_key", "luckin_mcp_token",
)


def _secret_marker(value):
    return STORED_SECRET if value else ""


def _restore_secret(value, saved):
    if value != STORED_SECRET:
        return value
    if not saved or saved == STORED_SECRET:
        raise HTTPException(409, "已保存的 Key 不存在或已改变，请刷新设置")
    return saved


def _public_routes(routes):
    return [{**route, "api_key": _secret_marker(route.get("api_key"))}
            for route in normalize_custom_model_routes(routes)]


def _public_image_profiles():
    from image_profiles import profiles_from
    return {name: {**profile, "api_key": _secret_marker(profile.get("api_key"))}
            for name, profile in profiles_from(SETTINGS).items()}


def _same_saved_url(a, b):
    return str(a or "").strip().rstrip("/") == str(b or "").strip().rstrip("/")


def _restore_route_keys(routes):
    saved = {r["id"]: r for r in normalize_custom_model_routes(SETTINGS.get("custom_model_routes"))}
    restored, retained = [], set()
    ids = [item.get("id") for item in routes if isinstance(item, dict)]
    for item in routes:
        if not isinstance(item, dict) or item.get("api_key") != STORED_SECRET:
            restored.append(item)
            continue
        route = saved.get(item.get("id"))
        if not route or item["id"] in retained or ids.count(item["id"]) != 1:
            raise HTTPException(409, "保留旧 Key 时分组必须与已保存分组一一对应，请刷新")
        retained.add(item["id"])
        if not _same_saved_url(item.get("base_url"), route.get("base_url")):
            # Migration is explicitly confirmed by the owner in the existing UI.
            # Never send a retained credential to plaintext or a URL with userinfo/query.
            try:
                target = urlsplit(str(item.get("base_url") or "").strip())
                valid = (target.scheme == "https" and target.hostname and
                         target.username is None and target.password is None and
                         not target.query and not target.fragment and target.port in (None, 443))
            except ValueError:
                valid = False
            if not valid:
                raise HTTPException(400, "保留旧 Key 换地址仅支持同一供应商的 HTTPS 地址（无账号、查询参数或片段）")
        restored.append({**item, "api_key": _restore_secret(STORED_SECRET, route.get("api_key"))})
    return restored


def _restore_settings_secrets(body):
    changes = {}
    for name in _SECRET_FIELDS:
        # The active image profile supplies the legacy fields when both are sent.
        if name == "image_gen_api_key" and body.image_gen_profiles is not None:
            continue
        if getattr(body, name) == STORED_SECRET:
            changes[name] = _restore_secret(STORED_SECRET, SETTINGS.get(name))
    if body.image_gen_profiles is not None:
        from image_profiles import profiles_from
        saved = profiles_from(SETTINGS)
        changes["image_gen_profiles"] = {
            name: {**profile, "api_key": _restore_secret(profile.get("api_key"), (saved.get(name) or {}).get("api_key"))}
            if isinstance(profile, dict) and profile.get("api_key") == STORED_SECRET else profile
            for name, profile in body.image_gen_profiles.items()
        }
    return body.model_copy(update=changes) if changes else body


# ── 模型列表 ──────────────────────────────────────
def _model_route_host(cfg: dict) -> str:
    """Only expose the supplier hostname of ordinary shared model groups."""
    route_id = str(cfg.get("route_id") or "")
    if not route_id or route_id.startswith(SEAT_ROUTE_PREFIX) or cfg.get("provider") != "custom_openai":
        return ""
    try:
        parts = urlsplit(str(cfg.get("base_url") or ""))
        if parts.scheme in ("http", "https") and parts.username is None and parts.password is None:
            return parts.hostname or ""
    except ValueError:
        pass
    return ""

@router.get("/api/models")
async def list_models(include_unlisted: bool = False):
    try:
        catalog = await antigravity_cli.discover_models()
        replace_antigravity_models({
            f"AGY · {item['name']}": {
                "provider": "antigravity_cli", "model": item["model"],
                "vision": False, "audio": False,
            }
            for item in catalog
        }, persist=True)
    except (antigravity_cli.AntigravityError, OSError, TimeoutError) as error:
        print(f"[AGY models] {error}")
    import codex_models
    codex_models.sync_models()
    from config import aion_own_model
    aion_own = aion_own_model()
    def evidence(cfg):
        if cfg.get("provider") == "codex_cli":
            return codex_models.catalog_evidence(str(cfg.get("model") or ""))
        if cfg.get("provider") == "custom_openai":
            return relay_models.catalog_evidence(cfg.get("base_url", ""), cfg.get("api_key", ""), cfg.get("model", ""))
        return {"status":"unknown","source":"unknown","checked_at":None,"refresh_failed":False}
    selectable = dict(iter_selectable_models())
    # Include missing rows only for a picker that can show them as disabled or retain an existing choice.
    candidate = dict(selectable)
    if include_unlisted:
        for key,cfg in iter_visible_models():
            if cfg.get("provider") == "codex_cli" and evidence(cfg)["status"] == "not_listed":
                candidate[key] = cfg
    rows = [
        {
            "key": k,
            "is_default": k == default_model_key(),
            "aion_own": k == aion_own,  # 小克自己的模型：私聊新窗口默认用它
            "shared": is_shared_model(k),
            "provider": v["provider"],
            "custom": v.get("provider") == "custom_openai",
            "route_name": v.get("route_name", ""),
            "route_id": v.get("route_id", ""),
            "route_host": _model_route_host(v),
            "model": v.get("model", "") if v.get("provider") == "custom_openai" else "",
            "transport_mode": resolve_model_transport_mode(k),
            "supports_safe_live": model_supports_safe_live(k),
            "catalog_evidence": evidence(v),
        }
        for k, v in candidate.items()
    ]
    for row in rows:
        row["selectable"] = row["key"] in selectable and row["catalog_evidence"]["status"] != "not_listed"
    if not include_unlisted:
        rows = [row for row in rows if row["selectable"]]
    return sorted(rows, key=lambda item: 1 if item["provider"] in RELAY_MODEL_PROVIDERS else 0)

# ── 从中转站拉取模型列表 ────────────────────────────
class RouteModelsQuery(BaseModel):
    base_url: str = ""
    api_key: str = ""
    route_id: str = ""
    saved_key_field: str = ""


@router.post("/api/custom-routes/models")
async def fetch_route_models(body: RouteModelsQuery):
    """问中转站有哪些模型，给设置页勾选用。只读，不保存；安全限制见 relay_models。"""
    key = body.api_key
    if key == STORED_SECRET:
        if body.route_id and not body.saved_key_field:
            route = next((r for r in normalize_custom_model_routes(SETTINGS.get("custom_model_routes"))
                          if r["id"] == body.route_id), None)
            saved_base, saved_key = (route or {}).get("base_url"), (route or {}).get("api_key")
        elif body.saved_key_field == "sentinel" and not body.route_id:
            saved_base, saved_key = SETTINGS.get("sentinel_base_url"), SETTINGS.get("sentinel_api_key")
        else:
            raise HTTPException(400, "请刷新设置后从已保存线路拉取")
        if not _same_saved_url(body.base_url, saved_base):
            raise HTTPException(409, "地址已修改，请先确认并保存新地址，再拉取模型")
        key = _restore_secret(key, saved_key)
    try:
        models = await relay_models.fetch(body.base_url, key)
        return {"models": models, "catalog": relay_models.catalog_state(body.base_url, key)}
    except relay_models.RelayModelsError as error:
        raise HTTPException(400, str(error))


# ── 在 AI 名片里直接用中转站：拉模型、加模型、新建中转站（Key 只留在服务器） ──
ROUTES_REV_KEY = "custom_routes_rev"


def routes_rev() -> int:
    try:
        return int(SETTINGS.get(ROUTES_REV_KEY) or 0)
    except (TypeError, ValueError):
        return 0


def bump_routes_rev() -> int:
    """中转站列表每改一次加一：设置页带着旧版本号整份保存时据此拒绝，不会悄悄覆盖。"""
    SETTINGS[ROUTES_REV_KEY] = routes_rev() + 1
    return SETTINGS[ROUTES_REV_KEY]


class RouteAddModel(BaseModel):
    model: str = ""


class RouteCreate(BaseModel):
    name: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""


class ImageModelsRequest(BaseModel):
    provider: str = 'openai'
    route_id: str = Field(default='', max_length=200)
    base_url: str = Field(default='', max_length=2048)
    api_key: str = Field(default='', max_length=4096)


@router.post('/api/image-models')
async def fetch_image_models(request: Request):
    if request.headers.get('x-ah-request') != '1' or request.headers.get('sec-fetch-site') not in (None,'same-origin'):
        raise HTTPException(403,'请从画图设置拉取模型')
    origin = request.headers.get('origin')
    if origin is not None and origin.split('://',1)[-1] != request.headers.get('host'):
        raise HTTPException(403,'请从画图设置拉取模型')
    from request_limits import read_body_limited
    try: body = ImageModelsRequest.model_validate_json(await read_body_limited(request,8192,'请求太长'))
    except ValueError: raise HTTPException(400,'图片线路格式不正确') from None
    if body.provider not in ('openai','gemini'): raise HTTPException(400,'请选择图片协议')
    base,key = body.base_url,body.api_key
    if body.route_id:
        route = next((r for r in SETTINGS.get('custom_model_routes') or [] if r.get('id') == body.route_id),None)
        if route is None: raise HTTPException(404,'图片中转站已不存在，请重新选择')
        base,key = str(route.get('base_url') or '').strip().rstrip('/'),str(route.get('api_key') or '').strip()
        if body.provider == 'gemini':
            if base.endswith('/chat/completions'): base = base[:-len('/chat/completions')]
            if base.endswith('/v1'): base = base[:-3]
    elif key == STORED_SECRET:
        from image_profiles import profiles_from
        saved = profiles_from(SETTINGS)[body.provider]
        if not _same_saved_url(base, saved.get("base_url")):
            raise HTTPException(409, "图片线路地址已修改，请先保存新地址再拉取模型")
        key = _restore_secret(key, saved.get("api_key"))
    elif body.provider == 'gemini' and not key:
        # A fallback credential is not for arbitrary unsaved destinations.
        from image_profiles import profiles_from
        saved_base = profiles_from(SETTINGS)['gemini'].get('base_url')
        if base and not _same_saved_url(base, saved_base):
            raise HTTPException(409, "请先保存图片线路或填写该站点自己的 Key")
        key = get_key('gemini')
    try: ids = await relay_models.fetch(base,key,protocol=body.provider)
    except relay_models.RelayModelsError as error: raise HTTPException(400,str(error)) from None
    return {'models':ids}


def _clean_model_id(value: str) -> str:
    model = str(value or "").strip()
    if not model or len(model) > 200 or any(ord(ch) < 32 for ch in model):
        raise HTTPException(400, "模型名不对")
    return model


def _find_route(route_id: str) -> dict:
    for key in ("custom_model_routes", SEAT_ROUTES_KEY):
        for route in SETTINGS.get(key) or []:
            if isinstance(route, dict) and route.get("id") == route_id:
                return route
    raise HTTPException(404, "找不到这个中转站，可能刚被删了")


def _free_model_key(model: str, route_name: str) -> str:
    """模型在下拉框里的名字：优先用模型名本身，和别的线路撞了就加上中转站名。"""
    from config import MODELS
    taken = set(MODELS) | route_model_keys(SETTINGS.get("custom_model_routes")) | route_model_keys(SETTINGS.get(SEAT_ROUTES_KEY))
    for candidate in (model, f"{route_name}·{model}"):
        if candidate not in taken:
            return candidate
    n = 2
    while f"{route_name}·{model}·{n}" in taken:
        n += 1
    return f"{route_name}·{model}·{n}"


class RouteProtocolProbe(BaseModel):
    model_key: str = Field(min_length=1, max_length=300)
    routes_revision: int
    check_cache: bool = False


@router.post("/api/custom-routes/{route_id}/protocol-probe")
async def probe_route_protocol(route_id: str, body: RouteProtocolProbe):
    """Owner-initiated, bounded synthetic test of a saved model; no automatic switch."""
    import relay_protocol
    import usage_log
    if body.routes_revision != routes_rev():
        raise HTTPException(409, "线路设置已改变，请刷新设置页再检测")
    route = _find_route(route_id)
    models = normalize_custom_model_routes([route])
    if not models:
        raise HTTPException(400, "请先保存完整的线路和模型设置")
    saved = models[0]
    model = next((m for m in saved["models"] if m["key"] == body.model_key), None)
    if model is None:
        raise HTTPException(404, "找不到已保存的模型，请先保存设置")
    try:
        result = await relay_protocol.detect(saved["base_url"], saved.get("api_key",""),
                                             model["model"], vision=model.get("vision",True),
                                             check_cache=body.check_cache, cache_ttl=saved.get("cache_ttl","1h"))
    except relay_models.RelayModelsError as error:
        raise HTTPException(400, str(error)) from None
    from ai_providers import _apply_openai_compatible_usage_meta
    import reply_usage
    for attempt in result["attempts"] + result["cache"]:
        usage = attempt.pop("usage", {})
        if isinstance(usage,dict) and (usage.get("prompt_tokens") or usage.get("input_tokens") or usage.get("output_tokens") or usage.get("completion_tokens")):
            usage_log.record_json(body.model_key, "relay_probe", {"usage":usage}, "", "", route=route_id)
            meta = {}
            _apply_openai_compatible_usage_meta(meta, usage)
            reply_usage.observe(meta, True)
            receipt = reply_usage.attachments(meta)[0]
            attempt["input_tokens"] = receipt["input_tokens"] if receipt["reported_calls"] else None
            attempt["output_tokens"] = receipt["output_tokens"] if receipt["output_reported_calls"] else None
            attempt["cache_read_tokens"] = receipt["cache_read_tokens"] if receipt["cache_reported_calls"] else None
            attempt["cache_write_tokens"] = receipt["cache_creation_tokens"] if receipt["cache_creation_reported_calls"] else None
    if body.routes_revision != routes_rev():
        raise HTTPException(409, "检测期间线路设置已改变，请刷新；结果不再用于当前线路")
    # The user can explicitly adopt the verified result in the settings draft.
    if result.get("recommended"):
        result["verified"] = {"protocol":result["recommended"], "mode":result["mode"],
                              "checked_at":result["checked_at"],"fingerprint":result["fingerprint"]}
        if len(result["cache"]) == 2:
            result["verified"]["cache"] = {"first_write":result["cache"][0].get("cache_write_tokens"),
                                            "second_read":result["cache"][1].get("cache_read_tokens")}
    result.pop("fingerprint",None)
    return result


@router.post("/api/custom-routes/{route_id}/models")
async def fetch_saved_route_models(route_id: str):
    """用已保存的中转站（地址和 Key 都在服务器上）拉它的模型列表。"""
    route = _find_route(route_id)
    try:
        ids = await relay_models.fetch(route.get("base_url", ""), route.get("api_key", ""))
    except relay_models.RelayModelsError as error:
        raise HTTPException(400, str(error))
    have = {str(m.get("model") if isinstance(m, dict) else m) for m in route.get("models") or []}
    return {"models": [{"id": i, "added": i in have} for i in ids],
            "catalog":relay_models.catalog_state(route.get("base_url", ""),route.get("api_key", ""))}


@router.post("/api/custom-routes/{route_id}/add-model")
async def add_model_to_route(route_id: str, body: RouteAddModel):
    """把一个模型加进已保存的中转站（只限设置页里的中转站）；已经有了就直接返回它。"""
    model = _clean_model_id(body.model)
    route = next((r for r in SETTINGS.get("custom_model_routes") or []
                  if isinstance(r, dict) and r.get("id") == route_id), None)
    if route is None:
        raise HTTPException(404, "找不到这个中转站，可能刚被删了")
    for item in route.get("models") or []:
        if isinstance(item, dict) and str(item.get("model") or "").strip() == model:
            return {"key": str(item.get("key") or model)}
    key = _free_model_key(model, str(route.get("name") or "中转站"))
    route.setdefault("models", []).append({"key": key, "model": model})
    bump_routes_rev()
    save_settings(SETTINGS)
    refresh_custom_models()
    return {"key": key}


@router.post("/api/custom-routes")
async def create_route(body: RouteCreate):
    """在名片里新加一个中转站：地址、Key、选好的一个模型一起存进设置。"""
    if body.api_key.strip() == STORED_SECRET:
        raise HTTPException(400, "新建线路请输入自己的 Key")
    import uuid
    model = _clean_model_id(body.model)
    try:
        relay_models.models_url(body.base_url)  # 和拉列表同一套地址检查
    except relay_models.RelayModelsError as error:
        raise HTTPException(400, str(error))
    name = (body.name or "").strip()[:40] or "新中转站"
    route_id = f"custom_route_{uuid.uuid4().hex[:12]}"
    key = _free_model_key(model, name)
    routes = [r for r in SETTINGS.get("custom_model_routes") or [] if isinstance(r, dict)]
    routes.append({"id": route_id, "name": name, "base_url": body.base_url.strip().rstrip("/"),
                   "api_key": body.api_key.strip(), "models": [{"key": key, "model": model}]})
    SETTINGS["custom_model_routes"] = routes
    bump_routes_rev()
    save_settings(SETTINGS)
    refresh_custom_models()
    return {"key": key, "route_id": route_id}


# ── 设置 ──────────────────────────────────────────
class SettingsUpdate(BaseModel):
    asr_provider: Optional[str] = None
    asr_base_url: Optional[str] = None
    asr_api_key: Optional[str] = None
    asr_model: Optional[str] = None
    elevenlabs_tts_key: Optional[str] = None
    elevenlabs_tts_model: Optional[str] = None
    elevenlabs_aion_voice_id: Optional[str] = None
    elevenlabs_connor_voice_id: Optional[str] = None
    gemini_key: Optional[str] = None
    siliconflow_key: Optional[str] = None
    minimax_tts_key: Optional[str] = None
    minimax_tts_model: Optional[str] = None
    minimax_aion_voice_id: Optional[str] = None
    minimax_connor_voice_id: Optional[str] = None
    gemini_free_key: Optional[str] = None
    aipro_key: Optional[str] = None
    tavily_api_key: Optional[str] = None
    netease_music_u: Optional[str] = None
    sentinel_route: Optional[str] = None
    sentinel_base_url: Optional[str] = None
    sentinel_api_key: Optional[str] = None
    sentinel_model: Optional[str] = None
    sentinel_codex_model: Optional[str] = None
    sentinel_backup_model: Optional[str] = None
    default_model: Optional[str] = None
    embedding_base_url: Optional[str] = None
    embedding_api_key: Optional[str] = None
    embedding_model: Optional[str] = None
    image_gen_provider: Optional[str] = None
    image_gen_base_url: Optional[str] = None
    image_gen_api_key: Optional[str] = None
    image_gen_model: Optional[str] = None
    image_gen_profiles: Optional[Dict[str, Dict[str, str]]] = None
    luckin_mcp_enabled: Optional[bool] = None
    luckin_mcp_token: Optional[str] = None
    luckin_default_longitude: Optional[str] = None
    luckin_default_latitude: Optional[str] = None
    luckin_default_shop_keyword: Optional[str] = None
    custom_model_routes: Optional[list[Dict[str, Any]]] = None
    custom_routes_rev: Optional[int] = None
    model_transport_modes: Optional[Dict[str, str]] = None

class HomeLayoutUpdate(BaseModel):
    version: Optional[int] = 2
    positions: Dict[str, Any] = Field(default_factory=dict)
    # 主页「旧排法换成新的文件夹默认排法」那一次保存：服务器上已经有文件夹排法时不覆盖
    migration: bool = False
    folders: Optional[list[Dict[str, Any]]] = None
    folder_revision: Optional[int] = None


def _normalize_home_folders(value: Any) -> list[dict]:
    import re
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("文件夹数量不合法")
    folders, ids, assigned = [], set(), set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("文件夹格式不合法")
        ident, name, apps = item.get("id"), item.get("name"), item.get("apps")
        if not isinstance(ident, str) or not re.fullmatch(r"folder-[a-zA-Z0-9_-]{1,64}", ident) or ident in ids:
            raise ValueError("文件夹 ID 不合法")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 24:
            raise ValueError("文件夹名称不合法")
        if not isinstance(apps, list) or len(apps) > 128:
            raise ValueError("应用列表不合法")
        for app in apps:
            if not isinstance(app, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", app) or app.startswith("folder-") or app in assigned:
                raise ValueError("应用重复或 ID 不合法")
            assigned.add(app)
        ids.add(ident)
        folders.append({"id": ident, "name": name.strip(), "apps": apps})
    return folders


def _normalize_home_layout(payload: Any) -> Dict[str, Any]:
    positions = payload.get("positions", {}) if isinstance(payload, dict) else {}
    normalized: Dict[str, int] = {}
    if isinstance(positions, dict):
        for app_id, cell in positions.items():
            if not isinstance(app_id, str):
                continue
            try:
                cell_index = int(cell)
            except (TypeError, ValueError):
                continue
            if 0 <= cell_index <= 4095:
                normalized[app_id] = cell_index
    result = {"version": 2, "positions": normalized}
    if isinstance(payload, dict) and isinstance(payload.get("folders"), list):
        try:
            result["folders"] = _normalize_home_folders(payload["folders"])
            result["folder_revision"] = max(1, int(payload.get("folder_revision") or 1))
        except (ValueError, TypeError, OverflowError):
            result.pop("folders", None)
            result.pop("folder_revision", None)
    return result

@router.get("/api/home/layout")
async def get_home_layout():
    return _normalize_home_layout(SETTINGS.get("home_layout", {}))

@router.put("/api/home/layout")
async def update_home_layout(body: HomeLayoutUpdate):
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    current = _normalize_home_layout(SETTINGS.get("home_layout", {}))
    if payload.get("migration") and ("folders" in current or any(key.startswith("folder-") for key in current["positions"])):
        # 迁移保存晚到了：别处已经存了新排法，不能被默认排法盖掉（Codex §109 M1）
        return {"ok": True, "layout": current, "skipped": "already_migrated"}
    revision = current.get("folder_revision", 0)
    if ("folders" in current or body.folders is not None or body.folder_revision is not None) and body.folder_revision != revision:
        raise HTTPException(409, "桌面分类已更新，请刷新后再整理")
    layout = _normalize_home_layout({"positions": body.positions})
    if body.folders is not None:
        try:
            folders = _normalize_home_folders(body.folders)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        layout["folders"] = folders
        layout["folder_revision"] = revision + int(folders != current.get("folders"))
    elif "folders" in current:
        layout["folders"] = current["folders"]
        layout["folder_revision"] = revision
    SETTINGS["home_layout"] = layout
    save_settings(SETTINGS)
    return {"ok": True, "layout": layout}

@router.get("/api/settings")
async def get_settings(response: Response = None):
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    mask = _secret_marker
    try:
        from chatroom import get_chatroom_names
        _user_name, minimax_aion_name, minimax_connor_name = get_chatroom_names()
    except Exception:
        minimax_aion_name, minimax_connor_name = "AI", "第二AI"
    return {
        "gemini_key": _secret_marker(SETTINGS.get("gemini_key", "")),
        **{field: (_secret_marker(SETTINGS.get(field)) if field == "asr_api_key" else SETTINGS.get(field, "openai" if field == "asr_provider" else "")) for field in ASR_FIELDS},
        "siliconflow_key": _secret_marker(SETTINGS.get("siliconflow_key", "")),
        "minimax_tts_key": _secret_marker(SETTINGS.get("minimax_tts_key", "")),
        "elevenlabs_tts_key": _secret_marker(SETTINGS.get("elevenlabs_tts_key", "")),
        "elevenlabs_tts_model": SETTINGS.get("elevenlabs_tts_model", "eleven_v4"),
        "elevenlabs_aion_voice_id": SETTINGS.get("elevenlabs_aion_voice_id", ""),
        "elevenlabs_connor_voice_id": SETTINGS.get("elevenlabs_connor_voice_id", ""),
        "minimax_tts_model": SETTINGS.get("minimax_tts_model", "speech-2.8-hd"),
        "minimax_aion_voice_id": SETTINGS.get("minimax_aion_voice_id", ""),
        "minimax_connor_voice_id": SETTINGS.get("minimax_connor_voice_id", ""),
        "minimax_aion_name": minimax_aion_name,
        "minimax_connor_name": minimax_connor_name,
        "gemini_free_key": _secret_marker(SETTINGS.get("gemini_free_key", "")),
        "aipro_key": _secret_marker(SETTINGS.get("aipro_key", "")),
        "tavily_api_key": _secret_marker(SETTINGS.get("tavily_api_key", "")),
        "netease_music_u": _secret_marker(SETTINGS.get("netease_music_u", "")),
        "sentinel_route": normalize_sentinel_route(SETTINGS.get("sentinel_route")),
        "sentinel_base_url": SETTINGS.get("sentinel_base_url", ""),
        "sentinel_api_key": _secret_marker(SETTINGS.get("sentinel_api_key", "")),
        "sentinel_model": SETTINGS.get("sentinel_model", ""),
        "sentinel_codex_model": normalize_sentinel_codex_model(SETTINGS.get("sentinel_codex_model")),
        "sentinel_backup_model": SETTINGS.get("sentinel_backup_model", ""),
        "default_model": default_model_key(),
        "embedding_base_url": SETTINGS.get("embedding_base_url", ""),
        "embedding_api_key": _secret_marker(SETTINGS.get("embedding_api_key", "")),
        "embedding_model": SETTINGS.get("embedding_model", ""),
        "image_gen_provider": SETTINGS.get("image_gen_provider", ""),
        "image_gen_base_url": SETTINGS.get("image_gen_base_url", ""),
        "image_gen_api_key": _secret_marker(SETTINGS.get("image_gen_api_key", "")),
        "image_gen_model": SETTINGS.get("image_gen_model", ""),
        "image_gen_profiles": _public_image_profiles(),
        "luckin_mcp_enabled": SETTINGS.get("luckin_mcp_enabled", False),
        "luckin_mcp_token": _secret_marker(SETTINGS.get("luckin_mcp_token", "")),
        "luckin_default_longitude": SETTINGS.get("luckin_default_longitude", ""),
        "luckin_default_latitude": SETTINGS.get("luckin_default_latitude", ""),
        "luckin_default_shop_keyword": SETTINGS.get("luckin_default_shop_keyword", ""),
        "custom_model_routes": _public_routes(SETTINGS.get("custom_model_routes")),
        "custom_routes_rev": routes_rev(),
        "model_transport_modes": normalize_model_transport_modes(SETTINGS.get("model_transport_modes")),
        "gemini_key_masked": mask(SETTINGS.get("gemini_key", "")),
        "siliconflow_key_masked": mask(SETTINGS.get("siliconflow_key", "")),
        "minimax_tts_key_masked": mask(SETTINGS.get("minimax_tts_key", "")),
        "gemini_free_key_masked": mask(SETTINGS.get("gemini_free_key", "")),
        "aipro_key_masked": mask(SETTINGS.get("aipro_key", "")),
        "tavily_api_key_masked": mask(SETTINGS.get("tavily_api_key", "")),
        "netease_music_u_masked": mask(SETTINGS.get("netease_music_u", "")),
        "sentinel_api_key_masked": mask(SETTINGS.get("sentinel_api_key", "")),
        "embedding_api_key_masked": mask(SETTINGS.get("embedding_api_key", "")),
    }

@router.put("/api/settings")
async def update_settings(body: SettingsUpdate):
    body = _restore_settings_secrets(body)
    if body.default_model is not None:
        chosen = body.default_model.strip()
        # 在改任何设置之前校验：不通过就整次不写（内存里也不动）
        if chosen and (chosen not in dict(iter_selectable_models()) or not is_shared_model(chosen)):
            raise HTTPException(400, "这个模型现在用不了，换一个")
    new_routes = None
    if body.custom_model_routes is not None and body.custom_routes_rev != routes_rev():
        # 打开设置页之后，中转站在别处（比如 AI 名片）改过：整次保存都不写，请刷新后再改
        raise HTTPException(409, "中转站设置在别处改过了（比如刚在 AI 名片里加了模型），请刷新设置页再保存")
    if body.custom_model_routes is not None:
        # 每位 AI 自己的线路另存（seat_model_routes），这里不接收、也不会被覆盖
        new_routes = [
            r for r in normalize_custom_model_routes(_restore_route_keys(body.custom_model_routes))
            if not str(r.get("id") or "").startswith(SEAT_ROUTE_PREFIX)
        ]
        clash = route_model_keys(new_routes) & route_model_keys(SETTINGS.get(SEAT_ROUTES_KEY))
        if clash:
            # 和某位 AI 自己的线路重名：在改任何设置之前就拒绝，整次保存都不写
            raise HTTPException(400, f"模型名和 AI 名片里的专属线路重名了：{'、'.join(sorted(clash))}，换个名字再保存")
        import codex_models
        clash = route_model_keys(new_routes) & codex_models.owned_keys()
        if clash:
            raise HTTPException(400, f"模型名和 Codex 登录态的模型重名了：{'、'.join(sorted(clash))}，换个名字再保存")
    asr_config = {}
    if any(getattr(body, field) is not None for field in ASR_FIELDS):
        proposed = {field: getattr(body, field) if getattr(body, field) is not None else SETTINGS.get(field) for field in ASR_FIELDS}
        try:
            asr_config = normalize_asr_settings(proposed)
        except (ValueError, httpx.InvalidURL) as error:
            raise HTTPException(status_code=400, detail=str(error))
    new_image_provider = body.image_gen_provider if body.image_gen_provider in ("", "auto", "openai", "gemini", "code") else None
    image_provider = SETTINGS.get("image_gen_provider", "") if new_image_provider is None else new_image_provider
    image_fields = ("image_gen_base_url", "image_gen_api_key", "image_gen_model")
    image_config = {}
    if body.image_gen_profiles is not None:
        from image_profiles import validate_profiles
        try:
            image_config['image_gen_profiles'] = validate_profiles(body.image_gen_profiles)
            routes = new_routes if new_routes is not None else SETTINGS.get('custom_model_routes') or []
            route_ids = {route.get('id') for route in routes}
            if any(profile.get('route_id') and profile['route_id'] not in route_ids for profile in image_config['image_gen_profiles'].values()):
                raise ValueError('所选图片中转站已不存在，请刷新后重新选择')
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
    if body.image_gen_profiles is not None:
        # 新客户端的配置分页与默认方式独立；旧字段只能来自默认线路。
        active = image_config['image_gen_profiles'].get(image_provider) or {}
        image_config.update({key: active.get(key.removeprefix('image_gen_'), '') for key in image_fields})
    elif any(getattr(body, key) is not None for key in image_fields):
        image_config.update({
            key: (getattr(body, key) if getattr(body, key) is not None else SETTINGS.get(key) or "").strip()
            for key in image_fields
        })
        legacy_values = [image_config[key] for key in image_fields]
        if image_provider in ("", "openai") and any(legacy_values) and not all(legacy_values):
            raise HTTPException(status_code=400, detail="请完整填写生图 API 地址、Key 和模型名，或全部清空以使用 Gemini")
        base_url = image_config["image_gen_base_url"]
        if base_url:
            try:
                parsed_url = httpx.URL(base_url)
                if parsed_url.scheme not in ("http", "https") or not parsed_url.host or parsed_url.query or parsed_url.fragment or parsed_url.userinfo:
                    raise ValueError("invalid base URL")
            except (httpx.InvalidURL, ValueError):
                raise HTTPException(status_code=400, detail="生图 API 地址须为 HTTP(S) 地址，不能包含账号、查询参数或片段")
        if body.image_gen_profiles is None and image_provider in ('', 'openai', 'gemini'):
            from image_profiles import profiles_from
            profiles = profiles_from(SETTINGS)
            active = 'gemini' if image_provider == 'gemini' else 'openai'
            profiles[active] = {key: image_config['image_gen_' + key] for key in ('base_url', 'api_key', 'model')}
            image_config['image_gen_profiles'] = profiles
    if body.elevenlabs_tts_model is not None and body.elevenlabs_tts_model not in elevenlabs_tts.MODELS:
        raise HTTPException(400, "ElevenLabs 模型无效")
    for field in ("elevenlabs_aion_voice_id", "elevenlabs_connor_voice_id"):
        value = getattr(body, field)
        if value is not None and value.strip() and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value.strip()):
            raise HTTPException(400, "ElevenLabs 音色 ID 格式不正确")
    if body.minimax_tts_model is not None and body.minimax_tts_model not in MINIMAX_TTS_MODELS:
        raise HTTPException(status_code=400, detail="MiniMax 语音模型无效")
    minimax_voice_pattern = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{7,255}$")
    for field, label in (
        ("minimax_aion_voice_id", "第一个 MiniMax 音色 ID"),
        ("minimax_connor_voice_id", "第二个 MiniMax 音色 ID"),
    ):
        value = getattr(body, field)
        if value is not None and value.strip() and not minimax_voice_pattern.fullmatch(value.strip()):
            raise HTTPException(status_code=400, detail=f"{label}格式不正确")
    for field in ("elevenlabs_tts_key", "elevenlabs_tts_model", "elevenlabs_aion_voice_id", "elevenlabs_connor_voice_id"):
        value = getattr(body, field)
        if value is not None:
            SETTINGS[field] = value.strip()
    SETTINGS.update(image_config)
    if new_image_provider is not None:
        SETTINGS["image_gen_provider"] = new_image_provider
    luckin_changed = False
    if body.gemini_key is not None:
        SETTINGS["gemini_key"] = body.gemini_key
    if body.siliconflow_key is not None:
        SETTINGS["siliconflow_key"] = body.siliconflow_key
    if body.minimax_tts_key is not None:
        SETTINGS["minimax_tts_key"] = body.minimax_tts_key.strip()
    if body.minimax_tts_model is not None:
        SETTINGS["minimax_tts_model"] = body.minimax_tts_model
    if body.minimax_aion_voice_id is not None:
        SETTINGS["minimax_aion_voice_id"] = body.minimax_aion_voice_id.strip()
    if body.minimax_connor_voice_id is not None:
        SETTINGS["minimax_connor_voice_id"] = body.minimax_connor_voice_id.strip()
    if body.gemini_free_key is not None:
        SETTINGS["gemini_free_key"] = body.gemini_free_key
    if body.aipro_key is not None:
        SETTINGS["aipro_key"] = body.aipro_key
    if body.tavily_api_key is not None:
        SETTINGS["tavily_api_key"] = body.tavily_api_key
    if body.sentinel_route is not None:
        SETTINGS["sentinel_route"] = normalize_sentinel_route(body.sentinel_route)
    if body.sentinel_base_url is not None:
        SETTINGS["sentinel_base_url"] = body.sentinel_base_url
    if body.sentinel_api_key is not None:
        SETTINGS["sentinel_api_key"] = body.sentinel_api_key
    if body.sentinel_model is not None:
        SETTINGS["sentinel_model"] = body.sentinel_model
    if body.sentinel_codex_model is not None:
        SETTINGS["sentinel_codex_model"] = normalize_sentinel_codex_model(body.sentinel_codex_model)
    if body.sentinel_backup_model is not None:  # 只记模型在下拉框里的名字，地址和 Key 用那条中转线路自己的
        SETTINGS["sentinel_backup_model"] = str(body.sentinel_backup_model).strip()[:200]
    if body.default_model is not None:
        SETTINGS["default_model"] = body.default_model.strip()  # 已在开头校验过
    if body.embedding_base_url is not None:
        SETTINGS["embedding_base_url"] = body.embedding_base_url
    if body.embedding_api_key is not None:
        SETTINGS["embedding_api_key"] = body.embedding_api_key
    if body.embedding_model is not None:
        SETTINGS["embedding_model"] = body.embedding_model
    if body.luckin_mcp_enabled is not None:
        luckin_changed = luckin_changed or SETTINGS.get("luckin_mcp_enabled") != body.luckin_mcp_enabled
        SETTINGS["luckin_mcp_enabled"] = body.luckin_mcp_enabled
    if body.luckin_mcp_token is not None:
        luckin_changed = luckin_changed or SETTINGS.get("luckin_mcp_token", "") != body.luckin_mcp_token
        SETTINGS["luckin_mcp_token"] = body.luckin_mcp_token
    if body.luckin_default_longitude is not None:
        SETTINGS["luckin_default_longitude"] = body.luckin_default_longitude
    if body.luckin_default_latitude is not None:
        SETTINGS["luckin_default_latitude"] = body.luckin_default_latitude
    if body.luckin_default_shop_keyword is not None:
        SETTINGS["luckin_default_shop_keyword"] = body.luckin_default_shop_keyword
    committed_rev = routes_rev()
    if new_routes is not None:
        SETTINGS["custom_model_routes"] = new_routes
        # 记下这次提交对应的版本号：后面还有 await（断开 MCP），等待期间别处再改列表时，
        # 返回给页面的仍是「这份列表」的版本，页面下次带旧列表保存会被 409 拦下
        committed_rev = bump_routes_rev()
        refresh_custom_models()
    if body.model_transport_modes is not None:
        SETTINGS["model_transport_modes"] = normalize_model_transport_modes(body.model_transport_modes)
    if body.netease_music_u is not None:
        old_mu = SETTINGS.get("netease_music_u", "")
        SETTINGS["netease_music_u"] = body.netease_music_u
        if body.netease_music_u != old_mu:
            # MUSIC_U 变更，重新登录 pyncm
            try:
                from music import reload_login
                reload_login()
            except Exception:
                pass
    SETTINGS.update(asr_config)
    save_settings(SETTINGS)
    if luckin_changed:
        try:
            from luckin import LUCKIN_SERVER_NAME
            from mcp_client import mcp_manager
            await mcp_manager.disconnect(LUCKIN_SERVER_NAME)
        except Exception:
            pass
    return {"ok": True, "custom_routes_rev": committed_rev}

# ── 温度设置 ──────────────────────────────────────
class TempUpdate(BaseModel):
    temperature: float

@router.put("/api/settings/temperature")
async def update_temperature(body: TempUpdate):
    SETTINGS["temperature"] = body.temperature
    save_settings(SETTINGS)
    return {"ok": True}

# ── 视频通话开关 ──────────────────────────────────
@router.get("/api/settings/video-call")
async def get_video_call_setting():
    return {"video_call_enabled": SETTINGS.get("video_call_enabled", True)}

class VideoCallToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/video-call")
async def update_video_call_setting(body: VideoCallToggle):
    SETTINGS["video_call_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "video_call_enabled": body.enabled}

# ── AI 生图开关 ───────────────────────────────────
@router.get("/api/settings/image-gen")
async def get_image_gen_setting():
    return {"image_gen_enabled": SETTINGS.get("image_gen_enabled", False)}

class ImageGenToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/image-gen")
async def update_image_gen_setting(body: ImageGenToggle):
    SETTINGS["image_gen_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "image_gen_enabled": body.enabled}

# ── CLI 工具调用开关（Gemini CLI / Antigravity CLI） ─────────────────
# ── AI song generation toggle ─────────────────────────────────
@router.get("/api/settings/song-gen")
async def get_song_gen_setting():
    return {"song_gen_enabled": SETTINGS.get("song_gen_enabled", False)}

class SongGenToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/song-gen")
async def update_song_gen_setting(body: SongGenToggle):
    SETTINGS["song_gen_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "song_gen_enabled": body.enabled}

# ── 微信桥接设置 ─────────────────────────────────
class WeChatBridgeSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    transport: Optional[str] = None
    webhook_url: Optional[str] = None
    webhook_token: Optional[str] = None
    inbound_token: Optional[str] = None
    openclaw_home: Optional[str] = None
    context_stale_seconds: Optional[int] = None


class WeChatBridgeBindingCreate(BaseModel):
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    ttl_seconds: Optional[int] = None


@router.get("/api/settings/wechat-bridge")
async def get_wechat_bridge_setting():
    from wechat_bridge import public_wechat_bindings
    from wechat_mode import public_wechat_modes

    openclaw_accounts = []
    openclaw_status_error = ""
    try:
        from openclaw_weixin import summarize_accounts

        openclaw_accounts = summarize_accounts(SETTINGS.get("wechat_bridge_openclaw_home") or None)
    except Exception as exc:
        openclaw_status_error = str(exc)

    pending = SETTINGS.get("wechat_bridge_pending_bindings")
    if not isinstance(pending, dict):
        pending = {}
    return {
        "wechat_bridge_enabled": SETTINGS.get("wechat_bridge_enabled", False),
        "wechat_bridge_transport": SETTINGS.get("wechat_bridge_transport", "webhook"),
        "wechat_bridge_webhook_url": SETTINGS.get("wechat_bridge_webhook_url", ""),
        "wechat_bridge_webhook_token": SETTINGS.get("wechat_bridge_webhook_token", ""),
        "wechat_bridge_inbound_token": SETTINGS.get("wechat_bridge_inbound_token", ""),
        "wechat_bridge_openclaw_home": SETTINGS.get("wechat_bridge_openclaw_home", ""),
        "wechat_bridge_context_stale_seconds": SETTINGS.get("wechat_bridge_context_stale_seconds", 15 * 60),
        "wechat_bridge_last_send": SETTINGS.get("wechat_bridge_last_send"),
        "openclaw_accounts": openclaw_accounts,
        "openclaw_status_error": openclaw_status_error,
        "bindings": public_wechat_bindings(settings=SETTINGS),
        "modes": public_wechat_modes(SETTINGS),
        "pending_bindings": list(pending.values()),
    }


@router.put("/api/settings/wechat-bridge")
async def update_wechat_bridge_setting(body: WeChatBridgeSettingsUpdate):
    if body.enabled is not None:
        SETTINGS["wechat_bridge_enabled"] = bool(body.enabled)
    if body.transport is not None:
        transport = body.transport.strip().lower()
        if transport not in ("webhook", "openclaw"):
            raise HTTPException(status_code=400, detail="transport must be webhook or openclaw")
        SETTINGS["wechat_bridge_transport"] = transport
    if body.webhook_url is not None:
        SETTINGS["wechat_bridge_webhook_url"] = body.webhook_url.strip()
    if body.webhook_token is not None:
        SETTINGS["wechat_bridge_webhook_token"] = body.webhook_token.strip()
    if body.inbound_token is not None:
        SETTINGS["wechat_bridge_inbound_token"] = body.inbound_token.strip()
    if body.openclaw_home is not None:
        SETTINGS["wechat_bridge_openclaw_home"] = body.openclaw_home.strip()
    if body.context_stale_seconds is not None:
        SETTINGS["wechat_bridge_context_stale_seconds"] = max(60, int(body.context_stale_seconds))
    save_settings(SETTINGS)
    return {
        "ok": True,
        "wechat_bridge_enabled": SETTINGS.get("wechat_bridge_enabled", False),
        "wechat_bridge_transport": SETTINGS.get("wechat_bridge_transport", "webhook"),
        "wechat_bridge_webhook_url": SETTINGS.get("wechat_bridge_webhook_url", ""),
    }


@router.post("/api/settings/wechat-bridge/bindings")
async def create_wechat_bridge_binding(body: WeChatBridgeBindingCreate):
    from wechat_bridge import create_wechat_pending_binding, get_recorded_wechat_route

    route = get_recorded_wechat_route()
    source_type = (body.source_type or route.get("source_type") or "").strip()
    source_id = (body.source_id or route.get("source_id") or "").strip()
    if not source_type or not source_id:
        raise HTTPException(status_code=400, detail="source_type and source_id are required when no recent WeChat route exists")

    SETTINGS["wechat_bridge_enabled"] = True
    SETTINGS["wechat_bridge_transport"] = "openclaw"
    pending = create_wechat_pending_binding(
        source_type=source_type,
        source_id=source_id,
        ttl_seconds=body.ttl_seconds or 10 * 60,
        settings=SETTINGS,
    )
    save_settings(SETTINGS)
    return {
        "ok": True,
        "code": pending["code"],
        "source_type": pending["source_type"],
        "source_id": pending["source_id"],
        "expires_at": pending["expires_at"],
        "instruction": f"Send this in WeChat: bind {pending['code']}",
    }

@router.get("/api/settings/gemini-cli-tools")
async def get_gemini_cli_tools_setting():
    return {"gemini_cli_tools_enabled": SETTINGS.get("gemini_cli_tools_enabled", False)}

class GeminiCliToolsToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/gemini-cli-tools")
async def update_gemini_cli_tools_setting(body: GeminiCliToolsToggle):
    SETTINGS["gemini_cli_tools_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "gemini_cli_tools_enabled": body.enabled}

# ── 桌宠开关 ──────────────────────────────────────
@router.get("/api/settings/pet")
async def get_pet_setting():
    return {"pet_enabled": SETTINGS.get("pet_enabled", False)}

class PetToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/pet")
async def update_pet_setting(body: PetToggle):
    SETTINGS["pet_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "pet_enabled": body.enabled}

# ── 健康数据分享开关 ──────────────────────────────
@router.get("/api/settings/health-share")
async def get_health_share_setting():
    return {"health_share_enabled": SETTINGS.get("health_share_enabled", False)}

class HealthShareToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/health-share")
async def update_health_share_setting(body: HealthShareToggle):
    SETTINGS["health_share_enabled"] = body.enabled
    save_settings(SETTINGS)
    await manager.broadcast({
        "type": "health_share_changed",
        "data": {"health_share_enabled": body.enabled},
    })
    await manager.broadcast({
        "type": "capability_config_changed",
        "data": {"key": "health_context", "enabled": body.enabled},
    })
    return {"ok": True, "health_share_enabled": body.enabled}

# ── 世界书 ────────────────────────────────────────
class WorldBookUpdate(BaseModel):
    ai_persona: str = ""
    user_persona: str = ""
    system_prompt: str = ""
    system_prompt_enabled: bool = True
    ai_name: str = "AI"
    user_name: str = "你"
    persona_schema_version: int = 1
    ai_persona_sections: Dict[str, str] = Field(default_factory=dict)
    user_persona_sections: Dict[str, str] = Field(default_factory=dict)
    creative_rules: str = ""
    persona_section_locks: Dict[str, Any] = Field(default_factory=dict)
    persona_evolution_enabled: bool = False

@router.get("/api/worldbook")
async def get_worldbook():
    return load_worldbook()

@router.put("/api/worldbook")
async def update_worldbook(body: WorldBookUpdate):
    current = load_worldbook()
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    current.update(payload)
    save_worldbook(current)
    return {"ok": True}

# ── 聊天状态 ──────────────────────────────────────
@router.get("/api/chat_status")
async def get_chat_status_api():
    return load_chat_status()

# ── TTS 语音合成 ──────────────────────────────────
class TTSRequest(BaseModel):
    text: str
    voice: str = ""
    msg_id: Optional[str] = None

@router.post("/api/tts")
async def tts_synthesize(body: TTSRequest):
    if body.voice.startswith("elevenlabs:") and not get_key("elevenlabs"):
        raise HTTPException(400, "未配置 ElevenLabs API Key")
    if body.voice.startswith(MINIMAX_VOICE_PREFIX) and not get_key("minimax"):
        return Response(content=json.dumps({"error": "未配置 MiniMax 订阅 Key"}), status_code=400, media_type="application/json")
    if not body.voice.startswith(("edge:", MINIMAX_VOICE_PREFIX, "elevenlabs:")) and not get_key("siliconflow"):
        return Response(content=json.dumps({"error": "未配置硅基流动 API Key"}), status_code=400, media_type="application/json")
    if not body.text.strip():
        return Response(content=json.dumps({"error": "文本不能为空"}), status_code=400, media_type="application/json")
    if not body.voice:
        return Response(content=json.dumps({"error": "未选择语音"}), status_code=400, media_type="application/json")
    try:
        audio_data = await _request_tts_audio(body.text.strip(), body.voice)
        if not audio_data:
            return Response(content=json.dumps({"error": "语音合成失败，请稍后重试"}), status_code=502, media_type="application/json")
        # 如果提供了 msg_id，将音频缓存到服务器
        if body.msg_id:
            import re
            safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', body.msg_id)
            if safe_id:
                cache_path = TTS_CACHE_DIR / f"{safe_id}.mp3"
                cache_path.write_bytes(audio_data)
                cleanup_tts_cache_dir(TTS_CACHE_DIR, TTS_CACHE_MAX_BYTES, skip={cache_path})
        return Response(content=audio_data, media_type="audio/mpeg")
    except Exception as e:
        return Response(content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json")

@router.head("/api/tts/audio/{msg_id}")
@router.get("/api/tts/audio/{msg_id}")
async def tts_audio(msg_id: str):
    import re
    safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', msg_id)
    if not safe_id:
        return Response(status_code=404)
    cache_path = TTS_CACHE_DIR / f"{safe_id}.mp3"
    if not cache_path.exists():
        return Response(status_code=404)
    return FileResponse(cache_path, media_type="audio/mpeg", filename=f"{safe_id}.mp3")

@router.head("/api/theater/tts/audio/{msg_id}")
@router.get("/api/theater/tts/audio/{msg_id}")
async def theater_tts_audio(msg_id: str):
    import re
    safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', msg_id)
    if not safe_id:
        return Response(status_code=404)
    cache_path = THEATER_TTS_CACHE_DIR / f"{safe_id}.mp3"
    if not cache_path.exists():
        return Response(status_code=404)
    return FileResponse(cache_path, media_type="audio/mpeg", filename=f"{safe_id}.mp3")

@router.get("/api/tts/voices")
async def tts_voice_list():
    eleven_voices = []
    eleven_error = ""
    selected_eleven_ids = list(dict.fromkeys(
        voice_id for sender in ("aion", "connor")
        if (voice_id := str(SETTINGS.get(f"elevenlabs_{sender}_voice_id") or "").strip())
    ))
    if SETTINGS.get("elevenlabs_tts_key") and selected_eleven_ids:
        catalog = {}
        try:
            catalog = {v["uri"]: v for v in await elevenlabs_tts.list_voices()}
        except RuntimeError as exc:
            eleven_error = str(exc)
        for voice_id in selected_eleven_ids:
            uri = elevenlabs_tts.VOICE_PREFIX + voice_id
            eleven_voices.append(catalog.get(uri) or {"uri": uri, "customName": voice_id, "provider": "elevenlabs"})
    edge_voices = [v for v in EDGE_VOICES if v["uri"] in SETTINGS.get("edge_tts_favorites", [])]
    minimax_voices = []
    if get_key("minimax"):
        try:
            from chatroom import get_chatroom_names
            _user_name, aion_name, connor_name = get_chatroom_names()
        except Exception:
            aion_name, connor_name = "AI", "第二AI"
        for voice_id, name in (
            (str(SETTINGS.get("minimax_aion_voice_id") or "").strip(), aion_name),
            (str(SETTINGS.get("minimax_connor_voice_id") or "").strip(), connor_name),
        ):
            if voice_id:
                minimax_voices.append({
                    "uri": f"{MINIMAX_VOICE_PREFIX}{voice_id}",
                    "customName": f"{name} · 克隆音色",
                    "provider": "minimax",
                })
    key = get_key("siliconflow")
    if not key:
        return {"voices": minimax_voices + eleven_voices + edge_voices, "error": eleven_error}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                "https://api.siliconflow.cn/v1/audio/voice/list",
                headers={"Authorization": f"Bearer {key}"}
            )
        if resp.status_code != 200:
            return {"voices": minimax_voices + eleven_voices + edge_voices, "error": "硅基流动音色暂时不可用。" + eleven_error}
        data = resp.json()
        voices = data.get("result") or data.get("voices") or data.get("data") or []
        return {"voices": [{**v, "provider": "siliconflow"} for v in voices] + minimax_voices + eleven_voices + edge_voices, "error": eleven_error}
    except Exception as e:
        return {"voices": minimax_voices + eleven_voices + edge_voices, "error": "硅基流动音色暂时不可用。" + eleven_error}


@router.get("/api/tts/elevenlabs-voices")
async def elevenlabs_voice_catalog():
    try:
        return {"voices": await elevenlabs_tts.list_voices()}
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/api/tts/edge-voices")
async def edge_voice_catalog():
    favorites = SETTINGS.get("edge_tts_favorites", [])
    return {"voices": [{**v, "favorite": v["uri"] in favorites} for v in EDGE_VOICES]}


class EdgeVoiceFavorite(BaseModel):
    voice: str
    favorite: bool


@router.put("/api/tts/edge-voices")
async def set_edge_voice_favorite(body: EdgeVoiceFavorite):
    if body.voice not in {v["uri"] for v in EDGE_VOICES}:
        raise HTTPException(400, "请选择列表中的 Edge 音色")
    favorites = set(SETTINGS.get("edge_tts_favorites", []))
    if body.favorite:
        favorites.add(body.voice)
    else:
        favorites.discard(body.voice)
    updated = {**SETTINGS, "edge_tts_favorites": [v["uri"] for v in EDGE_VOICES if v["uri"] in favorites]}
    save_settings(updated)
    SETTINGS["edge_tts_favorites"] = updated["edge_tts_favorites"]
    return await edge_voice_catalog()


def list_codex_models() -> list[dict]:
    import codex_models
    return codex_models.list_codex_models()


@router.get("/api/settings/codex-models")
async def get_codex_models():
    import codex_models
    return {"models": list_codex_models(), "current": normalize_sentinel_codex_model(SETTINGS.get("sentinel_codex_model")),
            "catalog":codex_models.catalog_state()}


@router.post("/api/settings/codex-models/refresh")
async def refresh_codex_models():
    """问一次 Codex 账号现在有哪些模型（不调模型、不扣额度），新模型会出现在各处的下拉框里。"""
    import codex_models
    try:
        models = await codex_models.refresh()
    except (RuntimeError, OSError, TimeoutError, ValueError) as error:
        raise HTTPException(400, f"没能刷新：{error}")
    return {"models": models, "catalog":codex_models.catalog_state(),
            "current":normalize_sentinel_codex_model(SETTINGS.get("sentinel_codex_model"))}
