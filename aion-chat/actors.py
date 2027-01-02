"""
角色登记表：六个 AI 座位。

- 座位 1 = 原「主 AI」（aion），座位 2 = 原「第二 AI」（connor）：名字仍以世界书 ai_name /
  聊天室 connor_name 为准（单一来源），这里只补充头像、签名、相遇日、Memory Hub 身份等。
- 座位 3～6 为新角色（ai3～ai6），默认座位 3 启用，其余留空位以后启用。
- 数据存 data/actors.json，手机 App 与浏览器共用。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from config import BASE_DIR, DATA_DIR, load_worldbook
from request_limits import read_body_limited, read_upload_limited

router = APIRouter()

ACTORS_PATH = DATA_DIR / "actors.json"
AVATAR_DIR = DATA_DIR / "skin"
SEAT_IDS = ["aion", "connor", "ai3", "ai4", "ai5", "ai6"]
EDITABLE = ("name", "avatar", "sign", "color", "memory_hub", "meet_since", "enabled", "model", "background_model")
COLORS = ["#5c86c8", "#c98a5c", "#5ca88f", "#9a7bd0", "#c96f8f", "#6f9fc9"]
AVATAR_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}

_DEFAULTS: dict[str, dict[str, Any]] = {
    "aion": {"avatar": "/public/AIIcon.png", "memory_hub": "claude", "enabled": True},
    "connor": {"avatar": "/public/codexicon.png", "memory_hub": "lucien", "enabled": True},
    "ai3": {"name": "Jasper", "memory_hub": "jasper", "enabled": True},
    "ai4": {"enabled": False},
    "ai5": {"enabled": False},
    "ai6": {"enabled": False},
}


def _connor_name() -> str:
    try:
        from chatroom import load_chatroom_config
        return (load_chatroom_config().get("connor_name") or "").strip()
    except Exception:
        return ""


def _load_raw() -> dict[str, Any]:
    if ACTORS_PATH.exists():
        try:
            data = json.loads(ACTORS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_raw(data: dict[str, Any]) -> None:
    ACTORS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACTORS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ACTORS_PATH)


def list_actors(include_disabled: bool = True) -> list[dict[str, Any]]:
    raw = _load_raw().get("seats", {})
    wb = load_worldbook()
    result = []
    for index, actor_id in enumerate(SEAT_IDS):
        item: dict[str, Any] = {
            "id": actor_id,
            "seat": index + 1,
            "name": "",
            "avatar": "",
            "sign": "",
            "color": COLORS[index],
            "memory_hub": "",
            "meet_since": "",
            "enabled": False,
            # 该 AI 自己的模型：座位私聊、交接卡、做梦都用它；没设就跳过，不换别的模型
            "model": "",
            # 后台活动（自主活动、做梦、交接卡、旅行、出门逛）走的线路：必须和 model 是同一个模型，只是换个中转站
            "background_model": "",
            "builtin": actor_id in ("aion", "connor"),
        }
        item.update(copy.deepcopy(_DEFAULTS[actor_id]))
        stored = raw.get(actor_id) if isinstance(raw, dict) else None
        if isinstance(stored, dict):
            item.update({k: stored[k] for k in EDITABLE if k in stored})
        # 前两个座位的名字以原有设置为准
        if actor_id == "aion":
            item["name"] = (wb.get("ai_name") or "").strip() or item["name"] or "AI"
        elif actor_id == "connor":
            item["name"] = _connor_name() or item["name"] or "第二AI"
        elif not item["name"]:
            item["name"] = f"空位 {index + 1}"
        item["api"] = api_summary(actor_id)
        if include_disabled or item["enabled"]:
            result.append(item)
    return result


_SEAT_NAMES_CACHE: tuple[float, dict[str, str]] = (0.0, {})


def seat_names() -> dict[str, str]:
    """座位 3～6（狗蛋等）的名字，给只认小克 / Lucien 的名字表补上。

    2026-10-30：很多拼聊天记录的地方只认 user / aion / connor，狗蛋的话被写成「ai3」，
    AI 读到后又照抄进日记和记忆。拼记录时常在循环里调用，所以缓存几秒。
    """
    global _SEAT_NAMES_CACHE
    now = time.monotonic()
    if now - _SEAT_NAMES_CACHE[0] < 5:
        return dict(_SEAT_NAMES_CACHE[1])
    try:
        names = {a["id"]: a["name"] for a in list_actors() if a["id"] not in ("aion", "connor") and a.get("name")}
    except Exception:
        names = {}
    _SEAT_NAMES_CACHE = (now, names)
    return dict(names)


def get_actor(actor_id: str) -> dict[str, Any] | None:
    return next((a for a in list_actors() if a["id"] == actor_id), None)


def memory_hub_id(actor_id: str) -> str:
    actor = get_actor(actor_id)
    return (actor or {}).get("memory_hub", "").strip() if actor and actor.get("enabled") else ""


def display_name(actor_id: str) -> str:
    actor = get_actor(actor_id)
    return actor["name"] if actor else actor_id


# ── 每位 AI 自己的 API（自己填地址 + Key + 模型）──
# 存在设置的 seat_model_routes 里（id = seat_<座位>），和设置页的 custom_model_routes 分开：
# 设置页接口不返回它（Key 不会回到浏览器），设置页保存时也不会把它整份覆盖掉。
# 运行时 refresh_custom_models 会把它并进模型列表，聊天、聊天室、交接卡、做梦都能直接用。

def _seat_route_id(actor_id: str) -> str:
    return f"seat_{actor_id}"


def _seat_routes() -> list[dict]:
    from config import SEAT_ROUTES_KEY, SETTINGS
    return [r for r in (SETTINGS.get(SEAT_ROUTES_KEY) or []) if isinstance(r, dict)]


def _seat_route(actor_id: str) -> dict[str, Any] | None:
    from config import normalize_custom_model_routes
    rid = _seat_route_id(actor_id)
    return next((r for r in normalize_custom_model_routes(_seat_routes()) if r["id"] == rid), None)


def api_summary(actor_id: str) -> dict[str, Any] | None:
    route = _seat_route(actor_id)
    if not route or not route.get("models"):
        return None
    m = route["models"][0]
    return {"base_url": route["base_url"], "model": m["model"], "key": m["key"], "has_key": bool(route.get("api_key"))}


def _write_routes(routes: list[dict]) -> None:
    from config import SEAT_ROUTES_KEY, SETTINGS, normalize_custom_model_routes, refresh_custom_models, save_settings
    SETTINGS[SEAT_ROUTES_KEY] = normalize_custom_model_routes(routes)
    save_settings(SETTINGS)
    refresh_custom_models()


def save_seat_api(actor_id: str, name: str, api: dict[str, Any]) -> str:
    """保存这位 AI 自己的 API，返回对应的模型键。

    Key 留空 = 沿用已保存的；要清空 Key 传 clear_key=true（不会把空串当成「不修改」）。
    """
    from config import BUILTIN_MODELS, MODELS, SETTINGS, route_model_keys
    base_url = str(api.get("base_url") or "").strip().rstrip("/")
    model = str(api.get("model") or "").strip()
    api_key = str(api.get("api_key") or "").strip()
    if not re.fullmatch(r"https?://[^\s/]+(/\S*)?", base_url):
        raise HTTPException(400, "API 地址要以 http:// 或 https:// 开头")
    if not model or len(model) > 120:
        raise HTTPException(400, "请填写模型名")
    existing = _seat_route(actor_id)
    if api.get("clear_key") is True:
        api_key = ""
    elif not api_key and existing:
        api_key = existing.get("api_key", "")
    key = f"{name}专属·{model}"[:100]
    if key in BUILTIN_MODELS:
        key = f"{actor_id}·{key}"
    rid = _seat_route_id(actor_id)
    others = [r for r in _seat_routes() if r.get("id") != rid]
    taken = MODELS.get(key)
    if (taken and taken.get("route_id") != rid) or key in route_model_keys(SETTINGS.get("custom_model_routes")) \
            or key in route_model_keys(others):
        raise HTTPException(400, "这个模型名和已有线路重名了，换一个写法试试")
    _write_routes(others + [{"id": rid, "name": f"{name} 专属线路", "base_url": base_url, "api_key": api_key,
                             "models": [{"key": key, "model": model}]}])
    return key


def remove_seat_api(actor_id: str) -> None:
    rid = _seat_route_id(actor_id)
    _write_routes([r for r in _seat_routes() if r.get("id") != rid])


def set_sign(actor_id: str, sign: str) -> bool:
    """AI 自己换签名（self_sign.py）。只动 sign 这一项。"""
    if actor_id not in SEAT_IDS:
        return False
    data = _load_raw()
    seat = data.setdefault("seats", {}).setdefault(actor_id, {})
    if seat.get("sign") == sign:
        return False
    seat["sign"] = sign
    _save_raw(data)
    return True


def set_own_model_from_elsewhere(actor_id: str, model: str) -> None:
    """在私聊页、群聊设置里给小克 / Lucien 换模型时，名片上的「TA 自己的模型」也跟着换。
    11-03 小猫：在名片里换了模型，开着的群聊和私聊还在用旧的、报旧渠道的错。现在三处是同一个设置。"""
    model = str(model or "").strip()
    if actor_id not in ("aion", "connor") or not model:
        return
    data = _load_raw()
    seat = data.setdefault("seats", {}).setdefault(actor_id, {})
    if seat.get("model") == model:
        return
    seat["model"] = model
    _save_raw(data)


def _sync_chatroom_model(actor_id: str, model: str) -> None:
    """前两位在聊天室里也用 TA 自己的模型。"""
    if actor_id not in ("aion", "connor") or not model:
        return
    from chatroom import load_chatroom_config, save_chatroom_config
    cfg = load_chatroom_config()
    cfg["aion_model" if actor_id == "aion" else "connor_model"] = model
    save_chatroom_config(cfg)


@router.get("/api/actors")
async def api_list_actors():
    wb = load_worldbook()
    rows = list_actors()
    # Display the actual resolver's choice without changing any saved policy.
    from routes.chatroom import _room_models
    from seat_chat import seat_model
    from memory_hub_jobs import background_model
    import jasper_agent_client as native
    aion_home, connor_home = _room_models(None)
    for row in rows:
        actor = row["id"]
        home = aion_home if actor == "aion" else connor_home if actor == "connor" else seat_model(actor)
        background = background_model(actor)
        native_selected = native.is_native_route(home)
        def label(key):
            if native.is_native_route(key):
                try:
                    choice = native.home_model_choice()
                except native.NativeUnavailable:
                    return "AGY · 已选型号无法确认"
                return "AGY · " + (choice or "订阅自身默认")
            return str(key or "")
        row["home_model_effective"] = label(home)
        row["background_model_effective"] = label(background)
        row["native_home_selected"] = native_selected
    return {"user": {"name": (wb.get("user_name") or "").strip() or "你", "avatar": "/public/UserIcon.png"},
            "actors": rows}


# Hub 那边的别名（大小写不敏感）。Hub 窗口 11-06 给的
HUB_ALIASES = {"cloudy": "claude", "gpt": "lucien", "gemini": "jasper"}


def _hub_identity(value: str) -> str:
    text = str(value or "").strip().lower()
    return HUB_ALIASES.get(text, text)


def _hub_identity_taken_by(actor_id: str, value: str) -> str:
    """这个身份别的座位是不是在用（含停用的座位）。填了别人的身份就会读到别人的私人记忆。"""
    wanted = _hub_identity(value)
    if not wanted:
        return ""
    for other in list_actors(include_disabled=True):
        if other["id"] != actor_id and _hub_identity(other.get("memory_hub")) == wanted:
            return other.get("name") or other["id"]
    return ""


@router.put("/api/actors/{actor_id}")
async def api_update_actor(actor_id: str, request: Request):
    if actor_id not in SEAT_IDS:
        raise HTTPException(404, "没有这个座位")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "格式不正确")
    if not isinstance(body, dict):
        raise HTTPException(400, "格式不正确")
    updates: dict[str, Any] = {}
    for key in EDITABLE:
        if key not in body:
            continue
        value = body[key]
        if key == "enabled":
            if actor_id == "aion":
                continue  # 主 AI 始终启用
            updates[key] = bool(value)
        elif key == "meet_since":
            value = str(value or "").strip()
            if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
            updates[key] = value
        elif key == "avatar":
            value = str(value or "").strip()
            if value and not re.fullmatch(r"/(public|skin-assets|static)/[\w\-./]+", value):
                raise HTTPException(400, "头像地址不正确")
            updates[key] = value
        elif key == "color":
            value = str(value or "").strip()
            if value and not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                raise HTTPException(400, "颜色格式应为 #RRGGBB")
            updates[key] = value
        elif key == "memory_hub":
            value = str(value or "").strip()[:200]
            taken_by = _hub_identity_taken_by(actor_id, value)
            if taken_by:
                raise HTTPException(400, f"这个 Memory Hub 身份 {taken_by} 已经在用了，换一个，或者留空")
            updates[key] = value
        elif key in ("model", "background_model"):
            from config import MODELS
            value = str(value or "").strip()
            if value and value not in MODELS:
                raise HTTPException(400, "没有这个模型，请先在设置里添加线路")
            from config import CODEX_ONLY_FOR_LUCIEN, codex_forbidden, others_private_route
            if value and codex_forbidden(actor_id, value):
                raise HTTPException(400, CODEX_ONLY_FOR_LUCIEN)
            if value and others_private_route(actor_id, value):
                raise HTTPException(400, "这是别人的专属线路，不能给 TA 用")
            updates[key] = value
        else:
            updates[key] = str(value or "").strip()[:200]
    if actor_id in ("aion", "connor"):
        updates.pop("name", None)  # 前两位改名请在世界书 / 聊天室设置里改，保持单一来源
    notice = _check_background_model(actor_id, body, updates)  # 任何东西写盘之前先校验，拒绝时什么都不改
    if "api" in body:
        api = body["api"]
        if api is None:
            # 不再用自己填的 API：删掉专属线路；如果正用着它，模型一起清空
            own = api_summary(actor_id)
            remove_seat_api(actor_id)
            current = updates.get("model", (get_actor(actor_id) or {}).get("model", ""))
            if own and current == own["key"]:
                updates["model"] = ""
        elif isinstance(api, dict):
            name = str(updates.get("name") or (get_actor(actor_id) or {}).get("name") or actor_id)
            updates["model"] = save_seat_api(actor_id, name, api)
        else:
            raise HTTPException(400, "api 格式不正确")
    data = _load_raw()
    seats = data.setdefault("seats", {})
    seats.setdefault(actor_id, {}).update(updates)
    _save_raw(data)
    if updates.get("model"):
        _sync_chatroom_model(actor_id, updates["model"])
    result = get_actor(actor_id)
    if notice:
        result = dict(result or {}, notice=notice)
    return result


def _check_background_model(actor_id: str, body: dict, updates: dict) -> str:
    """后台线路必须和这次保存后的平时模型是同一个模型（只是换一家中转站）。

    - 这次新选了一条对不上的后台线路：拒绝（400），什么都不改；
    - 只是换了平时的模型（比如升级到新版本），原来的后台线路对不上了：自动清空后台线路，
      平时的模型照常保存，返回一句提醒。换模型永远不会被后台线路卡住。
      请求里带不带后台字段都一样处理。
    """
    from config import MODELS, same_model_id
    current = get_actor(actor_id) or {}
    stored = current.get("background_model", "")
    requested = updates.get("background_model")
    changing_main = "model" in updates or "api" in body
    if not requested and not (stored and changing_main and "background_model" not in updates):
        return ""
    background = requested or stored
    api = body.get("api") if "api" in body else None
    if isinstance(api, dict):
        main_id = str(api.get("model") or "")
    else:
        main_key = updates.get("model", current.get("model", ""))
        if "api" in body and api is None:
            own = api_summary(actor_id)
            if own and main_key == own["key"]:
                main_key = ""  # 这次会清掉自己填的线路，平时模型随之清空
        main_id = (MODELS.get(main_key) or {}).get("model", "") if main_key else ""
    if not main_id or same_model_id((MODELS.get(background) or {}).get("model", ""), main_id):
        return ""
    if background == stored:
        updates["background_model"] = ""
        return "平时的模型换了，原来的后台线路是旧模型，已经清空（后台暂时和平时走同一条）。需要的话再选一条同模型的后台线路。"
    raise HTTPException(400, "后台用的线路要和平时是同一个模型（只是换一家中转站），这样做梦、交接卡还是 TA 自己写的")


@router.post("/api/actors/{actor_id}/avatar")
async def api_upload_avatar(actor_id: str, file: UploadFile = File(...)):
    if actor_id not in SEAT_IDS and actor_id != "user":
        raise HTTPException(404, "没有这个座位")
    ext = AVATAR_TYPES.get((file.content_type or "").lower())
    if not ext:
        raise HTTPException(400, "只支持 jpg / png / webp / gif 图片")
    content = await read_upload_limited(file, 4 * 1024 * 1024, "头像不能超过 4MB")
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha1(content).hexdigest()[:16] + ext
    (AVATAR_DIR / name).write_bytes(content)
    url = f"/skin-assets/{name}"
    if actor_id != "user":
        data = _load_raw()
        data.setdefault("seats", {}).setdefault(actor_id, {})["avatar"] = url
        _save_raw(data)
    return {"url": url}


@router.get("/ai-cards")
async def ai_cards_page():
    return FileResponse(BASE_DIR / "static" / "ib" / "cards.html", headers={"Cache-Control": "no-cache"})


# ── 人设包：种子 + 起始性格 + 关于用户 ──
# 种子分区（核心身份、关系锚点、边界与禁令）在人设进化中完全锁定，其余分区会慢慢生长。
SEED_LOCKED_SECTIONS = ["identity_core", "relationship_core", "boundaries_and_forbidden"]
USER_SECTION_LABELS = {
    "basic_profile": "基础资料",
    "life_context": "生活与作息",
    "preferences_and_relationship": "偏好与关系期待",
    "additional_notes": "补充",
}


def seed_locked_sections(actor_id: str) -> list[str]:
    seat = (_load_raw().get("seats") or {}).get(actor_id) or {}
    keys = seat.get("seed_locked_sections")
    return list(keys) if isinstance(keys, list) else list(SEED_LOCKED_SECTIONS)


def save_persona_sections(actor_id: str, sections: dict[str, str]) -> None:
    """人格成长改写座位人设分区（只动这一位的 persona_sections）。"""
    data = _load_raw()
    data.setdefault("seats", {}).setdefault(actor_id, {})["persona_sections"] = dict(sections)
    _save_raw(data)


def persona_evolution_enabled(actor_id: str) -> bool:
    seat = (_load_raw().get("seats") or {}).get(actor_id) or {}
    return bool(seat.get("persona_evolution_enabled"))


def set_persona_evolution_enabled(actor_id: str, enabled: bool) -> None:
    data = _load_raw()
    data.setdefault("seats", {}).setdefault(actor_id, {})["persona_evolution_enabled"] = bool(enabled)
    _save_raw(data)


def persona_sections(actor_id: str) -> dict[str, str]:
    """座位 3～6 的人设分区（前两位以世界书 / 聊天室设置为准）。"""
    seat = (_load_raw().get("seats") or {}).get(actor_id) or {}
    sections = seat.get("persona_sections")
    return {k: str(v) for k, v in sections.items()} if isinstance(sections, dict) else {}


MAX_PACK_BYTES = 256 * 1024


def _clean_sections(raw: Any, allowed: set[str], *, who: str, required: str = "") -> dict[str, str]:
    """校验一组人设分区。缺失、为空、类型不对都拒绝，避免一个写错的人设包把已有身份清空。"""
    if not isinstance(raw, dict) or not raw:
        raise HTTPException(400, f"{who}：分区必须是非空的对象")
    unknown = set(raw) - allowed
    if unknown:
        raise HTTPException(400, f"{who}：不认识的分区 {', '.join(sorted(unknown))}")
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str):
            raise HTTPException(400, f"{who}：分区 {key} 必须是文字")
        cleaned[key] = value.strip()[:6000]
    if not any(cleaned.values()):
        raise HTTPException(400, f"{who}：分区内容全是空的")
    if required and not cleaned.get(required):
        raise HTTPException(400, f"{who}：缺少 {required}")
    return cleaned


@router.get("/api/actors/{actor_id}/persona")
async def api_get_persona(actor_id: str):
    """世界书里编辑 Lucien、座位 3～6 的人设分区（小克的在世界书本身）。"""
    if actor_id == "connor":
        from chatroom import load_chatroom_config
        cfg = load_chatroom_config()
        return {"sections": cfg.get("connor_persona_sections") or {}, "legacy": cfg.get("connor_persona") or ""}
    if actor_id not in SEAT_IDS or actor_id == "aion":
        raise HTTPException(404, "这里只编辑 Lucien 和座位的人设")
    return {"sections": persona_sections(actor_id), "legacy": ""}


@router.put("/api/actors/{actor_id}/persona")
async def api_save_persona(actor_id: str, request: Request):
    from persona_evolution import _AI_SECTION_KEYS, _compile_ai_persona_sections
    if actor_id not in SEAT_IDS or actor_id == "aion":
        raise HTTPException(404, "这里只编辑 Lucien 和座位的人设")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "格式不正确")
    sections = _clean_sections((body or {}).get("sections") if isinstance(body, dict) else None,
                               set(_AI_SECTION_KEYS), who=display_name(actor_id), required="identity_core")
    if actor_id == "connor":
        from chatroom import load_chatroom_config, save_chatroom_config
        cfg = load_chatroom_config()
        cfg["connor_persona_sections"] = sections
        cfg["connor_persona"] = _compile_ai_persona_sections(sections, actor="connor")
        save_chatroom_config(cfg)
    else:
        save_persona_sections(actor_id, sections)
    return {"ok": True, "sections": sections}


@router.post("/api/actors/persona-pack")
async def api_import_persona_pack(request: Request):
    """导入人设包：写入世界书（主 AI + 关于用户）、聊天室设置（第二位）和登记表（3～6 号）。

    整包先全部校验，有任何问题就 400、什么都不写；通过后先备份再写入。
    """
    import uuid
    from datetime import datetime
    from config import save_worldbook
    from persona_evolution import _AI_SECTION_KEYS, _compile_ai_persona_sections

    raw = await read_body_limited(request, MAX_PACK_BYTES, "人设包过大")
    try:
        pack = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "格式不正确")
    if not isinstance(pack, dict) or set(pack) - {"about_user", "actors", "note", "version"}:
        raise HTTPException(400, "格式不正确：顶层只能有 about_user / actors")
    actors_pack = pack.get("actors")
    if actors_pack is not None and (not isinstance(actors_pack, dict) or set(actors_pack) - set(SEAT_IDS)):
        raise HTTPException(400, "actors 里只能是 aion / connor / ai3～ai6")
    actors_pack = actors_pack or {}
    sections_by_actor: dict[str, dict[str, str]] = {}
    for aid, entry in actors_pack.items():
        if not isinstance(entry, dict):
            raise HTTPException(400, f"{aid}：必须是带 sections 的对象")
        sections_by_actor[aid] = _clean_sections(entry.get("sections"), set(_AI_SECTION_KEYS), who=aid, required="identity_core")
    about = None
    if "about_user" in pack:
        about = _clean_sections(pack["about_user"], set(USER_SECTION_LABELS), who="about_user")
    if not sections_by_actor and about is None:
        raise HTTPException(400, "人设包是空的")

    from chatroom import load_chatroom_config, save_chatroom_config
    wb = load_worldbook()
    cfg = load_chatroom_config()
    backup = {
        "at": time.time(),
        "worldbook": {k: wb.get(k) for k in ("ai_persona", "ai_persona_sections", "user_persona", "user_persona_sections")},
        "chatroom": {k: cfg.get(k) for k in ("connor_persona", "connor_persona_sections")},
        "seats": _load_raw().get("seats", {}),
    }
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = DATA_DIR / f"persona_pack_backup_{stamp}_{uuid.uuid4().hex[:6]}.json"
    backup_path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")

    if about is not None:
        wb["user_persona_sections"] = about
        wb["user_persona"] = "\n\n".join(f"[{USER_SECTION_LABELS[k]}]\n{v}" for k, v in about.items() if v)
    if "aion" in sections_by_actor:
        wb["ai_persona_sections"] = sections_by_actor["aion"]
        wb["ai_persona"] = _compile_ai_persona_sections(sections_by_actor["aion"], actor="main_ai")
    save_worldbook(wb)
    if "connor" in sections_by_actor:
        cfg["connor_persona_sections"] = sections_by_actor["connor"]
        cfg["connor_persona"] = _compile_ai_persona_sections(sections_by_actor["connor"], actor="connor")
        save_chatroom_config(cfg)
    data = _load_raw()
    for aid, sections in sections_by_actor.items():
        if aid in ("aion", "connor"):
            continue
        data.setdefault("seats", {}).setdefault(aid, {})["persona_sections"] = sections
    _save_raw(data)
    return {"ok": True, "imported": sorted(sections_by_actor), "about_user": about is not None, "backup": backup_path.name}
