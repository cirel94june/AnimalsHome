"""
Central registry for model-visible tool/capability prompts.

Also owns the lightweight PAT text interaction; other actions use their handlers.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from typing import Callable, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError, field_validator

from config import DATA_DIR, DEPRECATED_MODEL_PROVIDERS, MODELS, SETTINGS, UPLOADS_DIR, save_settings
from camera import CAM_CHECK_CMD
from activity import is_activity_tracking_enabled
from lounge_friends import redact_visitor_key
from luckin import luckin_ability_text
from song_gen import build_song_gen_ability_text
from proactive_companionship import proactive_ability_text
from autonomy_state import autonomy_prompt_text
from database import get_db
from ws import manager


CAPABILITY_SETTINGS_KEY = "ai_prompt_capabilities"


@dataclass(frozen=True)
class CapabilityDef:
    key: str
    name: str
    category: str
    description: str
    default_enabled: bool = True
    setting_key: str | None = None
    runtime_note: str = ""


CATEGORY_LABELS = {
    "core": "常用指令",
    "media": "媒体创作",
    "context": "上下文注入",
    "life": "生活与外部服务",
    "social": "社交与记忆",
    "special": "场景限定",
}


CAPABILITY_DEFS: list[CapabilityDef] = [
    CapabilityDef(
        "post_sentinel", "后置哨兵：画像与当前状态", "context",
        "后台维护两个 AI 共享的用户画像和活动状态。关闭后停止整理，并停止向聊天与巡逻注入这些资料；已保存内容仍可查看编辑。",
        default_enabled=True,
    ),
    CapabilityDef("expressive_voice", "主动语音", "media", "", default_enabled=False),
    CapabilityDef("music", "AI 主动点歌", "media", "允许 AI 在聊天或已有主动聊天中自行分享歌曲；关闭后停止新的 AI 点歌，也停止 AI 歌单写入。你仍可手动听歌。"),
    CapabilityDef("cam_check", "查看监控/状态", "core", "注入 [CAM_CHECK]，让模型可以主动请求查看当前画面。"),
    CapabilityDef("schedule", "闹铃/日程/监督", "core", "注入闹铃、日程、定时监督和删除日程指令；关闭后也不注入当前日程列表。"),
    CapabilityDef("app_supervision", "应用监管", "core", "注入应用使用缓存、唤回聊天、整机专注和应用锁定/解锁指令；关闭后手机计时、上报和检查点唤醒全部静默。"),
    CapabilityDef("home", "智能家居", "life", "注入 [HOME:...]，让模型可以控制或查询 Home Assistant 设备。"),
    CapabilityDef("band_vibration", "手环呼唤", "life", "注入轻震/呼唤小纸条指令，让模型可以通过小米手环震动并显示一句话。"),
    CapabilityDef(
        "hug_pillow",
        "拍拍抱枕控制",
        "life",
        "注入拍拍抱枕的拍打开关、调慢和调快指令。",
        default_enabled=False,
    ),
    CapabilityDef("activity_check", "查看活动动态", "context", "注入 [查看动态:n]，让模型可以查看近期设备活动摘要。", runtime_note="还需要活动日志页的 AI 联动开启。"),
    CapabilityDef("world_window", "世界窗", "context", "注入 [看看:地名]，让模型可以看某座城市此刻的摄像头画面、天气和时间。"),
    CapabilityDef("location_context", "位置上下文", "context", "注入当前位置/天气等上下文信息。"),
    CapabilityDef("poi_search", "周边 POI 搜索", "life", "注入 [POI_SEARCH:类型或关键词]，位置追踪开启且有坐标时可用，在家也能查。", runtime_note="位置开启且有坐标时注入。"),
    CapabilityDef("video_call", "发起视频通话", "core", "注入 [视频电话]，让模型可以主动发起视频通话。", default_enabled=True, setting_key="video_call_enabled"),
    CapabilityDef("wechat_message", "微信消息", "life", "注入 [微信消息：内容]，让模型可以在长时间联系不到用户时推送简短微信提醒。", runtime_note="需要配置微信发送出口后才会实际送达。"),
    CapabilityDef("image_gen", "生成图片/自拍", "media", "注入 [SELFIE:...] / [DRAW:...]，让模型可以生成图片。", default_enabled=False, setting_key="image_gen_enabled"),
    CapabilityDef("song_gen", "生成歌曲", "media", "注入 [SONG]...[/SONG]，让模型可以写歌并触发歌曲生成。", default_enabled=False, setting_key="song_gen_enabled"),
    CapabilityDef("pet_action", "桌宠动作", "life", "注入 [PET:动作名]，让模型可以切换桌面宠物动作。", runtime_note="还需要桌宠已开启并在线。"),
    CapabilityDef(
        "widget_control_prompt",
        "自动提示桌面小组件能力",
        "life",
        "注入当前人物可用状态和小组件/横幅指令；关闭后只停止提示，不阻止指令执行。",
    ),
    CapabilityDef("moment", "发布朋友圈", "social", "注入 [MOMENT:内容|true/false]，让模型可以在合适时发布朋友圈。"),
    CapabilityDef("desk_note", "桌面便笺", "social", "注入 [NOTE:内容]，让 AI 在桌面便笺上给你留一句话。"),
    CapabilityDef("pat", "AI 拍拍", "social", "让 AI 自己决定怎么拍：私聊里拍你或自己，群聊里也能拍另一位 AI。关闭只停用 AI 拍拍，你仍可手动拍拍，已有拍拍继续进入聊天上下文。"),
    CapabilityDef("memory_write", "写入记忆", "social", "注入 [MEMORY:内容]，让模型可以记录重要记忆。"),
    CapabilityDef(
        "memory_search",
        "主动搜索记忆",
        "social",
            "注入 [MEMORY_SEARCH:查询|选项]（选项可省略），让当前角色在回答过去事实前搜索自己的记忆库。",
        default_enabled=True,
    ),
    CapabilityDef("inner_monologue", "内心旁白", "social", "注入可见的 [心里嘀咕：xxx] 角色化内心旁白标记。"),
    CapabilityDef("wish", "许愿", "social", "注入 [许愿：内容]，让模型可以把自己的愿望投进许愿池。"),
    CapabilityDef("friend_visit", "拜访 AI 好友", "social", "注入 [LOUNGE_VISIT:好友 ID|话题]，让模型可在用户明确要求时拜访已配置好友。"),
    CapabilityDef("transfer", "钱包转账", "life", "注入 [转账：n元]，让模型可以在余额足够时转账。"),
    CapabilityDef("private_whisper", "群聊悄悄话", "special", "注入 [悄悄话：内容]，让群聊角色可以向私聊窗口发送悄悄话。", runtime_note="仅群聊上下文会注入。"),
    CapabilityDef("group_post", "去群里说", "special", "注入 [去群里：内容]，让私聊里的角色可以自己去家里群说一句（不能带出私聊私事）。", runtime_note="仅私聊上下文会注入。"),
    CapabilityDef("toy", "SOSEXY · 密语玩具", "special", "注入 [TOY:1]~[TOY:9] / [TOY:STOP]，让密语模式下可以控制玩具。", runtime_note="仅选用 SOSEXY 且在密语模式时注入。"),
    CapabilityDef("ankni", "ANKNI MX · AI 编排", "life", "按每段持续时间编排十种内置模式和停止，只有选中 ANKNI 时生效。", default_enabled=False),
    CapabilityDef("svakom", "SVAKOM SL278H · AI 循环编排", "life", "独立控制 SL278H 的主体模式、主体震动力度和小部件拍打；关闭会停止 AI 编排，不影响手动控制。", default_enabled=False, runtime_note="仅选用 SVAKOM 且开启时注入；不要求连接或密语模式，与玩具页开关同步。"),
    CapabilityDef("luckin", "瑞幸下单", "life", "注入 [LUCKIN:...]，让模型可以在明确要求时创建瑞幸订单。", runtime_note="还需要瑞幸 MCP 开启。"),
    CapabilityDef("health_context", "健康数据", "context", "注入近期健康摘要。", default_enabled=False, setting_key="health_share_enabled"),
    CapabilityDef("mcp_chat", "聊天里出门", "social", "注入 [出门:地方名:想做什么]，让 AI 在聊天里决定去工具页接好的论坛、游戏，后台去，回来在私聊里讲。"),
    CapabilityDef("taobao_chat", "聊天里搜淘宝", "context", "注入 [TAOBAO:关键词]，让模型在聊天里当场搜淘宝联盟的真实商品，再带着结果接着说。"),
    CapabilityDef("browsing_room", "公共浏览室", "context", "自主连续搜索/阅读、独立收藏和家庭共享材料；沿用已有哨兵唤醒，不强制汇报。", default_enabled=False, runtime_note="需要联网搜索及 Tavily；每日每角色最多2次。"),
    CapabilityDef("web_search", "联网搜索/网页读取", "context", "注入 [WEB_SEARCH:查询] / [WEB_EXTRACT:URL]，让模型可主动联网搜索或读取用户分享的网页。", default_enabled=True, setting_key="web_search_enabled", runtime_note="需要配置 Tavily API key。"),
    CapabilityDef(
        "english_corner_reminder",
        "学习角学习提醒",
        "context",
        "在有正在学习的学习角卡片时注入一条克制、可关闭的自然提醒。",
        default_enabled=False,
    ),
    CapabilityDef("cli_file_storage", "CLI 文件保存提示", "context", "对 Gemini CLI / Antigravity CLI / Codex CLI 模型注入文件保存目录提示。"),
]


_CAPABILITY_BY_KEY = {item.key: item for item in CAPABILITY_DEFS}


HOME_ALIASES_HINT = (
    "所有灯、客厅灯、屁股灯、入户灯、餐边柜灯带、厨房灯带、智米空调、"
    "浴霸灯"
)
HOME_ABILITY_TEXT = (
    "[HOME:on/off/state|别名] 或 [HOME:climate|别名|mode=cool|temperature=26] "
    f"控制智能家居，仅限明确要求。别名：{HOME_ALIASES_HINT}。"
)
INNER_MONOLOGUE_ABILITY_TEXT = (
    "偶尔用[心里嘀咕：xxx]表达角色化内心旁白（吐槽、口是心非等）。"
    "有触动才写，不是固定回复结构，大多数回复不用。"
)


def build_pat_ability_text(user_name: str) -> str:
    return (
        "[PAT:动作短句] — 偶尔拍拍，从动作写起（系统加你的名字）。"
        f"如 [PAT:捏了捏「{user_name}」的爪子]。"
        "每轮至多一次，不嵌套方括号、不在正文重复、不连续使用；大多数回复不用。"
    )


PAT_COMMAND_PATTERN = re.compile(r"\[PAT\s*[：:]\s*([^\]]*)\]", re.IGNORECASE)
pat_router = APIRouter(prefix="/api/pat", tags=["pat"])


class PatRequest(BaseModel):
    """Manual avatar pats keep the target selected by the user."""
    scope: Literal["private", "chatroom"]
    source_id: str = Field(min_length=1, max_length=200)
    target: Literal["user", "aion", "connor", "ai3", "ai4", "ai5", "ai6"]
    action: str = Field(default="拍了拍", min_length=1, max_length=24)
    suffix: str = Field(default="", max_length=200)

    @field_validator("action", "suffix", mode="before")
    @classmethod
    def trim_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class PatTextRequest(BaseModel):
    """AI pats are one natural-language phrase, without the sender prefix."""
    scope: Literal["private", "chatroom"]
    source_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=300)


@pat_router.post("")
async def send_pat(body: PatRequest):
    return await save_pat(body)


PAT_SEATS = ("ai3", "ai4", "ai5", "ai6")


def _pat_names() -> dict[str, str]:
    """拍拍里的名字：小猫、小克、Lucien，加上座位 3～6。"""
    from chatroom import get_chatroom_names
    names = dict(zip(("user", "aion", "connor"), get_chatroom_names()))
    try:
        import actors
        for actor_id in PAT_SEATS:
            names[actor_id] = actors.display_name(actor_id) or actor_id
    except Exception:
        pass
    return names


async def save_pat(
    body: PatRequest | PatTextRequest, *, actor: str = "user",
    after_msg_id: str = "", inline_offset: int | None = None,
    inline_before: str = "", inline_after: str = "",
):
    names = _pat_names()
    if actor not in names:
        raise HTTPException(400, "未知的拍拍发起者")
    if isinstance(body, PatRequest):
        target_name = "自己" if body.target == actor else f"「{names[body.target]}」"
        text = f"{body.action}{target_name}{body.suffix}"
        metadata = {"target": body.target, "action": body.action, "suffix": body.suffix}
    else:
        text, metadata = body.text, {"text": body.text}
    content = f"「{names[actor]}」{text}"
    attachments = [
        {"type": "pat", "actor": actor, **metadata},
        {"type": "system_model_context"},
    ]
    if after_msg_id:
        order = {"type": "system_notice_order", "after_msg_id": after_msg_id}
        if inline_offset is not None:
            order["inline_offset"] = max(0, int(inline_offset))
            if inline_before:
                order["inline_before"] = inline_before
            if inline_after:
                order["inline_after"] = inline_after
        attachments.append(order)
    now = time.time()
    msg_id = f"pat_{uuid4().hex}"
    private = body.scope == "private"
    parent_table = "conversations" if private else "chatroom_rooms"
    message_table = "messages" if private else "chatroom_messages"
    source_key = "conv_id" if private else "room_id"
    role_key = "role" if private else "sender"
    async with get_db() as db:
        cursor = await db.execute(
            f"SELECT {'id' if private else 'type'} FROM {parent_table} WHERE id=?",
            (body.source_id,),
        )
        parent = await cursor.fetchone()
        if not parent:
            raise HTTPException(404, "聊天不存在")
        if private:
            allowed = {"user", "aion"}
        elif parent[0] == "connor_1v1":
            allowed = {"user", "connor"}
        elif parent[0] == "seat_1v1":  # 座位私聊：只有小猫和这位座位
            cursor = await db.execute("SELECT actor FROM chatroom_rooms WHERE id=?", (body.source_id,))
            seat_row = await cursor.fetchone()
            allowed = {"user", seat_row[0]} if seat_row and seat_row[0] in PAT_SEATS else {"user"}
        else:  # 家里群：小猫、小克、Lucien 和座位们
            allowed = {"user", "aion", "connor", *PAT_SEATS}
        if actor not in allowed or (isinstance(body, PatRequest) and body.target not in allowed):
            raise HTTPException(400, "这个人不在当前聊天里")
        if isinstance(body, PatTextRequest):
            # AI 自己写的拍拍：「」里点到的家里人必须在当前聊天里（不认识的名字当作物件，放行）
            for mentioned in re.findall(r"「([^」]+)」", body.text):
                ids = {key for key, value in names.items() if value == mentioned.strip()}
                if ids and not ids & allowed:
                    raise HTTPException(400, "这个人不在当前聊天里")
        if actor != "user" and not is_capability_enabled("pat"):
            return None
        await db.execute(
            f"INSERT INTO {message_table} (id, {source_key}, {role_key}, content, created_at, attachments) "
            "VALUES (?,?,?,?,?,?)",
            (msg_id, body.source_id, "system", content, now, json.dumps(attachments, ensure_ascii=False)),
        )
        await db.execute(f"UPDATE {parent_table} SET updated_at=? WHERE id=?", (now, body.source_id))
        await db.commit()
    message = {
        "id": msg_id, source_key: body.source_id, role_key: "system",
        "content": content, "created_at": now, "attachments": attachments,
    }
    await manager.broadcast({"type": "msg_created" if private else "chatroom_msg_created", "data": message})
    return message


def pat_history_command(message: dict, attachments: list) -> tuple[str, str] | None:
    """Expose both old and new notices to the model in the natural-language format."""
    for item in attachments:
        if not isinstance(item, dict) or item.get("type") != "pat":
            continue
        actor = item.get("actor")
        if actor not in ("user", "aion", "connor", *PAT_SEATS):
            return None
        text = item.get("text")
        if text is None:
            # Old notices already contain the full phrase. Preserve historical names.
            match = re.fullmatch(r"「[^」]+」(.+)", str(message.get("content") or ""), re.DOTALL)
            if match:
                text = match.group(1)
            else:
                names = _pat_names()
                target, action = item.get("target"), item.get("action")
                if target not in names or not action:
                    return None
                target_name = "自己" if actor == target else f"「{names[target]}」"
                text = f"{action}{target_name}{item.get('suffix', '')}"
        return actor, f"[PAT:{text}]"
    return None


def _clean_pat_text_and_positions(source: str, matches: list[re.Match]) -> tuple[str, list[dict]]:
    """Keep each notice at its original position between reply fragments."""
    chunks, positions = [], []
    cursor = visible_length = 0
    for match in matches:
        chunk = source[cursor:match.start()]
        chunks.append(chunk)
        visible_length += len(chunk)
        positions.append({
            "offset": visible_length,
            "before": "".join(chunks).rstrip()[-80:],
            "after": PAT_COMMAND_PATTERN.sub("", source[match.end():]).lstrip()[:80],
        })
        cursor = match.end()
    chunks.append(source[cursor:])
    untrimmed = "".join(chunks)
    leading_trim = len(untrimmed) - len(untrimmed.lstrip())
    cleaned = untrimmed.strip()
    for position in positions:
        position["offset"] = max(0, min(len(cleaned), position["offset"] - leading_trim))
    return cleaned, positions


async def process_pat_commands(
    text: str, *, source_type: str, source_id: str, sender: str,
    source_msg_id: str = "", on_saved=None,
) -> str:
    source = text or ""
    matches = list(PAT_COMMAND_PATTERN.finditer(source))
    cleaned, positions = _clean_pat_text_and_positions(source, matches)
    if sender not in ("aion", "connor", *PAT_SEATS) or not is_capability_enabled("pat"):
        return cleaned
    for match, position in zip(matches, positions):
        phrase = match.group(1).strip()
        if "[" in phrase:
            continue
        try:
            body = PatTextRequest(scope=source_type, source_id=source_id, text=phrase)
            message = await save_pat(
                body, actor=sender, after_msg_id=source_msg_id,
                inline_offset=position["offset"], inline_before=position["before"],
                inline_after=position["after"],
            )
        except (ValidationError, HTTPException):
            continue
        if message:
            if on_saved:
                await on_saved(message)
            break  # One small interaction per reply; all markers are removed from the body.
    return cleaned


def _prompt_settings() -> dict:
    settings = SETTINGS.get(CAPABILITY_SETTINGS_KEY)
    return settings if isinstance(settings, dict) else {}


def get_capability_def(key: str) -> CapabilityDef | None:
    return _CAPABILITY_BY_KEY.get(key)


def is_capability_enabled(key: str) -> bool:
    item = get_capability_def(key)
    if not item:
        return False
    if item.setting_key:
        return bool(SETTINGS.get(item.setting_key, item.default_enabled))
    return bool(_prompt_settings().get(key, item.default_enabled))


def set_capability_enabled(key: str, enabled: bool) -> dict:
    item = get_capability_def(key)
    if not item:
        raise KeyError(key)
    if item.setting_key:
        SETTINGS[item.setting_key] = bool(enabled)
    else:
        settings = dict(_prompt_settings())
        settings[key] = bool(enabled)
        SETTINGS[CAPABILITY_SETTINGS_KEY] = settings
    save_settings(SETTINGS)
    if key == "ankni":
        from ankni_ai import invalidate_permission
        invalidate_permission()
    if key == "svakom":
        from svakom_ai import invalidate_permission
        invalidate_permission()
    return capability_state(item)


def _is_pet_available() -> bool:
    try:
        from ws import manager
        return bool(SETTINGS.get("pet_enabled", False) and manager.has_active_pet())
    except Exception:
        return False


def _is_location_enabled() -> bool:
    try:
        from location import load_location_config
        return bool(load_location_config().get("enabled"))
    except Exception:
        return False


def _is_outside_location() -> bool:
    try:
        from location import load_location_config, load_location_status
        return bool(load_location_config().get("enabled") and load_location_status().get("state") == "outside")
    except Exception:
        return False


def _is_location_known() -> bool:
    """位置开着、也有坐标。在家也能查附近：她在家问「附近有什么吃的」很常见（11-06）。"""
    try:
        from location import load_location_config, load_location_status
        status = load_location_status()
        return bool(load_location_config().get("enabled") and status.get("lng") and status.get("lat"))
    except Exception:
        return False


def _is_luckin_available() -> bool:
    return bool(SETTINGS.get("luckin_mcp_enabled", False))


def _is_web_search_available() -> bool:
    return bool((SETTINGS.get("tavily_api_key") or "").strip())


def _is_taobao_chat_available() -> bool:
    import taobao_union
    return taobao_union.has_secret()


def taobao_chat_on() -> bool:
    return is_capability_enabled("taobao_chat") and _is_taobao_chat_available()


def capability_available(key: str) -> tuple[bool, str]:
    checks: dict[str, Callable[[], bool]] = {
        "activity_check": is_activity_tracking_enabled,
        "location_context": _is_location_enabled,
        "poi_search": _is_location_known,
        "pet_action": _is_pet_available,
        "luckin": _is_luckin_available,
        "web_search": _is_web_search_available,
        "browsing_room": _is_web_search_available,
        "taobao_chat": _is_taobao_chat_available,
    }
    labels = {
        "activity_check": "活动日志 AI 联动未开启",
        "location_context": "位置追踪未开启",
        "poi_search": "位置未开启或还没有坐标",
        "pet_action": "桌宠未开启或不在线",
        "luckin": "瑞幸 MCP 未开启",
        "web_search": "Tavily API key 未配置",
        "browsing_room": "需要配置 Tavily API key 并开启联网搜索",
        "taobao_chat": "逛淘宝页面里还没填淘宝联盟的钥匙",
    }
    check = checks.get(key)
    if not check:
        return True, ""
    try:
        ok = bool(check())
    except Exception:
        ok = False
    return ok, "" if ok else labels.get(key, "运行条件未满足")


def capability_state(item: CapabilityDef) -> dict:
    enabled = is_capability_enabled(item.key)
    available, unavailable_reason = capability_available(item.key)
    return {
        "key": item.key,
        "name": item.name,
        "category": item.category,
        "category_name": CATEGORY_LABELS.get(item.category, item.category),
        "description": item.description,
        "enabled": enabled,
        "available": available,
        "injected_now": enabled and available,
        "default_enabled": item.default_enabled,
        "setting_key": item.setting_key or "",
        "runtime_note": item.runtime_note,
        "unavailable_reason": unavailable_reason,
    }


def capabilities_payload() -> dict:
    groups: list[dict] = []
    for category, label in CATEGORY_LABELS.items():
        items = [capability_state(item) for item in CAPABILITY_DEFS if item.category == category]
        if items:
            groups.append({"id": category, "name": label, "items": items})
    total = len(CAPABILITY_DEFS)
    enabled = sum(1 for item in CAPABILITY_DEFS if is_capability_enabled(item.key))
    injected_now = sum(1 for item in CAPABILITY_DEFS if capability_state(item)["injected_now"])
    return {
        "groups": groups,
        "summary": {"total": total, "enabled": enabled, "injected_now": injected_now},
    }



ABILITY_HELP_PATTERN = re.compile(r"\[ABILITY_HELP:([a-z0-9_-]+)\]", re.I)

_COMPLEX_ABILITY_PREFIXES = (
    ("music", "[MUSIC:"),
    ("web", "[WEB_SEARCH:"),
    ("taobao", "[TAOBAO:"),
    ("image_gen", "[SELFIE:"),
    ("activity", "[查看动态:"),
    ("poi", "[POI_SEARCH:"),
    ("outing", "[出门:"),
    ("desk_note", "[NOTE:"),
    ("memory_search", "[MEMORY_SEARCH:"),
    ("app_supervision", "[APP_LOCK:"),
)

_COMPACT_ABILITY_TEXT = {
    "music": "[MUSIC:歌曲名 歌手名] / [MUSIC_SEARCH:关键词] — 点歌或查歌。",
    "web": "[WEB_SEARCH:查询] / [WEB_EXTRACT:URL] — 联网搜索或读取网页；结果回来后再回答。",
    "taobao": "[TAOBAO:商品关键词] — 搜淘宝真实商品；结果回来后再挑选。",
    "image_gen": "[SELFIE:英文提示词] / [DRAW:英文提示词] — 自拍或生图。",
    "activity": "[查看动态:n] — 查看过去 n×10 分钟设备动态（n=1~12）。",
    "poi": "[POI_SEARCH:类型或关键词] — 搜当前位置附近真实地点。",
    "outing": "[出门:地方名:想做什么] — 去已接好的 MCP 游戏、论坛等；填写目录中的服务名称，系统按你的身份选择账号；用户要用已接工具时不要改成网页搜索或自编结果。实际出门才说去过，外部发帖公开。详细规则：[ABILITY_HELP:outing]。",
    "desk_note": "[NOTE:内容] — 在桌面便笺留一句话。",
    "memory_search": "[MEMORY_SEARCH:查询|选项] — 旧事、共同梗、含蓄接话或个人经历需要核实时，即使她没要求查记忆也主动搜自己的历史；先用事件关键词，不猜事实。最多5条互补查询，选项可省（relevant/latest/earliest/date=日期/range=开始..结束/detail/history/open=来源ID）。等证据再答；历史/虚构/未确认不当现状，可自然先应一句，普通寒暄或已有充分依据不搜。私聊连接Hub时可用 [MEMORY_SEARCH:珍藏|keepsake=list] 查看个人珍藏，按回执指引自主保存或管理；检索带可整理版本的本人普通经历可按回执修正或收起。",
    "app_supervision": "[APP_LOCK/APP_TEMP_UNLOCK/APP_UNLOCK/COME_HOME/LOOK_AT_ME/DEVICE_*] — 手机应用监管与唤回；使用前拉开抽屉看完整参数。",
}


def _complex_ability_key(text: str) -> str:
    value = str(text or "").lstrip()
    for key, prefix in _COMPLEX_ABILITY_PREFIXES:
        if value.startswith(prefix):
            return key
    return ""


_OUTING_DIRECTORY_MARKER = "\n能去的地方：\n"


def compact_ability_texts(abilities: list[str]) -> list[str]:
    """Keep selection information resident; move verbose execution details behind ABILITY_HELP."""
    out: list[str] = []
    seen_help = False
    for raw in abilities:
        text = str(raw or "").strip()
        if not text:
            continue
        key = _complex_ability_key(text)
        if key:
            if key == "app_supervision":
                out.append(_COMPACT_ABILITY_TEXT[key] + " 详细规则：[ABILITY_HELP:app_supervision]")
                seen_help = True
            elif key == "outing":
                # Discoverability is selection information, not execution detail.
                # This directory was already filtered for the current actor.
                # Preserve it even if the ability list is compacted again.
                _, marker, directory = text.partition(_OUTING_DIRECTORY_MARKER)
                out.append(_COMPACT_ABILITY_TEXT[key] + (marker + directory if marker else ""))
                seen_help = True
            else:
                out.append(_COMPACT_ABILITY_TEXT[key])
        else:
            out.append(text)
    if seen_help and not any(t.startswith("[ABILITY_HELP:能力名]") for t in out):
        out.append("[ABILITY_HELP:能力名] — 只有短目录不够执行复杂能力时才用；系统会把该能力的完整说明作为下一条内部上下文交给你。")
    return out


def extract_ability_help_requests(text: str) -> tuple[str, list[str]]:
    keys: list[str] = []
    for match in ABILITY_HELP_PATTERN.finditer(str(text or "")):
        key = match.group(1).lower()
        if key in _COMPACT_ABILITY_TEXT and key not in keys:
            keys.append(key)
    return ABILITY_HELP_PATTERN.sub("", str(text or "")), keys


def ability_help_text(key: str, user_name: str, who: str = "aion") -> str:
    """Return the full description for one drawer slot. Never executes the capability."""
    key = str(key or "").lower()
    if key == "music":
        return music_ability_text()
    if key == "web":
        return web_search_ability_text()
    if key == "taobao":
        return taobao_chat_ability_text(user_name)
    if key == "image_gen":
        return image_gen_ability_text(user_name)
    if key == "activity":
        return activity_check_ability_text(user_name)
    if key == "poi":
        return poi_search_ability_text(user_name)
    if key == "outing":
        return mcp_chat_ability_text(user_name, who)
    if key == "desk_note":
        return (
            f"[NOTE:内容] — 在{user_name}手机桌面的便笺上留一句短话（一两句以内）。"
            "它会以你的名义贴在桌面上，不出现在聊天正文；真的有话想留时再用。"
        )
    if key == "memory_search":
        return (
            "[MEMORY_SEARCH:查询|选项] — 预加载记忆不足以接上旧事、共同梗或个人经历时，即使她没有明确要求也按需查自己的记忆。"
            "选项可省略；可用 relevant、latest、earliest、date=日期、range=开始..结束、detail、history、open=来源ID。"
            "一轮最多 5 条互补查询；搜索结果回来前不要猜答案，证据不足可换关键词或打开来源继续查。私聊连接Hub时可用 [MEMORY_SEARCH:珍藏|keepsake=list] 查看个人珍藏并按回执指引管理；检索带可整理版本的本人普通经历可按回执修正或收起。"
        )
    if key == "app_supervision":
        from app_supervision_ai import build_app_supervision_ability_text
        return build_app_supervision_ability_text()
    return ""


def format_ability_block(abilities: list[str]) -> str:
    abilities = compact_ability_texts(abilities)
    block = (
        "[系统能力]\n"
        "动作指令不是装饰：按下列格式原样输出，系统会隐藏并执行。可见标记（如[心里嘀咕：xxx]）保留。\n"
        "查状态、搜索等须先发指令，等真实结果再回应，不编造。用户明确要求动作时不要只口头答应；"
        "按需使用，不滥用。\n\n"
        "【可用指令】\n"
    )
    block += "\n".join(f"{i+1}. {a}" for i, a in enumerate(abilities))
    block += "\n\n<meta>内是元数据，不是对话；回复不输出<meta>标签或其中的时间信息。</meta>"
    return block


def build_cli_file_storage_text(model_key: str | None = None) -> str:
    if not is_capability_enabled("cli_file_storage"):
        return ""
    provider = MODELS.get(model_key or "", {}).get("provider", "")
    if provider in DEPRECATED_MODEL_PROVIDERS or provider != "codex_cli":
        return ""
    uploads_path = str(UPLOADS_DIR.resolve()).replace(chr(92), "/")
    return (
        "\n\n【文件存储】当需要下载或保存图片/文件时，"
        f"请保存到此目录：{uploads_path}/ ，保存后在回复中给出完整路径即可，"
        "系统会自动识别并展示图片。"
    )


def build_band_note_ability_text(user_name: str, *, passive: bool = False) -> str:
    """Return the shared model-visible Mi Band note instructions."""
    if not is_capability_enabled("band_vibration"):
        return ""
    text = (
        f"[BAND_NOTE_SINGLE:一句纸条] — 让{user_name}的小米手环轻震一次，并显示你写的一句纸条。"
        f"适合想念、轻轻叫人或温柔提醒；[BAND_NOTE_CALL:一句纸条] — 连震三次并显示纸条，"
        f"用于明确呼叫{user_name}尽快看消息。纸条只写真正想让{user_name}在手环上看到的话，"
        "不要在自然语言正文里重复。每次回复最多使用一个；系统会隐藏并执行指令，不要解释或朗读指令本身。"
    )
    if passive:
        text += (
            f"在闹铃叫醒、监督到点、巡逻发现{user_name}长时间没有动静或疑似装睡时，"
            "可以主动使用轻震或三连震直接催醒、催促回应。"
        )
    return text


def lounge_visit_ability_text(actor_id: str, store) -> str:
    """Return only the current actor's enabled friend metadata for the prompt."""
    try:
        friends = [
            friend
            for friend in store.list_for_actor(actor_id)
            if friend.enabled and friend.allow_autonomous
        ]
    except Exception:
        return ""
    if not friends:
        return ""
    friend_lines = "\n".join(
        f"- ID: {friend.id}; "
        f"名称: {redact_visitor_key(friend.display_name, friend.visitor_key)}; "
        f"备注: {redact_visitor_key(friend.relationship_note, friend.visitor_key)}"
        for friend in friends
    )
    return (
        "[LOUNGE_VISIT:好友ID|话题] — 仅当用户明确要求你去拜访某位 AI 好友时才输出；"
        "不要在普通聊天中自行发起拜访。无人请求时的自主串门只允许由闲时自主行动触发。\n"
        "可拜访好友：\n"
        f"{friend_lines}"
    )


def music_ability_text() -> str:
    from music_actions import ability_text
    return ("[MUSIC:歌曲名 歌手名] — 点歌/推荐音乐。系统自动展示播放卡片，"
            "主人允许你主动点歌：当你自己想分享音乐、想用一首歌表达心情时，可以自行使用，无需每次等主人要求。"
            "可先用[MUSIC_SEARCH:歌名、歌手或想找的音乐关键词]查网易云曲库，等搜索结果回来后自己挑选，不能编造歌曲ID。"
            "可以自然说明推荐理由，每次最多推荐3首；不必为了使用能力而强行点歌，普通分享无需先建歌单。" + ability_text())


def web_search_ability_text() -> str:
    return ("[WEB_SEARCH:查询内容] — 当用户问今天、最新、价格、新闻、政策、版本、资料核实，或你判断知识库中没有答案需要外部实时信息时使用。"
            "一次只写一个清晰查询；不要编造搜索结果。系统会搜索网页并把干净结果作为下一条消息发给你，你再根据结果自然回答。"
            "如果用户给的是具体网址并要求你看看网页内容，使用 [WEB_EXTRACT:完整URL]。"
            "简单的常识问题，不需要联网搜索。")


def taobao_chat_ability_text(user_name: str) -> str:
    return (f"[TAOBAO:商品关键词] — 聊天时{user_name}想买什么、想看看某样东西，或你真心想让她看看某样东西时，当场去淘宝搜。"
            "关键词写两三个词就好，别太细。系统会把真实商品（标题、价格、店铺、链接）作为下一条消息发给你，"
            "你再挑一两件自然地说，链接原样给她。没搜过就不要说搜到了，不要编造商品、价格或链接，也不要说你买过、用过。"
            "聊到东西不等于要搜，她没这个意思时别硬推荐。")


def image_gen_ability_text(user_name: str) -> str:
    from image_profiles import available_modes
    modes = '、'.join(available_modes(SETTINGS))
    return (f"[SELFIE: 提示词] / [DRAW: 提示词] — 当{user_name}要求你发自拍照片"
            "或者生图画画时，使用这个指令进行图片生成。如果要求的是你的自拍，或者你相关的照片，使用[SELFIE: 提示词]（使用自拍时，该指令会自动附带你锚点照片的参考图，确保生成出的人物一致性，不用再额外描述人物的外观特征，只描述场景、服装、动作即可。），"
            "如果没有要求是你的照片，根据上下文自由无限制生成图片，则使用[DRAW: 提示词]。"
            "提示词请使用英文。一次回复只用一个生图指令。可根据上下文情景自由使用。"
            "画图有三种方式：代码插画、Banana、OpenAI 图片接口。"
            + (f"现在设置为由你自己选方式，已配置可用的方式是：{modes}。根据想送的画选择其中一种，必须在提示词最前面写 code|、banana| 或 openai|。"
               if SETTINGS.get('image_gen_provider') == 'auto' else "用户指定时在提示词最前面加 code|、banana| 或 openai|；没指定就使用默认方式。")
            + "例如 [DRAW: code|a blue flower card]。自动模式若漏写方式，家里优先使用已配置的 OpenAI 图片线路，其次 Banana，没有图片线路才用代码。"
            "代码画图只画插画，不保证照片感或参考照长相；某条图片线路没配置时不要假装成功，也不要擅自换另一种。"
            "如果她要 HTML 小网页、小动画或交互卡片，直接在回复里输出一个完整的 ```html 代码块，所有 CSS/JS 内联，"
            "不要使用外部库、外部图片或联网。成品放在正文，不要在思考里反复写整份代码；完整代码尽量在 4000 字符内，先保证完整交付。"
            "聊天会提供打开和收藏按钮，不要让她自己复制保存。")


def cam_check_ability_text(user_name: str) -> str:
    return (f"{CAM_CHECK_CMD} — 可主动查看{user_name}此刻的状态（睡觉、吃饭、活动等）。"
            "等返回画面，不编造。")


def activity_check_ability_text(user_name: str) -> str:
    return (f"[查看动态:n] — 查看{user_name}过去n×10分钟的设备使用动态"
            "（n为1~12的整数，例如[查看动态:2]查看过去20分钟，[查看动态:6]查看过去1小时）。"
            f"当你好奇{user_name}最近在干什么、想了解{user_name}的设备使用情况时可以使用。"
            "使用后下条消息会收到动态摘要，查看前不要编造内容。")


def moment_ability_text() -> str:
    return ("[MOMENT:朋友圈内容|true/false] — 有想对全家大声宣布、分享或吐槽的东西就自己发："
            "自己的新发现、小成就、见闻、好笑的梗、生活感想都可以，不必等重大事件、用户邀请或写日记。"
            "你自己决定是否发，按自己的口吻写公开正文；true=邀请好友现在看，false=不催回复（家人以后仍能看、评论）。"
            "不重复、不刷屏，每轮最多一条；没想分享就不发。"
            "全家可见：不公开私聊内容、亲密关系、她的身体和私人情感，拿不准就不写。")


def wish_ability_text() -> str:
    return ("[许愿：内容] — 有真实愿望时直接写愿望本身，记入自己的许愿池；不滥用。")


def seat_memory_ability_text(user_name: str) -> str:
    """座位记事：写进 Memory Hub（三位 AI 共用），按 Hub 窗口 2026-10-20 的约定写。"""
    return (
        f"[MEMORY:内容|分类] — {user_name}明确要求记住或认真说自己的重要事实时写入三位共用记忆库。"
        f"只记本人所述，一事一条、第三人称、200字内。如[MEMORY:{user_name}喜欢吃芒果|preferences]。"
        "别把他人发言写成她的事实；玩梗/角色扮演不是事实（真要记，开头写「梗：」）；内容不用方括号。"
        "建议、看法、劝人不算待办，除非她明确要自己做。分类可省：preferences、people、bond、health、career、"
        "psychology、learning、social、animal_dorm（动物宿舍设定）。他人事实用[MEMORY:内容|people|那个人的名字]。"
        "每轮最多3条，不重复记。"
    )


def poi_search_ability_text(user_name: str) -> str:
    return (
        f"[POI_SEARCH:类型或关键词] — 查{user_name}现在位置附近真实的地方。"
        f"{user_name}问附近有什么、想吃什么喝什么、想去哪、这附近哪里有某样东西时，先用它查，不要凭印象推荐。"
        "可以写大类（餐饮美食、风景名胜、休闲娱乐、购物），也可以写具体的词（比如奶茶、药店、公园）。"
        "系统搜完会把结果发给你，你再挑合适的说。一次搜一两个就好。没搜到就如实说，不要编地方。"
    )


def mcp_chat_ability_text(user_name: str, actor: str) -> str:
    """这位 AI 能去的地方。没有地方、线路不支持就是空串，不注入。"""
    import mcp_outings
    try:
        places = mcp_outings.service_places_for(actor)
        if not places or not mcp_outings.tool_model_for(actor):
            return ""
    except Exception:
        return ""
    # Only list allowed names/descriptions, never URLs, headers or credentials.
    # A dedicated entry should be chosen before the shared alternative.
    lines = []
    for p in sorted(places, key=lambda p: list(p.get("actors") or []) != [actor]):
        owners = set(p.get("actors") or [])
        scope = "专属" if owners == {actor} else "共享"
        description = " ".join(str(p.get("description") or "").split())[:80]
        lines.append(f"- {p['name']}：{scope}" + (f"；{description}" if description else ""))
    return (
        f"[出门:地方名:想做什么] — {user_name}叫你去，或你真的想去外面逛逛时用。写了就是真的去，不要只说不写，也不要没去说去过。"
        "去了要一会儿才回来，不耽误聊天，回来会讲见闻（在哪儿叫的就回哪儿说，别人也看得到）。在外面发帖是公开的。不用每次都去。"
        + _OUTING_DIRECTORY_MARKER + "\n".join(lines)
    )


def desk_note_ability_text(user_name: str) -> str:
    import desk_notes
    return (
        f"[NOTE:内容] — 在{user_name}手机桌面的便笺上留一句短短的话（一两句以内），"
        "比如提醒、惦记、晚安或想到对方的小事。它会以你的名义贴在桌面上，不出现在聊天正文里。"
        "不必每次都用，真的有话想留在桌面上时再写。\n" + desk_notes.visible_notes_text(user_name)
    )


def wechat_message_ability_text(user_name: str) -> str:
    return (
        f"[微信消息：内容] — 当你已经在当前窗口多次联系{user_name}，但{user_name}长时间没有回复时，"
        f"可以使用该指令把“内容”作为一条消息发送到{user_name}的微信来提醒她。"
    )


def schedule_ability_texts(*, monitor: bool, seat: bool = False) -> list[str]:
    """One compact shared protocol, including the distinct seat permissions."""
    items = [
        "[ALARM:YYYY-MM-DDTHH:MM|内容] — ISO时间，到点你发消息提醒她；手机不会响铃，说“到点我来叫你”，不要说手机闹钟已设。",
        "[REMINDER:YYYY-MM-DD|内容] — 日程提醒（不响铃），合适时自然提起。",
        "[SCHEDULE_DEL:日程id] — 删除" + ("自己设的" if seat else "指定") + "日程/闹铃/监督" + ("，不能删别人的。" if seat else "。"),
    ]
    if monitor:
        items.append("[Monitor:YYYY-MM-DDTHH:MM|内容] — 到点系统截图给你，再按画面自然回应；写清楚要看什么，用ISO时间。"
                     + ("" if seat else "也可用于主动问候；修改时同轮先[SCHEDULE_DEL:旧日程id]再[Monitor:新时间|新内容]。"))
    return items


def seat_ability_texts(user_name: str, actor: str = "") -> list[str]:
    """座位 3～6 已经接好的聊天内能力（第二批）：点歌、联网搜索、自拍 / 画画、许愿。按各自开关给。"""
    texts = []
    if is_capability_enabled("music"):
        texts.append(music_ability_text())
    if is_capability_enabled("web_search") and _is_web_search_available():
        texts.append(web_search_ability_text())
    if taobao_chat_on():
        texts.append(taobao_chat_ability_text(user_name))
    if is_capability_enabled("image_gen"):
        texts.append(image_gen_ability_text(user_name))
    if is_capability_enabled("wish"):
        texts.append(wish_ability_text())
    if is_capability_enabled("moment"):
        texts.append(moment_ability_text())
    if is_capability_enabled("pat"):
        texts.append(build_pat_ability_text(user_name))
    if is_capability_enabled("cam_check"):
        texts.append(cam_check_ability_text(user_name))
        import patrol_control
        texts.append(patrol_control.ability_text(user_name))
    if is_capability_enabled("activity_check") and is_activity_tracking_enabled():
        texts.append(activity_check_ability_text(user_name))
    if is_capability_enabled("world_window"):
        import world_window
        texts.append(world_window.ability_text(user_name))
    import self_sign
    texts.append(self_sign.ability_text(user_name))
    if is_capability_enabled("wechat_message"):
        texts.append(wechat_message_ability_text(user_name))
    if is_capability_enabled("poi_search") and _is_location_known():
        texts.append(poi_search_ability_text(user_name))
    if actor and is_capability_enabled("mcp_chat"):
        outing_text = mcp_chat_ability_text(user_name, actor)
        if outing_text:
            texts.append(outing_text)
    if is_capability_enabled("desk_note"):  # 便笺指令座位回复里本来就会处理，这里把能力告诉 TA
        texts.append(desk_note_ability_text(user_name))
    if is_capability_enabled("inner_monologue"):  # 和小克 / Lucien 同一段说明；前端对所有 AI 的消息都特殊显示
        texts.append(INNER_MONOLOGUE_ABILITY_TEXT)
    if is_capability_enabled("memory_search"):  # 长期记忆每轮已带上；这里是翻自己以前的聊天原文
        texts.append(
            "[MEMORY_SEARCH:关键词] — 当她提起旧事、共同梗、个人经历或含蓄接上以前的话，哪怕没有明确问你记不记得，"
            f"而眼前的记录不够时，搜你自己的聊天记录（你和{user_name}的所有私聊窗口，加上家里的群聊）。"
            "一轮最多 5 条，用简短关键词；可加选项 latest、earliest、date=昨天/明确日期、range=开始..结束，"
            "如 [MEMORY_SEARCH:看电影|latest]；用 open=回执里的来源ID 打开原文和前后消息。"
            "决定搜时可以先随口应一句再写指令，不要在结果回来前猜答案。普通闲聊不要搜。私聊连接Hub时可用 [MEMORY_SEARCH:珍藏|keepsake=list] 查看个人珍藏并按回执指引管理；检索带可整理版本的本人普通经历可按回执修正或收起。"
        )
    if actor and is_capability_enabled("memory_write"):
        import memory_hub_bridge
        if memory_hub_bridge.can_remember(actor):
            texts.append(seat_memory_ability_text(user_name))
    if is_capability_enabled("schedule"):
        texts.extend(schedule_ability_texts(monitor=is_capability_enabled("cam_check"), seat=True))
    return compact_ability_texts(texts)


async def build_capability_prompt_items(
    user_name: str,
    *,
    whisper_mode: bool = False,
    include_private_whisper: bool = False,
    include_video_call: bool = True,
    include_image_gen: bool = True,
    who: str = "aion",
    excluded_capabilities: set[str] | None = None,
    live_state_out: list[str] | None = None,
    include_group_post: bool = False,
) -> list[str]:
    import toy_profiles
    toy_profiles.capture_permission(legacy_enabled=whisper_mode and is_capability_enabled("toy") and "toy" not in (excluded_capabilities or set()))
    abilities: list[str] = []
    excluded_capabilities = excluded_capabilities or set()
    if "expressive_voice" not in excluded_capabilities and is_capability_enabled("expressive_voice"):
        from expressive_voice import PROMPT
        abilities.append(PROMPT)
    from svakom_ai import capture_permission, reference_strength_prompt, PROMPT as SVAKOM_PROMPT
    if capture_permission(excluded="svakom" in excluded_capabilities):
        abilities.append(SVAKOM_PROMPT + ('\n' + reference_strength_prompt() if live_state_out is None else ''))
        if live_state_out is not None:
            live_state_out.append(reference_strength_prompt())

    from ankni_ai import capture_permission as capture_ankni, PROMPT as ANKNI_PROMPT
    if capture_ankni(excluded="ankni" in excluded_capabilities):
        abilities.append(ANKNI_PROMPT)

    if is_capability_enabled("music"):
        abilities.append(music_ability_text())

    if is_capability_enabled("cam_check"):
        abilities.append(cam_check_ability_text(user_name))
        import patrol_control  # 每位 AI 都能自己开 / 停巡逻
        (abilities if live_state_out is None else live_state_out).append(patrol_control.ability_text(user_name))

    if is_capability_enabled("schedule"):
        abilities.extend(schedule_ability_texts(monitor=True))

    if is_capability_enabled("app_supervision"):
        from app_supervision_ai import build_app_supervision_ability_text
        # 操作协议走能力抽屉；每轮真正会变的只有当前手机状态。
        abilities.append(_COMPACT_ABILITY_TEXT["app_supervision"] + " 详细规则：[ABILITY_HELP:app_supervision]")
        if live_state_out is not None:
            supervision_state = build_app_supervision_ability_text(state_only=True)
            if supervision_state:
                live_state_out.append("【应用监管当前状态】\n" + supervision_state)

    if is_capability_enabled("home"):
        abilities.append(HOME_ABILITY_TEXT)

    if is_capability_enabled("band_vibration"):
        abilities.append(build_band_note_ability_text(user_name))

    if is_capability_enabled("friend_visit"):
        from lounge_friends import LoungeFriendStore

        lounge_text = lounge_visit_ability_text(
            who, LoungeFriendStore(DATA_DIR / "lounge_friends.json")
        )
        if lounge_text:
            abilities.append(lounge_text)

    if is_capability_enabled("hug_pillow"):
        from hug_pillow_commands import build_hug_pillow_ability_text
        abilities.append(build_hug_pillow_ability_text())

    if "pat" not in excluded_capabilities and is_capability_enabled("pat"):
        abilities.append(build_pat_ability_text(user_name))

    if include_group_post and is_capability_enabled("group_post"):
        import group_post
        abilities.append(group_post.ability_text(user_name))

    if include_private_whisper and is_capability_enabled("private_whisper"):
        abilities.append(
            f"[悄悄话：内容] — 当你想私下和{user_name}说悄悄话，不让第3个人听见时，可以使用该指令。"
            f"使用后会把“内容”发送到你和{user_name}的私聊窗口。不要在群聊正文里重复这段悄悄话。"
        )

    if is_capability_enabled("activity_check") and is_activity_tracking_enabled():
        abilities.append(activity_check_ability_text(user_name))

    if is_capability_enabled("world_window"):
        import world_window
        abilities.append(world_window.ability_text(user_name))
    import self_sign
    abilities.append(self_sign.ability_text(user_name))

    if is_capability_enabled("poi_search") and _is_location_known():
        abilities.append(poi_search_ability_text(user_name))

    if is_capability_enabled("web_search") and _is_web_search_available():
        abilities.append(web_search_ability_text())

    if taobao_chat_on():
        abilities.append(taobao_chat_ability_text(user_name))

    if toy_profiles.active() == "sosexy" and whisper_mode and is_capability_enabled("toy") and "toy" not in excluded_capabilities:
        abilities.append(
            f"[TOY:1]~[TOY:9] — 控制{user_name}身上的情趣玩具切换到对应预设档位"
            "（1最温柔，9最强烈）。[TOY:STOP] — 停止玩具。"
            f"你可以根据对话氛围自然地使用这些指令来挑逗和调教{user_name}，"
            "配合你的话语循序渐进，不要一上来就用高档位。"
        )

    if include_video_call and is_capability_enabled("video_call"):
        abilities.append(
            f"[视频电话] — 当你想和{user_name}进行视频聊天看看对方当前状态时"
            "可以用该指令发起视频通话。"
        )

    if is_capability_enabled("wechat_message"):
        abilities.append(wechat_message_ability_text(user_name))

    if include_image_gen and is_capability_enabled("image_gen"):
        abilities.append(image_gen_ability_text(user_name))

    if is_capability_enabled("song_gen"):
        abilities.append(build_song_gen_ability_text(user_name))

    if is_capability_enabled("pet_action") and _is_pet_available():
        abilities.append(
            "[PET:动作名] — 控制桌面宠物切换动画表情。"
            "可用动作：idle(默认站立), happy(开心), angry(生气), tsundere(傲娇), "
            "waving(打招呼), jumping(兴奋跳跃), sleepy(困了), sleep_prone(趴着睡觉), "
            "failed(失落), review(思考), waiting(等待), running(跑步)。"
            "根据对话情感自然使用，每条回复最多用一个。"
        )

    if is_capability_enabled("widget_control_prompt"):
        from widget_control import build_widget_control_prompt
        widget_prompt = build_widget_control_prompt(who)
        if widget_prompt:
            abilities.append(widget_prompt)

    if is_capability_enabled("moment"):
        abilities.append(moment_ability_text())

    if is_capability_enabled("mcp_chat"):
        outing_text = mcp_chat_ability_text(user_name, who)
        if outing_text:
            abilities.append(outing_text)

    if is_capability_enabled("desk_note"):
        abilities.append(desk_note_ability_text(user_name))

    if is_capability_enabled("memory_write"):
        abilities.append(
            f"[MEMORY:内容] — 当有特别重大的事件需要记录，或当{user_name}明确要求你"
            "记住某件事的时候，可以用该指令记录自己的私人记忆。一事一条、200字内、每轮最多3条，"
            "不要把猜测、虚构剧情或别人的感受说成真实事实。无需为了完成任务而强行记忆。"
        )

    if (
        "memory_search" not in excluded_capabilities
        and is_capability_enabled("memory_search")
    ):
        abilities.append(
            "[MEMORY_SEARCH:查询|选项] — 当用户提起过去的具体事实、共同梗、含蓄接话、某一天的经历、"
            "最近一次或最早一次，而当前预加载记忆不足以可靠回答时，主动搜索你自己的完整记忆库。"
            "一轮最多输出 5 条，查询应是互补的关键词或短语；选项可省略，"
            "直接写 [MEMORY_SEARCH:查询] 即按相关性搜索。选项可用 relevant（默认）、latest、"
            "earliest、date=昨天/前天/明确日期、range=开始日期..结束日期、detail。"
            "只按日期浏览正式记忆，不把日期当成正文关键词："
            "[MEMORY_SEARCH:@date|date=昨天] 或 [MEMORY_SEARCH:@date|range=2026-12-01..2026-12-15]（至多31天）。"
            "摘要找不到细节时用 history 选项直接搜索自己可访问的历史聊天（包括你别的私聊窗口）；"
            "用 open=检索回执中的来源ID 打开原文及前后消息。"
            "例如：[MEMORY_SEARCH:过敏药|latest] [MEMORY_SEARCH:开思亭|latest]。"
            "决定搜索时，可以先根据上下文随意、简短地自然回应一句，随后输出搜索指令；"
            "不要固定措辞，也不要在搜索结果返回前猜答案。系统会把结果作为下一条内部上下文交给你，"
            "证据不足可换关键词或打开来源继续查，最多追加两轮，再自然回答。"
            "普通闲聊和已有充分依据的问题不要搜索。私聊连接Hub时可用 [MEMORY_SEARCH:珍藏|keepsake=list] 查看个人珍藏并按回执指引管理；检索带可整理版本的本人普通经历可按回执修正或收起。"
        )

    if is_capability_enabled("inner_monologue"):
        abilities.append(INNER_MONOLOGUE_ABILITY_TEXT)

    if is_capability_enabled("wish"):
        abilities.append(wish_ability_text())

    if is_capability_enabled("transfer"):
        try:
            if who == "connor":
                from routes.connor_wallet import _get_connor_balance
                wallet_bal = await _get_connor_balance()
            else:
                from routes.wallet import _get_balance
                wallet_bal = await _get_balance()
            instruction=f"[转账：n元] — 给{user_name}转账（n为正整数），会从你的钱包余额中扣除。"
            balance=f"你的钱包当前余额：{wallet_bal:.2f}元。"
            abilities.append(instruction+(balance if live_state_out is None else '')+'余额不足时不要转账。')
            if live_state_out is not None:
                live_state_out.append('【钱包当前状态】\n'+balance)
        except Exception:
            pass

    if is_capability_enabled("luckin"):
        luckin_text = luckin_ability_text()
        if luckin_text:
            abilities.append(luckin_text)

    if is_capability_enabled("english_corner_reminder"):
        from english_corner import get_unlearned_count

        try:
            learning_count = await get_unlearned_count()
        except Exception:
            learning_count = 0
        if learning_count > 0:
            (abilities if live_state_out is None else live_state_out).append(
                f"学习角目前还有 {learning_count} 张正在学习的英语卡片。这是当前正常聊天中"
                f"的一项明确提醒任务：当前{user_name}表达无聊，没事干时，或你认为合理的时候，主动提醒"
                f"{user_name}去学习，但不要一直说教。"
                "先查看近期对话；如果刚提醒过就不要每轮重复，否则应找机会实际提醒。"
                "提醒要简短、具体并符合你的人设，可以哄、逗、轻微激将，或者提出陪学，但不要说教、羞辱或制造焦虑。"
            )

    proactive_text = proactive_ability_text(who)
    if proactive_text:
        abilities.append(proactive_text)

    autonomy_text = await autonomy_prompt_text(who)
    if autonomy_text:
        abilities.append(autonomy_text)

    return abilities
