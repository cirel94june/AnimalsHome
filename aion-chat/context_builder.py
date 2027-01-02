"""
共享上下文构建模块：为 Aion / Connor 构建完整的系统能力、记忆、时间感知注入。
被 routes/chat.py（私聊）和 chatroom.py（群聊）共同使用。
"""

from clock_text import now_text
from reply_timing import timed
import json, re, time, asyncio
from datetime import datetime
from difflib import SequenceMatcher

import aiosqlite

from config import LIVE_STATE_HEADING, load_worldbook
from database import get_db
from taobao_context import trip_card, load_trip_products, render_trip_context
from schedule import get_active_schedules, build_schedule_prompt
from luckin import LUCKIN_CMD_PATTERN
from song_gen import SONG_CMD_PATTERN
from wechat_bridge import WECHAT_MESSAGE_PATTERN
from mcp_policy import OUTING_CMD_PATTERN, WORLD_LOOK_CMD_PATTERN
from web_search import WEB_EXTRACT_CMD_PATTERN, WEB_SEARCH_CMD_PATTERN
from capabilities import (
    build_capability_prompt_items,
    build_cli_file_storage_text,
    format_ability_block,
    is_capability_enabled,
)
from app_supervision_ai import APP_COMMAND_PATTERN
from capabilities import PAT_COMMAND_PATTERN, pat_history_command
from activity import get_device_context_for_prompt
from memory import (
    instant_digest, recall_memories, build_surfacing_memories,
    fetch_source_details, format_recalled_memories_for_prompt,
)

# ── 工具指令正则（供调用方做后处理用，集中定义） ──
MUSIC_CMD_PATTERN = re.compile(r'\[MUSIC:([^\]]+)\]')
MOMENT_CMD_PATTERN = re.compile(r'\[MOMENT:(.+?)(?:\|(true|false))?\]')
MEMORY_CMD_PATTERN = re.compile(
    r'\[\s*M[\u200b\u200c\u200d\ufeff]*E[\u200b\u200c\u200d\ufeff]*M[\u200b\u200c\u200d\ufeff]*O[\u200b\u200c\u200d\ufeff]*R[\u200b\u200c\u200d\ufeff]*Y\s*[：:]\s*([^\]]+)\]',
    re.IGNORECASE,
)
WISH_CMD_PATTERN = re.compile(r'\[\s*许愿\s*[：:]\s*([^\]]+)\]')
ACTIVITY_CHECK_PATTERN = re.compile(r'\[查看动态:(\d+)\]')
SELFIE_CMD_PATTERN = re.compile(r'\[SELFIE:\s*([^\]]+)\]')
DRAW_CMD_PATTERN = re.compile(r'\[DRAW:\s*([^\]]+)\]')
POI_SEARCH_PATTERN = re.compile(r'\[POI_SEARCH\s*[:：]\s*([^\]]+)\]', re.IGNORECASE)
TOY_CMD_PATTERN = re.compile(r'\[TOY:(\d|STOP)\]')
from svakom_ai import DISPLAY_PATTERN as SVAKOM_CMD_PATTERN
from ankni_ai import DISPLAY_PATTERN as ANKNI_CMD_PATTERN
PET_CMD_PATTERN = re.compile(r'\[PET:([a-z_\-]+)\]', re.IGNORECASE)
HOME_CMD_PATTERN = re.compile(r'\[HOME:([^\]]+)\]', re.IGNORECASE)
BAND_VIBRATE_CMD_PATTERN = re.compile(r'\[BAND_VIBRATE:(single|call)\]', re.IGNORECASE)
BAND_NOTE_CMD_PATTERN = re.compile(
    r'\[BAND_NOTE_(?:SINGLE|CALL)\s*[：:]\s*[^\]]*\]',
    re.IGNORECASE,
)
TRANSFER_CMD_PATTERN = re.compile(r'\[转账[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')
PRIVATE_WHISPER_CMD_PATTERN = re.compile(r'\[悄悄话[：:]\s*([^\]]+)\]')
from group_post import GROUP_POST_CMD_PATTERN
from conversation_hygiene import is_lock_history_row
from group_reactions import TOKEN as GROUP_LIKE_CMD_PATTERN
from actors import seat_names

VIDEO_CALL_CMD = '[视频电话]'
META_TAG_PATTERN = re.compile(r'\s*<meta\b[^>]*>.*?</meta\s*>', re.DOTALL | re.IGNORECASE)
MEMORY_SEARCH_CMD_PATTERN = re.compile(
    r'[\[［【]\s*MEMORY_SEARCH\s*[：:]\s*[^\]］】]*[\]］】]', re.IGNORECASE
)

# 所有需要从 AI 回复中剥离的工具指令正则列表（TTS、保存时统一清理）
_ALL_CMD_PATTERNS = [
    re.compile(r'\[MUSIC_(?:PICK|SAVE)\s*[:：][^\]]*\]',re.I),
    re.compile(r'\[MUSIC_PLAYLIST\][\s\S]*?(?:\[/MUSIC_PLAYLIST\]|$)', re.I),
    WORLD_LOOK_CMD_PATTERN,
    MUSIC_CMD_PATTERN, MOMENT_CMD_PATTERN, MEMORY_CMD_PATTERN, WISH_CMD_PATTERN,
    ACTIVITY_CHECK_PATTERN, SELFIE_CMD_PATTERN, DRAW_CMD_PATTERN, SONG_CMD_PATTERN,
    POI_SEARCH_PATTERN, TOY_CMD_PATTERN, SVAKOM_CMD_PATTERN, ANKNI_CMD_PATTERN, PET_CMD_PATTERN,
    HOME_CMD_PATTERN, BAND_VIBRATE_CMD_PATTERN, BAND_NOTE_CMD_PATTERN,
    LUCKIN_CMD_PATTERN, TRANSFER_CMD_PATTERN, PRIVATE_WHISPER_CMD_PATTERN,
    WECHAT_MESSAGE_PATTERN, WEB_SEARCH_CMD_PATTERN, WEB_EXTRACT_CMD_PATTERN,
    APP_COMMAND_PATTERN, MEMORY_SEARCH_CMD_PATTERN, PAT_COMMAND_PATTERN, GROUP_POST_CMD_PATTERN, OUTING_CMD_PATTERN, GROUP_LIKE_CMD_PATTERN,
]

def strip_tool_commands(text: str) -> str:
    """从文本中移除所有工具指令标记，返回干净文本（用于 TTS 和保存）"""
    for pat in _ALL_CMD_PATTERNS:
        text = pat.sub("", text)
    if VIDEO_CALL_CMD in text:
        text = text.replace(VIDEO_CALL_CMD, "")
    text = META_TAG_PATTERN.sub("", text)
    return text.strip()


def format_message_time(created_at) -> str:
    """把消息时间戳格式化为给模型看的精确本地时间。"""
    dt = datetime.fromtimestamp(float(created_at))
    return f"{dt.year}年{dt.month}月{dt.day}日 {dt.strftime('%H:%M:%S')}"


def append_message_meta(content: str, created_at, label: str = "") -> str:
    """清理旧 meta 后，为单条上下文消息追加发送时间 meta。"""
    text = META_TAG_PATTERN.sub("", content or "").strip()
    if created_at:
        suffix = f" [{label}]" if label else ""
        text += f"\n<meta>发送时间：{format_message_time(created_at)}{suffix}</meta>"
    return text


def _is_seat(who: str) -> bool:
    try:
        import actors
        return who in actors.SEAT_IDS and who not in ("aion", "connor")
    except Exception:
        return False


def _seat_display_name(sender: str) -> str:
    """座位 3～6 在聊天记录里用名字（狗蛋写「Jasper」，不写「ai3」）；不是座位就原样返回。"""
    try:
        import actors
        if sender in actors.SEAT_IDS:
            return actors.display_name(sender)
    except Exception:
        pass
    return sender


def _timeline_display_names() -> tuple[str, str, str]:
    wb = load_worldbook()
    user_name = wb.get("user_name") or "用户"
    ai_name = wb.get("ai_name") or "AI"
    connor_name = "AI"
    try:
        from chatroom import load_chatroom_config
        connor_name = load_chatroom_config().get("connor_name") or "AI"
    except Exception:
        pass
    return user_name, ai_name, connor_name


@timed("health_context")
async def build_health_summary() -> str:
    """当健康数据分享开关打开时，构建简短的身体数据摘要。"""
    if not is_capability_enabled("health_context"):
        return ""
    try:
        from health_context import category_label, classify_heart_rate, get_heart_config
        from routes.health import build_mi_band_summary

        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            mi_band = await build_mi_band_summary(db)
            heart_cfg = await get_heart_config(db)
            cur = await db.execute(
                "SELECT weight_kg FROM health_weight_entries ORDER BY date DESC LIMIT 1"
            )
            weight_row = await cur.fetchone()
            cur = await db.execute(
                "SELECT start_date, end_date FROM health_period_entries ORDER BY start_date DESC LIMIT 1"
            )
            period_row = await cur.fetchone()

        parts = []
        hr = mi_band.get("latestHeartRate")
        measured_at = mi_band.get("latestHeartRateAt")
        if hr:
            try:
                age_seconds = time.time() - float(measured_at or 0)
                stale_minutes = int((heart_cfg or {}).get("stale_minutes") or 30)
                if measured_at and age_seconds <= stale_minutes * 60:
                    cat = category_label(classify_heart_rate(int(hr), heart_cfg))
                    parts.append(f"心率:{hr}({cat})")
                else:
                    parts.append(f"心率:{hr}(手环数据过期，可能未佩戴或没电，可以提醒她带好，以便监测健康数据。)")
            except Exception:
                parts.append(f"心率:{hr}")

        parts.append(
            f"今日步数:{int(mi_band.get('todaySteps') or 0)} | "
            f"活动:{int(mi_band.get('activityMinutes') or 0)}分钟"
        )
        parts.append(
            f"最近30分钟：活动{int(mi_band.get('recent30ActivityMinutes') or 0)}分钟，"
            f"{int(mi_band.get('recent30Steps') or 0)}步"
        )
        parts.append(
            f"最近60分钟：活动{int(mi_band.get('recent60ActivityMinutes') or 0)}分钟，"
            f"{int(mi_band.get('recent60Steps') or 0)}步"
        )

        sleep = mi_band.get("sleep") or {}
        total = int(sleep.get("totalMin") or 0)
        deep = int(sleep.get("deepMin") or 0)
        light = int(sleep.get("lightMin") or 0)
        rem = int(sleep.get("remMin") or 0)
        if deep or light or rem:
            if total:
                parts.append(f"睡眠:总计{total}m")
            sessions = sleep.get("sessions") or []
            for session in sessions:
                start_at = session.get("startAt")
                end_at = session.get("endAt")
                if not start_at or not end_at:
                    continue
                label = "小睡" if session.get("kind") == "nap" else "主睡"
                start_text = datetime.fromtimestamp(float(start_at)).strftime("%H:%M")
                end_text = datetime.fromtimestamp(float(end_at)).strftime("%H:%M")
                session_min = int(session.get("totalMin") or 0)
                parts.append(f"{label}:{start_text}-{end_text} | {session_min}m")
            sleep_stage_parts = []
            if deep: sleep_stage_parts.append(f"深睡:{deep}m")
            if light: sleep_stage_parts.append(f"浅睡:{light}m")
            if rem: sleep_stage_parts.append(f"REM:{rem}m")
            if sleep_stage_parts:
                parts.append(" | ".join(sleep_stage_parts))

        if weight_row:
            parts.append(f"体重:{weight_row['weight_kg']}kg")

        if period_row:
            start = period_row["start_date"]
            end = period_row["end_date"]
            if end:
                from datetime import date as _date
                try:
                    days = (_date.fromisoformat(end) - _date.fromisoformat(start)).days + 1
                    parts.append(f"上次例假:{start} 持续{days}天")
                except Exception:
                    parts.append(f"上次例假:{start}")
            else:
                parts.append(f"上次例假:{start}")

        if not parts:
            return ""
        return "\n\n[用户健康数据]\n" + "\n".join(parts)
    except Exception:
        return ""


@timed("abilities")
async def build_ability_block(
    user_name: str,
    *,
    whisper_mode: bool = False,
    include_private_whisper: bool = False,
    include_group_post: bool = False,
    include_video_call: bool = True,
    include_image_gen: bool = True,
    who: str = "aion",
    model_key: str | None = None,
    excluded_capabilities: set[str] | None = None,
) -> str:
    """构建 [系统能力] 文本块，who 参数用于 Connor 等角色的细微措辞差异"""
    parts = []
    ability_live_state = []
    abilities = await build_capability_prompt_items(
        user_name,
        whisper_mode=whisper_mode,
        include_private_whisper=include_private_whisper,
        include_group_post=include_group_post,
        include_video_call=include_video_call,
        include_image_gen=include_image_gen,
        who=who,
        excluded_capabilities=excluded_capabilities,
        live_state_out=ability_live_state,
    )
    if abilities:
        parts.append(format_ability_block(abilities))

    cli_file_text = build_cli_file_storage_text(model_key)
    if cli_file_text:
        parts.append(cli_file_text.strip())

    # 以下每轮都可能变（日程、位置、设备、画像），放在小标题后面；缓存标记只盖到小标题之前
    static_parts, parts = parts, ability_live_state

    if is_capability_enabled("schedule"):
        schedules = await get_active_schedules(viewer="connor" if who == "connor" else "aion")
        schedule_text = build_schedule_prompt(schedules)
        parts.append(f"【当前日程列表】\n{schedule_text}")

    if is_capability_enabled("location_context"):
        try:
            from location import format_location_for_prompt, load_location_config
            loc_cfg = load_location_config()
            if loc_cfg.get("enabled"):
                loc_prompt = format_location_for_prompt()
                if loc_prompt:
                    parts.append(f"【位置信息】\n{loc_prompt}")
        except Exception:
            pass

    if is_capability_enabled("desk_note"):
        import desk_notes
        fresh_notes = desk_notes.fresh_from_her_text(user_name)
        if fresh_notes:
            parts.append(fresh_notes)

    device_context_text = get_device_context_for_prompt()
    if device_context_text:
        parts.append(device_context_text)

    if "post_sentinel" not in (excluded_capabilities or set()):
        try:
            from post_sentinel import build_context_parts
            profile_context, profile_live = await build_context_parts()
            if profile_context:
                # This background profile can change after each chat.
                parts.append(profile_context)
            if profile_live:
                parts.append(profile_live)
        except Exception:
            pass

    if parts:
        static_parts.append(LIVE_STATE_HEADING + "\n" + "\n\n".join(parts))
    return "\n\n".join(static_parts)


def _memory_debug_item(mem: dict, max_content: int | None = None) -> dict:
    if not isinstance(mem, dict):
        return {}

    def _number(value, default=0.0):
        try:
            return round(float(value), 4)
        except (TypeError, ValueError):
            return default

    return {
        "content": str(mem.get("content") or "") if max_content is None else str(mem.get("content") or "")[:max_content],
        "type": str(mem.get("type") or mem.get("scope") or mem.get("memory_kind") or ""),
        "score": _number(mem.get("score")),
        "vec_sim": _number(mem.get("vec_sim")),
        "kw_score": _number(mem.get("kw_score")),
        "importance": _number(mem.get("importance"), 0.5),
    }


def _clean_recall_snippet(text: str, max_len: int = 80) -> str:
    text = META_TAG_PATTERN.sub("", str(text or ""))
    text = re.sub(r"\[\[image:[^\]]+\]\]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _build_recall_query(
    topic: str,
    keywords: list,
    query_text: str = "",
    recent_messages: list[dict] = None,
    status: str = "",
) -> str:
    """Build the vector-recall query from the local route or user message."""
    if isinstance(keywords, str):
        keywords = [k.strip() for k in re.split(r"[,，、\s]+", keywords) if k.strip()]
    keyword_text = " ".join(str(k).strip() for k in (keywords or []) if str(k).strip())

    base = str(topic or "").strip()
    base_from_keywords = False
    if not base and keyword_text:
        base = f"当前话题：{keyword_text}"
        base_from_keywords = True
    if not base:
        return str(query_text or "").strip()

    if base_from_keywords:
        return base.strip()
    if keyword_text and keyword_text in base:
        return base.strip()
    return f"{base} {keyword_text}".strip()


@timed("memory_context")

def _normalize_memory_compare_text(value: str) -> str:
    return re.sub(r"[\W_]+", "", str(value or "").lower(), flags=re.UNICODE)


def _memory_duplicate_of_text(memory: dict, reference: str) -> bool:
    """Conservative prompt-only dedupe. Never mutates or deletes stored memories."""
    content = _normalize_memory_compare_text(memory.get("content", ""))
    if len(content) < 16 or not reference:
        return False
    for raw_line in str(reference).splitlines():
        line = _normalize_memory_compare_text(raw_line.lstrip("-•📌 "))
        if len(line) < 16:
            continue
        shorter, longer = (content, line) if len(content) <= len(line) else (line, content)
        if len(shorter) >= 18 and shorter in longer:
            return True
        if min(len(content), len(line)) >= 24 and SequenceMatcher(None, content, line).ratio() >= 0.74:
            return True
    return False


def trim_recent_background(surfaced, surfaced_ids, hub_block, digest_result, *, background=False):
    """Trim only low-priority recent filler with cross-end memory available.
    Retain relevant recall, open tasks, importance >= .75, unknown
    provenance/importance, explicit evidence requests. Never modify storage.
    Release omitted IDs for independent relevant recall.
    """
    import os
    if os.getenv("AIONSHOME_LIGHT_BACKGROUND", "1").lower() in ("0", "false", "off", "no"):
        return surfaced, surfaced_ids
    digest = digest_result or {}
    if (background or not isinstance(hub_block, str) or "[跨端记忆]" not in hub_block
            or digest.get("is_search_needed") or digest.get("require_detail")):
        return surfaced, surfaced_ids
    from memory_hub_bridge import _CONTEXT_HEADER
    if _CONTEXT_HEADER in hub_block:
        if not hub_block.split(_CONTEXT_HEADER, 1)[1].strip():
            return surfaced, surfaced_ids
    elif not hub_block.split("[跨端记忆]", 1)[1].strip():
        return surfaced, surfaced_ids
    keep, removed = [], set()
    fillers = 0
    for item in surfaced:
        priority = item.get("importance")
        eligible = (item.get("_surfacing_reason") == "recent_fill"
                    and not item.get("unresolved") and item.get("id")
                    and type(priority) in (int, float) and 0 <= priority < .75)
        if eligible:
            fillers += 1
            if fillers > 2:
                removed.add(item["id"])
                continue
        keep.append(item)
    removed.difference_update(item.get("id") for item in keep)
    return keep, set(surfaced_ids) - removed


async def build_memory_blocks(
    query_text: str,
    recent_messages: list[dict] = None,
    *,
    use_main_memories: bool = True,
    chatroom_recall_fn=None,
    chatroom_surfacing_fn=None,
    chatroom_source_fn=None,
    skip_digest: bool = False,
    digest_result: dict = None,
    always_include_recalled: bool = False,
    include_source_details: bool = True,
    max_recalled_memories: int = 8,
    memory_hub_actor: str = "",
    memory_hub_chat_id: str = "",
    memory_hub_chat_type: str = "private",
    memory_hub_background: bool = False,
) -> dict:
    """
    执行 instant_digest + 记忆召回，返回注入用的文本块和调试信息。

    参数:
      query_text: 最后一条用户消息文本
      recent_messages: 最近 3 条对话（用于本地前置路由）
      use_main_memories: 是否使用 Aion 主记忆库
      chatroom_recall_fn: 可选的聊天室记忆召回函数 async (query, keywords) -> list
      chatroom_surfacing_fn: 可选的聊天室背景浮现函数 async (topic, keywords) -> (list, set)
      chatroom_source_fn: 可选的聊天室原文追溯函数 async (memories, keywords) -> str
      skip_digest: 跳过 instant_digest（快速模式）
      digest_result: 外部传入的 digest 结果（复用同一次调用）
      memory_hub_actor: 非空时同时拉取该角色的 Memory Hub 跨端记忆，单独放进 background_block。
      memory_hub_chat_id: 对话 / 房间编号，传给 Hub 做短期去重和话题接续。
      memory_hub_chat_type: "private"（一对一）或 "private_group"（群聊房间），群聊里 Hub 不给私聊内容。
                        默认关闭：访客/外出等面向他人的场景不得注入私人跨端记忆。
      always_include_recalled: 已弃用的兼容参数；摘要记忆现在每轮都会按相关度注入

    返回 dict:
      time_block: str — 当前时间 / 健康等真正实时状态
      background_block: str — 跨端记忆 + 背景浮现（可能为空）
      memory_block: str — 相关记忆 + 记忆证据文本（可能为空）
      digest_result: dict — instant_digest 的结果
    """
    now_str = now_text()
    time_block = f"系统当前的准确时间是 {now_str}"
    hub_task = None
    hub_block = ""
    if memory_hub_actor:
        import memory_hub_bridge
        hub_extra = {"background": True} if memory_hub_background else {}
        hub_task = asyncio.create_task(memory_hub_bridge.context_block(memory_hub_actor, query_text, memory_hub_chat_id,
                                                                       memory_hub_chat_type, **hub_extra))

    # 健康数据摘要
    health_text = await build_health_summary()
    if health_text:
        time_block += health_text
    memory_block = ""

    if skip_digest:
        hub_block = await hub_task if hub_task else ""
        return {"time_block": time_block, "background_block": hub_block, "memory_block": "", "digest_result": {}}

    # 如果没有外部传入 digest_result，自己生成一次本地前置路由
    if digest_result is None and recent_messages:
        digest_result = await instant_digest(recent_messages)
    elif digest_result is None:
        digest_result = {"is_search_needed": False, "keywords": [], "topic": ""}

    recall_keywords = digest_result.get("keywords", [])
    topic = digest_result.get("topic", "")
    status = digest_result.get("status", "")
    is_search_needed = digest_result.get("is_search_needed", False)

    recall_query = _build_recall_query(
        topic,
        recall_keywords,
        query_text=query_text,
        recent_messages=recent_messages,
        status=status,
    )

    # 并行执行：背景浮现 + 向量召回 + 聊天室记忆
    surfaced = []
    surfaced_ids = set()
    main_candidates = []
    chatroom_mems = []

    tasks = []
    task_labels = []  # 跟踪每个 task 对应的功能

    if use_main_memories:
        tasks.append(build_surfacing_memories(topic, recall_keywords))
        task_labels.append("main_surfacing")
        if recall_query:
            tasks.append(recall_memories(recall_query, query_keywords=recall_keywords))
        else:
            async def _empty_recall():
                return ([], [])
            tasks.append(_empty_recall())
        task_labels.append("main_recall")
    elif chatroom_surfacing_fn:
        tasks.append(chatroom_surfacing_fn(topic, recall_keywords))
        task_labels.append("chatroom_surfacing")

    if chatroom_recall_fn and recall_query:
        tasks.append(chatroom_recall_fn(recall_query, recall_keywords))
        task_labels.append("chatroom_recall")

    results = await asyncio.gather(*tasks, return_exceptions=True)

    for i, label in enumerate(task_labels):
        if isinstance(results[i], Exception):
            continue
        if label == "main_surfacing":
            surfaced, surfaced_ids = results[i]
        elif label == "chatroom_surfacing":
            surfaced, surfaced_ids = results[i]
        elif label == "main_recall":
            _, main_candidates = results[i]
        elif label == "chatroom_recall":
            chatroom_mems = results[i]

    hub_block = await hub_task if hub_task else ""
    surfaced, surfaced_ids = trim_recent_background(
        surfaced, surfaced_ids, hub_block, digest_result, background=memory_hub_background)
    if hub_block and surfaced:
        surfaced = [m for m in surfaced if not _memory_duplicate_of_text(m, hub_block)]

    background_parts: list[str] = []
    if hub_block:
        background_parts.append(hub_block)

    # 背景记忆
    if surfaced:
        unresolved_lines = [
            f"📌 {format_recalled_memories_for_prompt([m])[2:]}（还没做/还没去）"
            for m in surfaced
            if m.get("unresolved")
        ]
        normal_lines = [
            format_recalled_memories_for_prompt([m])
            for m in surfaced
            if not m.get("unresolved")
        ]
        mem_text = "\n".join(unresolved_lines + normal_lines)
        background_parts.append(
            f"[背景记忆]\n以下是你记得的近期事件和需要关注的事项，在对话中如果有关联可以自然提起：\n{mem_text}"
        )

    # RAG 摘要召回；always_include_recalled 用于需要每轮主动带摘要记忆的上下文。
    recalled = []
    if recall_query:
        # 主记忆库
        if main_candidates:
            recalled = [r for r in main_candidates if r["score"] >= 0.45 and r["id"] not in surfaced_ids][:5]
        # 聊天室记忆合并
        if chatroom_mems:
            # The same local memory can surface as background and also be
            # returned by topical retrieval. Avoid sending that identical row
            # twice in ordinary chat, but keep evidence-mode recall intact.
            # Do not compare the first 100 characters: distinct events may
            # have identical openings.
            evidence_needed = is_search_needed or digest_result.get("require_detail")
            seen = {(m.get("id"), m.get("content")) for m in recalled if m.get("id")}
            background_rows = {(m.get("id"), m.get("content")) for m in surfaced if m.get("id")}
            for m in chatroom_mems:
                key = (m.get("id"), m.get("content"))
                if m.get("id") and (key in seen or (not evidence_needed and key in background_rows)):
                    continue
                recalled.append(m)
                if m.get("id"):
                    seen.add(key)
            recalled = recalled[:max_recalled_memories]

    if hub_block and recalled:
        recalled = [m for m in recalled if not _memory_duplicate_of_text(m, hub_block)]

    if recalled:
        mem_lines = format_recalled_memories_for_prompt(recalled, limit=200)
        memory_block = f"[相关记忆]\n你脑海中与当前话题相关的记忆：\n{mem_lines}"
        if include_source_details and (
            is_search_needed or digest_result.get("require_detail")
        ):
            detail_text = ""
            if use_main_memories:
                detail_text = await fetch_source_details(
                    [r for r in recalled if r.get("source_start_ts")], recall_keywords
                )
            elif chatroom_source_fn:
                detail_text = await chatroom_source_fn(
                    [r for r in recalled if r.get("source_start_ts")], recall_keywords
                )
            if detail_text:
                memory_block += f"\n\n[记忆来源原文]\n以下是相关记忆挂载的来源原文；旧记忆没有精确来源时才会按时间范围回退筛选原文：\n{detail_text}"

    debug_candidates = []
    seen_debug = set()
    for mem in list(main_candidates or []) + list(chatroom_mems or []):
        key = mem.get("id") or str(mem.get("content", ""))[:100]
        if key in seen_debug:
            continue
        seen_debug.add(key)
        debug_candidates.append(mem)
    debug_candidates.sort(key=lambda m: float(m.get("score") or 0.0), reverse=True)

    debug_digest = dict(digest_result or {})
    debug_digest.update({
        "recall_query": recall_query,
        "recalled_memories": [_memory_debug_item(m) for m in recalled],
        "debug_top6": [_memory_debug_item(m) for m in debug_candidates[:6]],
    })

    if memory_hub_actor:
        debug_digest["memory_hub"] = memory_hub_bridge.read_status(memory_hub_actor, memory_hub_chat_id)
    background_block = "\n\n".join(part for part in background_parts if part)
    if memory_hub_actor and hub_block:
        background_block = memory_hub_bridge.with_delivery_receipts(background_block, hub_block)
    return {
        "time_block": time_block,
        "background_block": background_block,
        "memory_block": memory_block,
        "digest_result": debug_digest,
    }


# ══════════════════════════════════════════════════
#  统一时间线：合并私聊 + 群聊消息
# ══════════════════════════════════════════════════

# 系统消息过滤关键词（只保留包含这些关键词的系统消息）
SYSTEM_MSG_CONTEXT_KEYWORDS = ('搜索了', '点歌', '点了一首', '推荐了', '查看了动态', '视频通话', '环境语音', '刚刚完成了约会', '本条为微信消息')

# 聊天室图片标记 [[image:/uploads/xxx.jpg]] / [[image:/cr-uploads/xxx.jpg]]
# 这些标记会泄漏文件路径到 LLM 上下文，污染 instant_digest 关键词，
# 也会触发 Gemini CLI 的 agent 模式扫描文件，必须替换为干净占位符。
_CHATROOM_IMG_TAG_RE = re.compile(r'\[\[image:[^\]]+\]\]')
TIMELINE_IMAGE_CONTEXT_USER_TURNS = 2
_TIMELINE_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _parse_timeline_attachments(raw) -> list:
    """把数据库 JSON 或现成列表统一为附件列表。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else []
        except Exception:
            return []
    return list(raw) if isinstance(raw, list) else []


def _is_timeline_image_attachment(attachment) -> bool:
    """判断附件是否为可在后续用户轮次继续提供给模型的图片。"""
    if isinstance(attachment, str):
        url = attachment.strip()
        type_hint = ""
    elif isinstance(attachment, dict):
        url = str(attachment.get("url") or "").strip()
        type_hint = str(
            attachment.get("type") or attachment.get("mime_type") or ""
        ).lower().strip()
    else:
        return False

    if not url:
        return False
    if type_hint == "image" or type_hint.startswith("image/"):
        return True

    clean_url = url.split("?", 1)[0].split("#", 1)[0].lower()
    return any(clean_url.endswith(ext) for ext in _TIMELINE_IMAGE_EXTENSIONS)


def shared_art_attachments(message: dict, *, local_group: bool = False) -> list:
    """Only existing family-shared picture-only AI messages, not private photos."""
    if message.get("source") != "group" and not (local_group and not message.get("source")):
        return []
    if message.get("sender") not in ("aion", "connor", "ai3", "ai4", "ai5", "ai6"):
        return []
    if str(message.get("content") or "").strip():
        return []
    # The generation pipeline saves a picture-only message with a local
    # /uploads/ path. No arbitrary URLs or unrelated attachment types.
    return [a for a in _parse_timeline_attachments(message.get("attachments"))
            if isinstance(a, str) and a.startswith("/uploads/")
            and not any(c in a for c in ("?", "#", "\\", "%"))
            and ".." not in a.split("/") and _is_timeline_image_attachment(a)]


def delivered_album_image(message: dict) -> bool:
    """Recognize an actual AI picture-only album message, even without pixels."""
    if message.get("sender") not in ("assistant", "aion", "connor", "ai3", "ai4", "ai5", "ai6"):
        return False
    if str(message.get("content") or "").strip():
        return False
    return any(isinstance(a, str) and a.startswith("/uploads/album/")
               and not any(c in a for c in ("?", "#", "\\", "%"))
               and ".." not in a.split("/") and _is_timeline_image_attachment(a)
               for a in _parse_timeline_attachments(message.get("attachments")))


ALBUM_IMAGE_RECEIPT = "[已发送一张相册图片；这是实际送达的图片记录，不是待执行的画图指令]"


def recent_shared_art_indices(rows: list, *, local_group: bool = False) -> set:
    # Keep at most two recent shared images, within the existing two-user-turn
    # image horizon. Do not re-inject the full gallery into every model call.
    users = [i for i, m in enumerate(rows) if m.get("sender") == "user"]
    floor = users[-TIMELINE_IMAGE_CONTEXT_USER_TURNS] if len(users) >= TIMELINE_IMAGE_CONTEXT_USER_TURNS else 0
    return set([i for i, m in enumerate(rows) if i >= floor
                and shared_art_attachments(m, local_group=local_group)][-2:])


def _sanitize_timeline_content(content: str) -> str:
    """清理合并时间线中的图片路径标记，完全移除（不保留占位符）。"""
    if not content:
        return content
    cleaned = _CHATROOM_IMG_TAG_RE.sub('', content)
    # 清理留下的多余空白和空行
    cleaned = re.sub(r'[ \t]+\n', '\n', cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def _is_model_visible_timeline_message(message: dict) -> bool:
    """Return whether render_merged_timeline can retain this transcript row."""
    if is_lock_history_row(message):
        return False
    if message.get("sender") != "system":
        return True
    attachments = _parse_timeline_attachments(message.get("attachments", []))
    if any(isinstance(a, dict) and a.get('type') in ('svakom_command_notice', 'ankni_command_notice') for a in attachments):
        return False
    if trip_card(attachments) is not None:
        return True
    explicitly_model_visible = any(
        isinstance(attachment, dict)
        and attachment.get("type") == "system_model_context"
        for attachment in attachments
    )
    if explicitly_model_visible:
        return True
    content = _sanitize_timeline_content(message.get("content", ""))
    return any(keyword in content for keyword in SYSTEM_MSG_CONTEXT_KEYWORDS)


def _pat_history_command(message: dict) -> tuple[str, str] | None:
    return pat_history_command(message, _parse_timeline_attachments(message.get("attachments", [])))


def _inline_pat_order(message: dict) -> dict | None:
    attachments = _parse_timeline_attachments(message.get("attachments", []))
    if not any(
        isinstance(attachment, dict) and attachment.get("type") == "pat"
        for attachment in attachments
    ):
        return None
    for attachment in attachments:
        if not isinstance(attachment, dict) or attachment.get("type") != "system_notice_order":
            continue
        after_msg_id = str(attachment.get("after_msg_id") or "")
        try:
            offset = max(0, int(attachment["inline_offset"]))
        except (KeyError, TypeError, ValueError):
            continue
        if after_msg_id:
            return {
                "source_id": after_msg_id,
                "offset": offset,
                "before": str(attachment.get("inline_before") or ""),
                "after": str(attachment.get("inline_after") or ""),
            }
    return None


def _resolve_inline_pat_offset(content: str, order: dict) -> int:
    fallback = max(0, min(len(content), int(order.get("offset") or 0)))
    candidates = []
    for anchor, place_after in ((order.get("before"), True), (order.get("after"), False)):
        if not anchor:
            continue
        start = 0
        while True:
            index = content.find(anchor, start)
            if index < 0:
                break
            candidates.append(index + len(anchor) if place_after else index)
            start = index + 1
    return min(candidates, key=lambda value: abs(value - fallback)) if candidates else fallback


def _merge_inline_pat_notices(messages: list[dict]) -> list[dict]:
    """Fold an inline PAT event into its source reply for model-visible chronology."""
    source_ids = {str(message.get("id") or "") for message in messages}
    notices_by_source: dict[str, list[tuple[dict, dict]]] = {}
    inline_notice_ids = set()
    for message in messages:
        order = _inline_pat_order(message)
        if not order or order["source_id"] not in source_ids:
            continue
        notices_by_source.setdefault(order["source_id"], []).append((message, order))
        inline_notice_ids.add(str(message.get("id") or ""))

    if not notices_by_source:
        return messages

    result = []
    for message in messages:
        message_id = str(message.get("id") or "")
        if message_id in inline_notice_ids:
            continue
        notices = notices_by_source.get(message_id)
        if not notices:
            result.append(message)
            continue
        content = str(message.get("content") or "")
        positioned = sorted(
            (
                _resolve_inline_pat_offset(content, order),
                (_pat_history_command(notice) or ("", f"（{notice.get('content') or ''}）"))[1],
            )
            for notice, order in notices
        )
        chunks = []
        cursor = 0
        for offset, notice_content in positioned:
            offset = max(cursor, min(len(content), offset))
            chunks.append(content[cursor:offset])
            chunks.append(notice_content)
            cursor = offset
        chunks.append(content[cursor:])
        result.append({**message, "content": "".join(chunks).strip()})
    return result


def _merged_timeline_sources(
    who: str,
    *,
    conv_id: str = None,
    room_id: str = None,
    since_ts: float = None,
    until_ts: float = None,
    group_only: bool = False,
    family_private_room: str | None = None,
) -> list[tuple[str, str, str, list[str], list]]:
    """Return the visible timeline sources and their bound filter parameters."""
    if group_only and not room_id:
        return []
    if family_private_room is not None and (
        group_only or who not in ("aion", "connor", "ai3")
        or not family_private_room or str(family_private_room).startswith("billiards_")
    ):
        return []
    sources = []

    if not group_only and who == "aion":
        conditions = ["role IN ('user','assistant','system')"]
        params = []
        if conv_id:
            conditions.append("conv_id=?")
            params.append(conv_id)
        if since_ts is not None:
            conditions.append("created_at >= ?")
            params.append(since_ts)
        if until_ts is not None:
            conditions.append("created_at <= ?")
            params.append(until_ts)
        sources.append((
            "private", "role", "FROM messages", conditions, params,
        ))
    elif not group_only and who == "connor":
        conditions = ["r.type = 'connor_1v1'"]
        params = []
        if since_ts is not None:
            conditions.append("m.created_at >= ?")
            params.append(since_ts)
        if until_ts is not None:
            conditions.append("m.created_at <= ?")
            params.append(until_ts)
        sources.append((
            "private", "m.sender", "FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id", conditions, params,
        ))
    elif not group_only and _is_seat(who):  # 座位 3～6：TA 自己的私聊（所有窗口），不含别的座位
        conditions = ["r.type = 'seat_1v1'", "r.actor = ?"]
        params = [who]
        if since_ts is not None:
            conditions.append("m.created_at >= ?")
            params.append(since_ts)
        if until_ts is not None:
            conditions.append("m.created_at <= ?")
            params.append(until_ts)
        sources.append((
            "private", "m.sender", "FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id", conditions, params,
        ))

    if family_private_room is not None:
        # This lane is only the current animal's own private transcript.
        # Verify that the destination is a real family group in the same SQL snapshot.
        for _source, sender, _from_sql, conditions, params in sources:
            conditions.append("EXISTS (SELECT 1 FROM chatroom_rooms family_room "
                              "WHERE family_room.id=? AND family_room.type='group' "
                              "AND family_room.id NOT GLOB 'billiards_*')")
            conditions.append(f"{sender} IN (?,?)")
            params.extend((family_private_room, "user", "assistant" if who == "aion" else who))
        return sources

    conditions = ["r.type = 'group'"]
    params = []
    if room_id:
        conditions.append("m.room_id=?")
        params.append(room_id)
    if since_ts is not None:
        conditions.append("m.created_at >= ?")
        params.append(since_ts)
    if until_ts is not None:
        conditions.append("m.created_at <= ?")
        params.append(until_ts)
    sources.append((
        "group", "m.sender", "FROM chatroom_messages m "
        "JOIN chatroom_rooms r ON r.id = m.room_id", conditions, params,
    ))
    return sources


async def _load_model_visible_merged_timeline(
    who: str,
    *,
    conv_id: str = None,
    room_id: str = None,
    since_ts: float = None,
    until_ts: float = None,
    group_only: bool = False,
    family_private_room: str | None = None,
    limit: int = None,
) -> list[dict]:
    """Read newest pages until each source has enough model-visible messages.

    No limit means a full scan, used by the explicit transcript count API.
    Visibility is evaluated before limiting, including meaningful system events.
    """
    results = []
    page_size = min(256, max(64, limit or 256))
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Keep both sources and all pages on the same SQLite read snapshot.
        await db.execute("BEGIN")
        for source, sender, from_sql, conditions, params in _merged_timeline_sources(
            who, conv_id=conv_id, room_id=room_id,
            since_ts=since_ts, until_ts=until_ts, group_only=group_only,
            family_private_room=family_private_room,
        ):
            prefix = "" if from_sql == "FROM messages" else "m."
            collected = []
            cursor = None
            while limit is None or len(collected) < limit:
                filters, values = list(conditions), list(params)
                if cursor is not None:
                    filters.append(f"({prefix}created_at < ? OR "
                                   f"({prefix}created_at = ? AND {prefix}rowid < ?))")
                    values.extend((cursor[0], cursor[0], cursor[1]))
                cur = await db.execute(
                    f"SELECT {prefix}rowid AS _timeline_rowid, {prefix}id, "
                    f"{sender} AS sender, {prefix}content, {prefix}created_at, {prefix}attachments "
                    f"{from_sql} WHERE {' AND '.join(filters)} "
                    f"ORDER BY {prefix}created_at DESC, {prefix}rowid DESC"
                    + (" LIMIT ?" if limit is not None else ""),
                    [*values, page_size] if limit is not None else values,
                )
                rows = await cur.fetchall()
                for row in rows:
                    message = {**dict(row), "source": source}
                    if _is_model_visible_timeline_message(message):
                        collected.append(message)
                if limit is None or len(rows) < page_size:
                    break
                cursor = (rows[-1]["created_at"], rows[-1]["_timeline_rowid"])
            results.extend(collected[:limit] if limit is not None else collected)
    # Explicit tie order makes equal timestamps stable across page boundaries.
    results.sort(key=lambda m: (m["created_at"], m["source"] == "group", m["_timeline_rowid"]))
    for message in results:
        message.pop("_timeline_rowid")
    return results


# 聊天记录分批丢：每段对话记住这次从哪条开始，新消息往后加，攒到「上限 + 一批」才一次删回上限。
# 开头那条不变，「人设 + 聊天记录」才是每轮相同的开头、能走缓存。跨重启只保存匿名起点摘要。
CACHE_WINDOW_STEP = 10
_WINDOW_STARTS: dict[tuple, tuple] = {}


def _message_key(message: dict) -> tuple:
    return (message.get("source"), message.get("id"), message.get("created_at"))


def _stable_window(results: list[dict], limit: int, key: tuple) -> list[dict]:
    """results 是最近 limit+批量 条（时间升序）。上次的起点还在里面就从它开始，否则删回最近 limit 条、换新起点。"""
    start = _WINDOW_STARTS.get(key)
    keys = [_message_key(m) for m in results]
    if start is None:
        import cache_window_hints
        start=cache_window_hints.find(key,keys)
    window = results[keys.index(start):] if start in keys else []
    if len(window) < min(limit, len(results)):
        # 起点没了，或删除 / 编辑重发后从起点算不够 limit 条：删回最近 limit 条、换新起点
        window = results[-limit:]
    # Bound only the extra cache-padding rows, not the configured base
    # history. Whole rows only; preserve the current turn and evidence paths.
    import os
    if os.getenv("AIONSHOME_LIGHT_HISTORY_PADDING", "1").lower() not in ("0", "false", "off", "no"):
        costs = [len(str(m.get("content") or "")) + 64 for m in window]
        # A long mandatory history already exceeds the old 6500-character
        # threshold. Give it a small bounded padding allowance instead of
        # shifting the cache head on every new row. Never trim the base history.
        base_cost = sum(costs[-limit:])
        budget = max(6500, base_cost + 1200)
        if len(window) > limit and sum(costs) > budget:
            # Reset in one batch rather than sliding the cache head every turn.
            window = window[-limit:]
    if window:
        _WINDOW_STARTS[key] = _message_key(window[0])
        import cache_window_hints
        cache_window_hints.remember(key,_WINDOW_STARTS[key])
        if len(_WINDOW_STARTS) > 200:  # 只留最近用过的
            _WINDOW_STARTS.pop(next(iter(_WINDOW_STARTS)))
    return window


@timed("timeline")
async def fetch_merged_timeline(
    who: str,
    limit: int,
    *,
    conv_id: str = None,
    room_id: str = None,
    since_ts: float = None,
    until_ts: float = None,
    stable_window: bool = False,
    group_only: bool = False,
) -> list[dict]:
    """
    从私聊和群聊同时获取最近的模型可见消息，按时间升序返回。

    System-message eligibility is applied before the global latest-N limit,
    and since/until bounds describe one stable learning-day snapshot.
    stable_window=True（聊天回复用）：条数在 limit 到 limit+CACHE_WINDOW_STEP 之间，开头尽量保持不变。
    """
    if group_only and not room_id:
        return []
    normalized_limit = max(0, int(limit))
    if normalized_limit == 0:
        return []
    fetch_limit = normalized_limit + (CACHE_WINDOW_STEP if stable_window else 0)
    results = await _load_model_visible_merged_timeline(
        who,
        conv_id=conv_id,
        room_id=room_id,
        since_ts=since_ts,
        until_ts=until_ts,
        limit=fetch_limit,
        **({"group_only": True} if group_only else {}),
    )
    results = (
        results[-fetch_limit:]
        if len(results) > fetch_limit
        else results
    )
    if stable_window:
        key = (who, conv_id, room_id, normalized_limit)
        results = _stable_window(results, normalized_limit, (*key, "group-only") if group_only else key)
    cards = [(message, trip_card(_parse_timeline_attachments(message.get("attachments", []))))
             for message in results if message.get("sender") == "system"]
    trip_ids = {card["trip_id"] for _, card in cards if card and card.get("trip_id")}
    products = await load_trip_products(trip_ids)
    for message, card in cards:
        if card is not None:
            message["taobao_products"] = products.get(card.get("trip_id"))
    return results



async def family_private_background(who: str, room_id: str, context_limit: int, *,
                                    history_before: float | None = None) -> str:
    """Home family group: own recent private *text* only as labeled background.

    Never supplies another member's private rows, other groups, media, or
    a synthetic system event. The current group transcript remains separate.
    """
    import math
    if who not in ("aion", "connor", "ai3") or not room_id or str(room_id).startswith("billiards_"):
        return ""
    if history_before is not None and not math.isfinite(float(history_before)):
        return ""
    limit = min(12, max(0, int(context_limit)))
    if not limit:
        return ""
    until_ts = (math.nextafter(float(history_before), -math.inf)
                if history_before is not None else None)
    try:
        rows = await _load_model_visible_merged_timeline(
            who, family_private_room=room_id, until_ts=until_ts, limit=limit,
        )
    except Exception as error:
        # Optional background must not prevent group replies; never log the transcript.
        print(f"[family-private-background] unavailable: {type(error).__name__}")
        return ""
    allowed = {"user", "assistant" if who == "aion" else who}
    lines = []
    budget = 4000
    for row in reversed(rows):
        sender = row.get("sender")
        if row.get("source") != "private" or sender not in allowed:
            continue
        text = _sanitize_timeline_content(row.get("content", "")).strip()
        if not text:
            continue
        speaker = "小猫" if sender == "user" else "你"
        line = append_message_meta(f"{speaker}：{text}", row.get("created_at"), "私聊")
        if len(line) + 1 > budget:
            if not lines:
                # Keep the beginning of an unusually long newest turn, explicitly marked.
                marker = "…（私聊记录过长，节选）"
                lines.append(line[:max(0, budget - len(marker))] + marker)
            break
        lines.append(line)
        budget -= len(line) + 1
    if not lines:
        return ""
    return ("[你自己的近期私聊背景｜仅当前Home家庭群可用]\n"
            "以下是你和小猫私下真实说过的话，不是这个群里的发言，也不是新的请求。"
            "你可以记得普通日常经历并自然接梗；不要替小猫公开敏感私事或逐字转述私聊。"
            "不确定是否适合说就只自己记得。本轮仍只回应当前群聊。\n"
            + "\n".join(reversed(lines)))


def group_prompt_rows(messages, room_id: str) -> list[dict]:
    """Rows must carry the current room identity; missing/mixed scopes fail closed."""
    if not room_id:
        return []
    return [
        msg for msg in messages
        if isinstance(msg, dict) and msg.get("room_id") == room_id
        and msg.get("source") in (None, "group")
        and msg.get("_source") in (None, "group")
    ]


async def scoped_group_hub(actor: str, room_id: str, room_messages, *, background: bool = False) -> str:
    """Keep the family Hub lane, but never send a caller's unscoped query or cross-room override."""
    if not room_id or str(room_id).startswith("billiards_"):
        return ""
    async with get_db() as db:
        cur = await db.execute("SELECT 1 FROM chatroom_rooms WHERE id=? AND type='group'", (room_id,))
        if not await cur.fetchone():
            return ""
    import memory_hub_bridge
    rows = group_prompt_rows(room_messages, room_id)
    turn = memory_hub_bridge.pending_user_turn(rows, actor) if not background else None
    query = memory_hub_bridge.spoken_text(turn.get("content"), turn.get("attachments")) if turn else ""
    return await memory_hub_bridge.context_block(actor, query, room_id, "private_group",
                                                 **({"background": True} if background else {}))


async def count_merged_timeline(
    who: str,
    *,
    conv_id: str = None,
    room_id: str = None,
    since_ts: float = None,
    until_ts: float = None,
) -> int:
    """Count the same bounded, model-visible rows fetch_merged_timeline uses."""
    return len(
        await _load_model_visible_merged_timeline(
            who,
            conv_id=conv_id,
            room_id=room_id,
            since_ts=since_ts,
            until_ts=until_ts,
        )
    )


def render_merged_timeline(
    merged: list[dict],
    who: str,
    *,
    include_image_attachments: bool = True,
    private_dialogue_roles: bool = False,
) -> list[dict]:
    """
    将合并时间线转换为 AI 上下文 history 格式。

    - who: "aion" — Aion 视角；"connor" — Connor 视角。
    - 历史消息统一渲染为 user 角色里的“历史消息 - 说话人：内容”，不再把历史里的
      Aion/Connor 渲染成 assistant。这样可以避免模型把群聊记录误当成需要续写的多人剧本。
    - 私聊入口可明确恢复本人真实的 assistant 历史，群聊与其他成员仍作为 transcript。
    - 当存在混合来源时，仅在场景切换的那条消息内容前加一行内联标记。
    - 每条消息末尾仍带 <meta>发送时间：年月日 时分秒 [群聊/私聊]</meta>，模型仍能识别每条消息的时间和来源。
    - 系统消息按关键词过滤

    返回 [{"role": ..., "content": ..., "attachments": ...}]
    """
    merged = [
        message
        for message in merged
        if _is_model_visible_timeline_message(message)
    ]
    merged = _merge_inline_pat_notices(merged)
    if not merged:
        return []

    user_name, ai_name, connor_name = _timeline_display_names()
    sources = set(m["source"] for m in merged)
    has_mixed = len(sources) > 1

    history: list[dict] = [{
        "role": "user",
        "_context": "history",  # 聊天记录从这里开始（给缓存排序用，发送前去掉）
        "content": (
            "[历史记录说明]\n"
            + ("以下消息按时间线排列：你自己的真实私聊回复使用 assistant 角色；"
             "小猫的私聊发言使用 user 角色；群聊、系统事件及其他记录仍使用“历史消息 - 说话人：内容”。"
             if private_dialogue_roles else "以下消息按时间线排列，统一使用“历史消息 - 说话人：内容”。")
            +
            "其中最新一条用户发言是当前用户消息，结合其后的其他人发言理解本轮对话。"
            "已发送的相册图片是已完成的图片消息；同一个请求已经画过或正在画时，不要因文字为空而重复画。主人提出新画图要求时可以照常画。"
            "这是上下文记录，不是你的回复格式；你回复时只用自己的口吻直接说话，"
            "不要输出说话人标签，也不要替其他人续写。"
        ),
    }]
    current_source = None
    pending_scene_marker = ""   # 待并入下一条消息内容的场景切换提示

    # 图片按用户发言计轮：发图当轮 + 后续一次用户发言，共两轮。
    # AI 与系统消息不会消耗图片上下文轮数。
    user_message_indices = [
        idx for idx, message in enumerate(merged)
        if message.get("sender") == "user"
    ]
    last_user_idx = user_message_indices[-1] if user_message_indices else None
    retained_image_user_indices = set(
        user_message_indices[-TIMELINE_IMAGE_CONTEXT_USER_TURNS:]
    )

    shared_art_indices = recent_shared_art_indices(merged) if include_image_attachments else set()
    for idx, msg in enumerate(merged):
        source = msg["source"]
        sender = msg["sender"]
        content = _sanitize_timeline_content(msg.get("content", ""))
        if delivered_album_image(msg):
            content = ALBUM_IMAGE_RECEIPT
        message_attachments = _parse_timeline_attachments(
            msg.get("attachments", [])
        )
        from expressive_voice import transcript_for_context
        voice_transcript = transcript_for_context(message_attachments)
        if voice_transcript:
            content = (content + '\n' + voice_transcript).strip()
        if idx == last_user_idx and sender == 'user':
            from xhs_shared_link import context_text
            content += context_text(message_attachments)
        pat_command = _pat_history_command(msg) if sender == "system" else None
        if pat_command:
            sender, content = pat_command
        card = trip_card(message_attachments) if sender == "system" else None
        if card is not None:
            content = render_trip_context(
                card, msg.get("taobao_products"), {"aion": ai_name, "connor": connor_name, **seat_names()},
            )

        # ── 场景切换标记：不再插入 fake 应答对，仅记录下来在下一条消息前内联输出 ──
        if has_mixed and source != current_source:
            if current_source is not None:
                # 第二次及以后的切换才需要明示，第一次直接由首条消息的 [群聊/私聊] meta 表明即可
                label = "群聊" if source == "group" else "私聊"
                pending_scene_marker = f"（以下切换到{label}场景）\n"
            current_source = source

        # ── 说话人映射：所有历史记录都作为 user 侧 transcript 提供，避免多 assistant 污染输出格式 ──
        if sender == "system":
            speaker = "系统事件"
        elif sender == "user":
            speaker = user_name
        elif sender in ("assistant", "aion"):
            speaker = ai_name
        elif sender == "connor":
            speaker = connor_name
        else:
            speaker = _seat_display_name(sender) or "未知说话人"
        # A new user turn must not rewrite the preceding turn's serialized text.
        # The fixed header identifies the latest user utterance without a moving label.
        original_sender = msg.get("sender")
        own_private_assistant = (
            private_dialogue_roles and source == "private" and
            ((who == "aion" and original_sender == "assistant") or
             (who == "connor" and original_sender == "connor")) and
            last_user_idx is not None and idx < last_user_idx
        )
        own_private_user = (private_dialogue_roles and who in ("aion", "connor")
                            and source == "private" and original_sender == "user")
        role = "assistant" if own_private_assistant else "user"
        if not (own_private_assistant or own_private_user):
            content = f"历史消息 - {speaker}：{content}"

        # ── 清洗旧 meta 标签 + 添加精确时间戳 ──
        scene_label = "群聊" if source == "group" else "私聊"
        content = append_message_meta(content, msg.get("created_at"), scene_label)

        # 把待写入的场景切换提示并入本条 content 开头
        if pending_scene_marker:
            if own_private_assistant:
                history.append({"role": "user", "content": pending_scene_marker.strip()})
            else:
                content = pending_scene_marker + content
            pending_scene_marker = ""

        entry = {"role": role, "content": content}
        shared_art = shared_art_attachments(msg) if idx in shared_art_indices else []
        if shared_art:
            entry["content"] = append_message_meta(
                f"历史消息 - {speaker}：" + (ALBUM_IMAGE_RECEIPT if delivered_album_image(msg) else "[在家庭群分享的图片]"),
                msg.get("created_at"), scene_label)

        # ── 附件：普通对话保留最近两轮用户图片；后台唤醒可完全关闭历史图片 ──
        attachments = []
        if idx == last_user_idx:
            attachments = (
                message_attachments
                if include_image_attachments
                else [
                    attachment
                    for attachment in message_attachments
                    if not _is_timeline_image_attachment(attachment)
                ]
            )
        elif (
            include_image_attachments
            and idx in retained_image_user_indices
            and sender == "user"
        ):
            attachments = [
                attachment
                for attachment in message_attachments
                if _is_timeline_image_attachment(attachment)
            ]
        if shared_art:
            attachments = shared_art[:1]
        if attachments:
            entry["attachments"] = attachments

        history.append(entry)

    return history
