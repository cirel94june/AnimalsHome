from toy_profiles import allow_legacy as allow_legacy_toy, state as toy_selection_state
"""
聊天室 API 路由：房间 CRUD、发消息(SSE)、AI 互聊、记忆接口
"""

import json, time, asyncio, random, re, mimetypes, secrets
import reply_usage
import memory_hub_bridge
import mcp_policy
import seat_chat
import group_mentions
import group_reactions
from group_post import append_group_turn_style
import actors as actors_registry
from desk_notes import process_note_commands
from dataclasses import replace
from functools import wraps
from typing import Optional, List, Dict
from pathlib import Path
from datetime import date

import aiosqlite, httpx
from fastapi import APIRouter, HTTPException, Query, UploadFile, File, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from config import DEFAULT_MODEL, DATA_DIR, aion_model_key, CODEX_UPLOADS_DIR, ALBUM_IMAGES_DIR, MODELS, SETTINGS, get_sentinel_config, resolve_model_key, resolve_model_transport_mode
from database import get_db
from ws import manager
from reply_timing import model_started
from generation_control import (cancellable, cancel_generation, generation_status, GenerationQueue, spawn_generation_task, current_generation)
from cancelled_reply import save_cancelled_replies
from active_window_state import record_chatroom_active
from ai_providers import stream_ai, CLI_STATUS_PREFIX
from rich_ui_stream import isolate_model_stream, take_ui_attachments, without_ui_attachments, ui_seen
from rich_ui_state import UIStateRequest, save_state, StateMissing, StateConflict, StateInvalid
from rich_ui_prompt import add_rich_ui_prompt
from tts import TTSStreamer, synthesize_message_tts_later
from message_dedup import build_message_dedupe_key, reserve_message_ingress
from sync_events import append_sync_event, attach_sync_seq, broadcast_synced
from chatroom import (
    send_to_connor, check_connor_online, load_chatroom_config, save_chatroom_config,
    get_chatroom_names,
    build_aion_group_context, build_connor_group_context,
    build_connor_1v1_context, get_main_chat_recent, format_cross_context,
    recall_chatroom_memories, recall_main_chat_memories, save_chatroom_memory,
    digest_chatroom, connor_1v1_on_message, _CONNOR_TIMEOUT_SENTINEL,
    stream_connor_cli,
)
from context_builder import (
    MUSIC_CMD_PATTERN, MOMENT_CMD_PATTERN, MEMORY_CMD_PATTERN,
    ACTIVITY_CHECK_PATTERN, SELFIE_CMD_PATTERN, DRAW_CMD_PATTERN, SONG_CMD_PATTERN,
    POI_SEARCH_PATTERN, TOY_CMD_PATTERN, PET_CMD_PATTERN,
    PRIVATE_WHISPER_CMD_PATTERN, VIDEO_CALL_CMD, META_TAG_PATTERN, strip_tool_commands,
    WISH_CMD_PATTERN,
    append_message_meta,
    build_ability_block, group_prompt_rows,
)
from music_station import record_music_request
from memory import (
    get_embedding, _pack_embedding, memory_kind_for_type, memory_kind_label,
    _memory_time_payload, instant_digest,
)
from schedule import (
    process_schedule_commands, ALARM_CMD, REMINDER_CMD, MONITOR_CMD,
    SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD, _parse_dt, _is_schedule_time_stale,
)
from music import search_songs, get_audio_url
from camera import cam, CAM_CHECK_CMD
import patrol_control
from luckin import handle_luckin_commands, luckin_payment_attachments
from link_preview import build_link_preview_attachments, strip_urls_for_message
from song_gen import clean_song_visible_reply
from stream_reply import resolve_stream_failure
from widget_control import process_widget_control_commands
from stream_safety import (
    describe_failure,
    failure_detail_snippet,
    CHAT_STREAM_POLICY,
    StreamSafetyResult,
    consume_safe_stream,
)
from safe_live_stream import consume_safe_live_stream, KnownCommandStreamFilter
from realtime_stream_transport import consume_realtime_transport
from band_commands import process_band_vibration, with_band_vibration_attachment
from hug_pillow_commands import process_hug_pillow_commands
from capabilities import process_pat_commands, extract_ability_help_requests, ability_help_text
from app_supervision_ai import (
    queue_app_supervision_reply_command,
    broadcast_app_supervision_command,
)
from wechat_bridge import (
    dispatch_wechat_message,
    process_wechat_outbound_commands,
    record_wechat_route,
)
from web_search import (
    WEB_EXTRACT_CMD_PATTERN,
    WEB_SEARCH_CMD_PATTERN,
    WebCommandStreamFilter,
    allowed_web_commands,
    clean_web_command_text,
    format_web_system_message,
    has_taobao_query,
    run_web_commands,
    strip_untrusted_reply,
)
from lounge_visit_commands import (
    LoungeVisitCommandStreamFilter,
    handle_lounge_visit_commands,
    is_chat_visit_friend_allowed,
)
from capabilities import is_capability_enabled
import group_post
from active_memory_search import (
    continue_memory_search,
    MemorySearchRequest,
    extract_memory_search_requests,
    format_memory_search_context,
    search_actor_memories,
)

router = APIRouter(prefix="/api/chatroom", tags=["chatroom"])


def _chatroom_memory_search_requests(text: str) -> list[MemorySearchRequest]:
    _cleaned, requests = extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )
    return requests


def _chatroom_memory_search_parse(
    text: str,
) -> tuple[str, list[MemorySearchRequest]]:
    return extract_memory_search_requests(
        text, enabled=is_capability_enabled("memory_search")
    )


def _memory_actor_for_speaker(speaker: str) -> str:
    who = str(speaker).strip().lower()
    if who == "connor" or who in seat_chat.SEAT_ACTORS:  # 座位 3～6 搜自己的聊天记录
        return who
    return "aion"


def _chatroom_memory_status_text(speaker: str) -> str:
    return f"{_name_for_identity(_memory_actor_for_speaker(speaker))}正在翻找记忆……"


def _chatroom_memory_completed_text(speaker: str) -> str:
    return f"{_name_for_identity(_memory_actor_for_speaker(speaker))}翻找了记忆"


async def _consume_chatroom_stream(
    source,
    queue,
    *,
    chunk_type: str,
) -> StreamSafetyResult:
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()
    reaction_filter = group_reactions.ReactionStreamFilter()

    async def on_commit(chunk: str) -> None:
        visible = reaction_filter.feed(lounge_filter.feed(stream_filter.feed(chunk)))
        if visible:
            await queue.put({"type": chunk_type, "content": visible})

    result = await consume_safe_stream(source, CHAT_STREAM_POLICY, on_commit)
    visible_tail = reaction_filter.feed(lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()) + reaction_filter.flush()
    if visible_tail:
        await queue.put({"type": chunk_type, "content": visible_tail})
    if result.notice:
        await queue.put({
            "type": chunk_type,
            "content": f"\n\n[{result.notice}]",
        })
    return result


async def _consume_safe_chatroom_stream(
    source,
    queue,
    *,
    chunk_type: str,
    tts_streamer: TTSStreamer | None = None,
) -> tuple[StreamSafetyResult, str]:
    visible_text = ""
    stream_filter = WebCommandStreamFilter()
    lounge_filter = LoungeVisitCommandStreamFilter()

    async def on_commit(chunk: str) -> None:
        nonlocal visible_text
        visible = lounge_filter.feed(stream_filter.feed(chunk))
        if visible:
            visible_text += visible
            await queue.put({"type": chunk_type, "content": visible})
            if tts_streamer:
                await tts_streamer.feed_async(visible)

    result = await consume_safe_live_stream(source, on_commit)
    if result.stop_reason is None:
        visible_tail = lounge_filter.feed(stream_filter.flush()) + lounge_filter.flush()
        if visible_tail:
            visible_text += visible_tail
            await queue.put({"type": chunk_type, "content": visible_tail})
            if tts_streamer:
                await tts_streamer.feed_async(visible_tail)
    return result, visible_text


async def _consume_chatroom_realtime_stream(
    source_factory,
    queue,
    *,
    chunk_type: str,
    model_key: str = "",
    tts_streamer: TTSStreamer | None = None,
    transport_mode: str | None = None,
):
    mode = transport_mode or resolve_model_transport_mode(model_key)
    failed_prefix = ""

    async def checked_source():
        source = source_factory()
        try:
            async for chunk in source:
                # Some providers return errors as text instead of raising.
                detail = _chatroom_provider_error(chunk)
                if detail:
                    raise RuntimeError(detail)
                yield chunk
        except httpx.TimeoutException as exc:
            raise RuntimeError(f"请求超时：{str(exc) or type(exc).__name__}") from exc
        finally:
            if hasattr(source, "aclose"):
                await source.aclose()

    async def safe_consumer(source):
        nonlocal failed_prefix
        result, visible = await _consume_safe_chatroom_stream(
            source,
            queue,
            chunk_type=chunk_type,
            tts_streamer=tts_streamer,
        )
        if result.stop_reason:
            failed_prefix = visible
        return result, visible

    async def legacy_consumer(source):
        nonlocal failed_prefix
        result = await _consume_chatroom_stream(source, queue, chunk_type=chunk_type)
        if result.stop_reason and result.committed_text:
            failed_prefix = result.committed_text
        return result, ""

    async def reset_visible():
        reset_type = "connor_reset" if chunk_type == "connor_chunk" else "aion_reset"
        await queue.put({"type": reset_type})

    outcome = await consume_realtime_transport(
        mode=mode,
        source_factory=checked_source,
        safe_consumer=safe_consumer,
        legacy_consumer=legacy_consumer,
        reset_visible=reset_visible,
        tts_streamer=tts_streamer,
    )
    if outcome.result.stop_reason or outcome.manual_retry_required:
        if tts_streamer:
            tts_streamer.cancel()
        # The shared retry transport clears failed output. Keep the received
        # prefix here so the chatroom can persist it together with the reason.
        outcome = replace(outcome, result=replace(outcome.result,
            committed_text=outcome.result.committed_text or failed_prefix))
    return outcome


def _chatroom_provider_error(chunk: str) -> str:
    text = str(chunk or "").strip()
    if re.match(r"^\[(?:[^\]\n]*错误|[^\]\n]*error)[^\]\n]*\]", text, re.I):
        return text
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if isinstance(payload, dict) and payload.get("error"):
        return text
    return ""


def _done_streaming_response() -> StreamingResponse:
    async def generate():
        if False:
            yield ""

    return StreamingResponse(generate(), media_type="text/event-stream")


def _chatroom_msg_from_row(row) -> dict:
    msg = dict(row)
    try:
        msg["attachments"] = json.loads(msg.get("attachments") or "[]") if msg.get("attachments") else []
    except Exception:
        msg["attachments"] = []
    return msg


def _chatroom_reply_failure_text(sender: str, reason: str | None = None) -> str:
    """Build a short, configured-name notice for a reply that produced no message."""
    label = _name_for_identity(sender)
    detail = str(reason or "").strip()
    lowered = detail.lower()
    if "timeout" in lowered or "timed out" in lowered or "超时" in detail:
        if lowered in {"timeout", "request timeout", "idle_timeout", "total_timeout"}:
            return f"{label} 本次回复超时，请重试。"
        return f"{label} 本次回复超时：{failure_detail_snippet(detail)}"
    if not detail or lowered in {"empty", "empty_response", "no_content"}:
        return f"{label} 本次没有成功返回回复，请重试。"
    fixed = {"transport": "连接中断", "quality": "返回内容异常，回复已停止",
             "length": "回复超过长度限制"}.get(lowered)
    if fixed:
        return f"{label} 本次回复失败：{fixed}"
    reason = describe_failure(detail)
    if reason:
        return f"{label} 本次回复失败：{reason}（{failure_detail_snippet(detail)}）"
    return f"{label} 本次回复失败：{failure_detail_snippet(detail, 160)}"


async def _save_chatroom_reply_failure(
    room_id: str,
    sender: str,
    queue: asyncio.Queue,
    reason: str | None = None,
    *,
    partial_text: str = "",
    msg_id: str | None = None,
) -> dict:
    """Keep a failed reply under its AI sender so it can be regenerated, without TTS."""
    content = _chatroom_reply_failure_text(sender, reason)
    partial_text = _visible_chatroom_text(KnownCommandStreamFilter().feed(partial_text)).strip()
    if partial_text:
        content = f"{partial_text}\n\n[{content}]"
    message = await _save_msg(
        room_id,
        sender,
        content,
        msg_id=msg_id,
        attachments=[{"type": "chatroom_reply_failure", "sender": sender}],
        auto_tts=False,
    )
    await queue.put({"type": f"{sender}_failed", "content": content, "message": message})
    return message


async def _save_chatroom_generation_failure(room_id: str, queue: asyncio.Queue, error=None) -> dict:
    """Persist an unexpected request-level failure and its diagnostic."""
    detail = str(error or "").strip() or (type(error).__name__ if error else "")
    content = f"本次回复失败：{detail}" if detail else "本次回复失败，请重试。"
    message = await _save_msg(
        room_id,
        "system",
        content,
        attachments=[{"type": "chatroom_reply_failure"}],
        auto_tts=False,
    )
    await queue.put({"type": "error", "content": content, "message": message})
    return message


def _chatroom_reply_guard(sender):
    """Bound prompt preparation too, and let the other participant continue."""
    def decorate(function):
        @wraps(function)
        async def wrapped(room_id, *args, **kwargs):
            queue = kwargs.get("_q")
            if queue is None:
                queue = next(arg for arg in args if isinstance(arg, asyncio.Queue))
            scope = current_generation()
            previous_ids = set(scope.partials) if scope else set()
            try:
                async with asyncio.timeout(960):
                    return await function(room_id, *args, **kwargs)
            except Exception as exc:
                reason = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else (str(exc) or type(exc).__name__)
                partial = next((p for key, p in reversed(list(scope.partials.items()))
                                if key not in previous_ids and p["sender"] == sender
                                and not p.get("saved")), {}) if scope else {}
                await _save_chatroom_reply_failure(room_id, sender, queue, reason,
                    partial_text=partial.get("content", ""), msg_id=partial.get("id"))
                return kwargs.get("digest_result")
        return wrapped
    return decorate


def _dedupe_chatroom_attachments(items: list) -> list:
    seen = set()
    out = []
    for item in items or []:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, dict) else str(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def _with_link_previews(content: str, attachments: list | None) -> list:
    att_list = _dedupe_chatroom_attachments(list(attachments or []))
    previews = await build_link_preview_attachments(content, att_list)
    return _dedupe_chatroom_attachments(att_list + previews)

TRANSFER_CMD_PATTERN = re.compile(r'\[转账(?:给([^：:]+?))?[：:]\s*(-?\d+(?:\.\d+)?)\s*元\]')
_STRUCTURED_LINE_RE = re.compile(r"^\s*(```|[-*+]\s+|\d+[.)]\s+|[>|#]|\|)")
ORPHAN_HOME_ARGS_PATTERN = re.compile(
    r'(?im)^\s*[^\n\[]+\|(?:mode|hvac_mode|temperature|temp|fan_mode|fan|swing_mode|swing)\s*=[^\n\]]*\]?\s*$'
)
_AMBIENT_LAST_TRIGGER_BY_ROOM: dict[str, float] = {}
_AMBIENT_GENERATING_ROOMS: set[str] = set()
_AMBIENT_LISTENER_TTL = 18.0
_AMBIENT_ACTIVE_LISTENER: dict = {}


def _normalize_cli_bubble_breaks(text: str, model_key: str | None) -> str:
    """Gemini CLI often returns casual chat paragraphs separated by single LF only."""
    resolved_model = resolve_model_key(model_key or DEFAULT_MODEL)
    if (MODELS.get(resolved_model, {}).get("provider") != "gemini_cli"):
        return text

    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return text

    lines = [line.strip() for line in normalized.split("\n") if line.strip()]
    if len(lines) < 2:
        return text
    if any(_STRUCTURED_LINE_RE.match(line) for line in lines):
        return text

    return "\n\n".join(lines)


def _visible_chatroom_text(text: str) -> str:
    """Remove local tool protocol tags and malformed HOME remnants from chatroom replies."""
    if not text:
        return ""

    transfers: list[str] = []

    def _hold_transfer(match: re.Match) -> str:
        transfers.append(match.group(0))
        return f"__AION_CHATROOM_TRANSFER_{len(transfers) - 1}__"

    cleaned = TRANSFER_CMD_PATTERN.sub(_hold_transfer, text)
    cleaned = strip_tool_commands(cleaned)
    for pat in (ALARM_CMD, REMINDER_CMD, MONITOR_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD):
        cleaned = pat.sub("", cleaned)
    cleaned = ORPHAN_HOME_ARGS_PATTERN.sub("", cleaned)
    cleaned = META_TAG_PATTERN.sub("", cleaned).strip()

    for idx, transfer in enumerate(transfers):
        cleaned = cleaned.replace(f"__AION_CHATROOM_TRANSFER_{idx}__", transfer)
    return cleaned.strip()


def _chatroom_auto_tts_voice(sender: str) -> str:
    if sender not in ("aion", "connor"):
        return ""
    cfg = load_chatroom_config()
    if not cfg.get("tts_enabled"):
        return ""
    key = "tts_aion_voice" if sender == "aion" else "tts_connor_voice"
    return (cfg.get(key) or "").strip()


# ══════════════════════════════════════════════════
#  语音附件预处理（与 routes/chat.py 相同逻辑）
# ══════════════════════════════════════════════════

def _process_voice_attachments(history: list):
    """处理上下文中的语音附件：转写文本注入 content，最后一条用户消息保留音频 URL，其余移除。"""
    # 只允许最新一条 user 消息保留附件；不能重复发送更早的语音。
    keep_idx = -1
    for i in range(len(history) - 1, -1, -1):
        if history[i].get("role") == "user":
            keep_idx = i
            break

    for i, msg in enumerate(history):
        atts = msg.get("attachments", [])
        if not atts:
            continue
        is_kept = (i == keep_idx)
        media_transcripts = []
        non_media_atts = []
        for att in atts:
            if isinstance(att, dict) and att.get("type") == "voice":
                transcript = att.get("transcript", "")
                if transcript:
                    media_transcripts.append(f"[语音消息] {transcript}")
                if is_kept:
                    non_media_atts.append(att.get("url", ""))
            elif isinstance(att, dict) and att.get("type") == "video_clip":
                transcript = att.get("transcript", "")
                if transcript:
                    media_transcripts.append(f"[视频通话] {transcript}")
                if is_kept:
                    non_media_atts.append(att.get("url", ""))
            else:
                non_media_atts.append(att)
        if media_transcripts:
            vt = "\n".join(media_transcripts)
            orig = msg["content"].strip() if msg.get("content") else ""
            msg["content"] = vt + (f"\n{orig}" if orig else "")
        if non_media_atts:
            msg["attachments"] = non_media_atts
        else:
            msg.pop("attachments", None)


# ══════════════════════════════════════════════════
#  群聊工具指令处理
# ══════════════════════════════════════════════════

async def _chatroom_sys_msg(room_id: str, text: str, _q: asyncio.Queue, after_msg_id: str = None, *, model_context: bool = True):
    """在聊天室中插入系统消息气泡"""
    now = time.time()
    msg_id = f"cm_{time.time_ns()}_sys"
    order_atts = [{"type": "system_model_context"}] if model_context else []
    if after_msg_id:
        order_atts.append({"type": "system_notice_order", "after_msg_id": after_msg_id})
    att_json = json.dumps(order_atts, ensure_ascii=False) if order_atts else "[]"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, room_id, "system", text, now, att_json),
        )
        await db.commit()
    msg = {"id": msg_id, "room_id": room_id, "sender": "system", "content": text, "created_at": now, "attachments": order_atts}
    if _q is not None:
        await _q.put({"type": "system_msg", "message": msg})
    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": msg})
    return msg


async def _chatroom_action_notice(room_id: str, text: str, queue: asyncio.Queue, msg_id: str) -> None:
    """Display only, without changing action gating or model context."""
    try:
        await _chatroom_sys_msg(room_id, text, queue, after_msg_id=msg_id, model_context=False)
    except Exception as error:
        print(f"[ActionNotice] status unavailable: {type(error).__name__}")


async def _append_system_message_attachment(
    room_id: str,
    msg_id: str,
    attachment: dict | None,
) -> dict | None:
    if not room_id or not msg_id or not attachment:
        return None
    async with get_db() as db:
        cur = await db.execute(
            """
            SELECT content, created_at, attachments
            FROM chatroom_messages
            WHERE id=? AND room_id=? AND sender='system'
            """,
            (msg_id, room_id),
        )
        row = await cur.fetchone()
        if not row:
            return None
        try:
            attachments = json.loads(row[2] or "[]")
        except (TypeError, json.JSONDecodeError):
            attachments = []
        if not isinstance(attachments, list):
            attachments = []
        if attachment not in attachments:
            attachments.append(attachment)
            await db.execute(
                "UPDATE chatroom_messages SET attachments=? WHERE id=? AND room_id=?",
                (
                    json.dumps(attachments, ensure_ascii=False),
                    msg_id,
                    room_id,
                ),
            )
            await db.commit()
    msg = {
        "id": msg_id,
        "room_id": room_id,
        "sender": "system",
        "content": row[0],
        "created_at": row[1],
        "attachments": attachments,
    }
    await broadcast_synced(
        manager,
        {"type": "chatroom_msg_updated", "data": msg},
    )
    return msg


async def _complete_chatroom_memory_search_status(
    room_id: str, msg_id: str, speaker: str
) -> None:
    if not room_id or not msg_id:
        return
    content = _chatroom_memory_completed_text(speaker)
    async with get_db() as db:
        await db.execute(
            "UPDATE chatroom_messages SET content=? WHERE id=? AND room_id=? AND sender='system'",
            (content, msg_id, room_id),
        )
        cur = await db.execute(
            "SELECT created_at, attachments FROM chatroom_messages WHERE id=? AND room_id=? AND sender='system'",
            (msg_id, room_id),
        )
        row = await cur.fetchone()
        await db.commit()
    if not row:
        return
    try:
        attachments = json.loads(row[1] or "[]")
    except (TypeError, json.JSONDecodeError):
        attachments = []
    msg = {
        "id": msg_id,
        "room_id": room_id,
        "sender": "system",
        "content": content,
        "created_at": row[0],
        "attachments": attachments,
    }
    await broadcast_synced(
        manager,
        {"type": "chatroom_msg_updated", "data": msg},
    )


def _name_for_identity(identity: str) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    if identity in seat_chat.SEAT_ACTORS:
        return actors_registry.display_name(identity)
    return {"user": user_name, "aion": ai_name, "connor": connor_name}.get(identity, identity)


def _is_ai_sender(sender: str) -> bool:
    """小克、Lucien、座位 3～6 说的话都是 AI 说的（别把狗蛋的话当成小猫说的）。"""
    return sender in ("aion", "connor") or sender in seat_chat.SEAT_ACTORS


def _seat_name_map() -> dict[str, str]:
    return {seat: actors_registry.display_name(seat) for seat in seat_chat.SEAT_ACTORS}


def _prefix_for_sender(sender: str) -> str:
    if sender in ("aion", "connor"):
        return f"[{_name_for_identity(sender)}] "
    return ""


async def _save_main_memory_from_chatroom(room_id: str, msg_id: str, content: str) -> dict:
    """Save an Aion-authored chatroom MEMORY command into the main Aion memory table."""
    mem_now = time.time()
    mem_id = f"mem_{int(mem_now * 1000)}"
    vec = await get_embedding(content)
    async with get_db() as mem_db:
        await mem_db.execute(
            "INSERT INTO memories "
            "(id, content, type, created_at, source_conv, embedding, keywords, importance, "
            "source_start_ts, source_end_ts, unresolved, source_msg_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mem_id, content, "重要事件", mem_now, f"chatroom:{room_id}",
                _pack_embedding(vec) if vec else None, "", 0.5,
                None, None, 0, msg_id,
            ),
        )
        await mem_db.commit()
    return {
        "id": mem_id,
        "content": content,
        "type": "重要事件",
        "created_at": mem_now,
        "keywords": "",
        "importance": 0.5,
        "source_start_ts": None,
        "source_end_ts": None,
        "source_msg_id": msg_id,
        "memory_kind": memory_kind_for_type("重要事件"),
        "memory_kind_label": memory_kind_label("重要事件"),
    }


def _render_recent_room_messages_for_ai(msgs: list[dict]) -> list[dict]:
    """把聊天室临时上下文渲染为带说话人名字和精确时间 meta 的历史记录。

    这里不要把 Aion/Connor 的历史发言渲染成 assistant 消息，否则模型在监控/动态等
    二次回复里容易把输入误当成多人剧本，继续输出 [Aion]/[Connor] 前缀。
    """
    recent = []
    for m in msgs:
        sender = m.get("sender", "")
        if sender == "system":
            continue
        name = "系统事件" if sender == "system" else _name_for_identity(sender)
        text = f"历史消息 - {name}：{m.get('content') or ''}"
        content = append_message_meta(text, m.get("created_at"), "聊天室")
        recent.append({"role": "user", "content": content})
    return recent


async def _get_room_type(room_id: str) -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
    return row["type"] if row else ""


async def _get_or_create_aion_private_conv() -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id FROM conversations ORDER BY updated_at DESC LIMIT 1")
        row = await cur.fetchone()
        if row:
            return row["id"]

        now = time.time()
        conv_id = f"conv_{time.time_ns()}"
        await db.execute(
            "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?,?,?,?,?)",
            (conv_id, "悄悄话", DEFAULT_MODEL, now, now),
        )
        await db.commit()

    conv = {"id": conv_id, "title": "悄悄话", "model": DEFAULT_MODEL, "created_at": now, "updated_at": now}
    await manager.broadcast({"type": "conv_created", "data": conv})
    return conv_id


async def _send_aion_private_whisper(content: str):
    content = content.strip()
    if not content:
        return

    conv_id = await _get_or_create_aion_private_conv()
    now = time.time()
    msg_id = f"msg_{time.time_ns()}_whisper"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "assistant", content, now, "[]"),
        )
        await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conv_id))
        await db.commit()

    msg = {"id": msg_id, "conv_id": conv_id, "role": "assistant", "content": content, "created_at": now, "attachments": []}
    await broadcast_synced(manager, {"type": "msg_created", "data": msg})


async def _get_or_create_connor_private_room() -> str:
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # Lucien 的私聊可能有好几个窗口：去她最近说话的那个；她还没说过话才按最近更新的
        cur = await db.execute(
            "SELECT r.id FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
            "WHERE r.type = 'connor_1v1' AND m.sender = 'user' ORDER BY m.created_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
        if not row:
            cur = await db.execute(
                "SELECT id FROM chatroom_rooms WHERE type = 'connor_1v1' ORDER BY updated_at DESC LIMIT 1"
            )
            row = await cur.fetchone()
        if row:
            return row["id"]

        now = time.time()
        room_id = f"cr_{time.time_ns()}"
        connor_name = _name_for_identity("connor")
        title = f"和 {connor_name} 私聊"
        await db.execute(
            "INSERT INTO chatroom_rooms (id, title, type, aion_persona, connor_persona, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (room_id, title, "connor_1v1", "", "", now, now),
        )
        await db.commit()

    room = {
        "id": room_id, "title": title, "type": "connor_1v1",
        "aion_persona": "", "connor_persona": "",
        "context_minutes": 30, "ai_chat_rounds": 1,
        "created_at": now, "updated_at": now, "message_count": 0,
    }
    await manager.broadcast({"type": "chatroom_room_created", "data": room})
    return room_id


async def _get_or_create_seat_room(actor: str) -> str:
    """座位 3～6 的私聊房间（每位一个），自主活动等后台消息发到这里。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id FROM chatroom_rooms WHERE type=? AND actor=? ORDER BY updated_at DESC LIMIT 1",
            (seat_chat.SEAT_ROOM_TYPE, actor),
        )
        row = await cur.fetchone()
    if row:
        return row["id"]
    room = await create_room(RoomCreate(title="", type=seat_chat.SEAT_ROOM_TYPE, actor=actor))
    return room["id"]


async def _send_connor_private_whisper(content: str):
    content = content.strip()
    if not content:
        return

    private_room_id = await _get_or_create_connor_private_room()
    await _save_msg(private_room_id, "connor", content, msg_id=f"cm_{time.time_ns()}_w")


async def _send_private_whisper(who_identity: str, content: str):
    if who_identity == "connor":
        await _send_connor_private_whisper(content)
    elif who_identity in seat_chat.SEAT_ACTORS:
        content = content.strip()
        if content:
            await _save_msg(await _get_or_create_seat_room(who_identity), who_identity, content,
                            msg_id=f"cm_{time.time_ns()}_w")
    else:
        await _send_aion_private_whisper(content)


async def _process_outing(text: str, actor: str, room_id: str, queue, msg_id: str, allowed: bool) -> str:
    """[出门:…]：系统叫醒、环境音、AI 之间接话只清除，不执行。"""
    from routes.mcp_tools import process_outing_commands

    async def notify(message: str) -> None:
        await _chatroom_sys_msg(room_id, message, queue, after_msg_id=msg_id)
    if text and "签名" in text:
        import self_sign
        text = self_sign.process(text, actor, allowed=allowed)
    if text and "看看" in text:
        import world_window

        async def deliver(reply: str, photos: list[str]) -> None:
            await _save_msg(room_id, actor, reply, attachments=photos or None, auto_tts=False)

        async def recent() -> list[dict]:
            return _render_recent_room_messages_for_ai(await _load_followup_messages(room_id, limit=10))
        text = world_window.process(text, actor, allowed=allowed, deliver=deliver, notify=notify, recent=recent)
    if not text or "出门" not in text:
        return text
    reply_room = ""  # 群里叫去的回群里讲；私聊房间走 go_out 原来的私聊
    try:
        async with get_db() as db:
            row = await (await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
        reply_room = room_id if row and row[0] == "group" else ""
    except Exception as error:
        print(f"[CHATROOM] 出门：读房间类型失败，回来发私聊: {type(error).__name__}")
    return await process_outing_commands(text, actor, allowed=allowed, notify=notify, reply_room=reply_room)


async def _turtle_soup(room_id: str, sender: str, text: str, _q: asyncio.Queue, *, can_start: bool = False) -> bool:
    """全家海龟汤：开局以后，群里以「问」「猜：」开头的行转给 4399 的裁判，汤主的回答发回群里。
    只有小猫在群聊房间里能开局；出错只记类型，不影响后面的回复。"""
    if not text:
        return False
    try:
        import turtle_soup
        if not turtle_soup.active(room_id):
            if not (can_start and turtle_soup.wants_start(text)) or await _get_room_type(room_id) != "group":
                return False

        async def post(message: str) -> None:
            await _chatroom_sys_msg(room_id, message, _q)
        return await turtle_soup.on_message(room_id, sender, _name_for_identity(sender), text, post, can_start=can_start)
    except Exception as error:
        print(f"[TURTLE] 群聊转发失败: {type(error).__name__}")
        return False


async def _process_chatroom_commands(
    full_text: str,
    room_id: str,
    who: str,
    msg_id: str,
    _q: asyncio.Queue,
    *,
    user_text: str = "",
    allow_outing: bool = True,
) -> tuple[str, dict]:
    """处理 AI 回复中的工具指令，执行副作用，返回 (清理后的文本, 触发的后续动作信息)。
    who: 内部身份 aion 或 connor"""
    from ws import manager as ws_manager
    triggered = {}  # 收集需要后续处理的动作
    who_identity = "connor" if who.lower() == "connor" else "aion"
    who_label = _name_for_identity(who_identity)
    from music_actions import process as process_music_playlists
    full_text = await process_music_playlists(full_text, actor=who_identity, source_type="chatroom",
                                              source_id=room_id, message_id=msg_id, actor_name=who_label)

    # 自己开 / 停巡逻：放最前面，下面翻记录那一步会提前返回
    full_text, patrol_notices = patrol_control.process(full_text, who_identity)
    for patrol_notice in patrol_notices:
        await _chatroom_sys_msg(room_id, patrol_notice, _q, after_msg_id=msg_id)
    if patrol_notices:
        triggered["patrol"] = True  # 只写了巡逻指令时不存一条空消息

    full_text, ability_help_keys = extract_ability_help_requests(full_text)
    if ability_help_keys:
        triggered["ability_help"] = {
            "keys": ability_help_keys[:2],
            "original_question": user_text,
        }
        return full_text.strip(), triggered

    memory_clean_text, memory_requests = _chatroom_memory_search_parse(full_text)
    if memory_requests:
        notice = await _chatroom_sys_msg(
            room_id, _chatroom_memory_status_text(who_identity), _q
        )
        triggered["memory_search"] = {
            "requests": memory_requests,
            "original_question": user_text,
            "system_msg_id": notice["id"],
        }
        return memory_clean_text.strip(), triggered

    full_text, supervision_command = await queue_app_supervision_reply_command(
        full_text,
        source_message_id=msg_id,
        role_id=who_identity,
        source_kind="chatroom",
        source_ref=room_id,
    )
    if supervision_command:
        triggered["app_supervision_command"] = supervision_command
        await broadcast_app_supervision_command(supervision_command)

    full_text, _lounge_visits = await handle_lounge_visit_commands(
        full_text,
        actor_id=who_identity,
        user_text=user_text,
        start_visit=lambda actor_id, friend_id, topic: _start_chatroom_lounge_visit(
            actor_id,
            friend_id,
            topic,
            room_id=room_id,
            msg_id=msg_id,
            queue=_q,
        ),
    )

    # ── 私聊里「去群里说」：只在 Lucien 私聊（connor_1v1）生效 ──
    if (who_identity == "connor" and group_post.GROUP_POST_CMD_PATTERN.search(full_text)
            and await _get_room_type(room_id) == "connor_1v1"):  # 有这条指令才查房间
        full_text = await group_post.process(full_text, "connor")

    # ── 群聊悄悄话：只在 group 房间生效，内容投递到各自私聊窗口 ──
    private_whispers = PRIVATE_WHISPER_CMD_PATTERN.findall(full_text)
    if private_whispers:
        full_text = PRIVATE_WHISPER_CMD_PATTERN.sub("", full_text)
        if await _get_room_type(room_id) == "group":
            for whisper_text in private_whispers:
                try:
                    await _send_private_whisper(who_identity, whisper_text)
                    print(f"[CHATROOM_WHISPER] {who_label} -> private: {whisper_text[:80]}")
                except Exception as e:
                    print(f"[CHATROOM_WHISPER] 发送失败: {e}")

    # ── 微信消息：隐藏本地指令，插入系统记录，并交给微信发送出口 ──
    async def _save_wechat_system(system_text: str):
        await _chatroom_sys_msg(room_id, system_text, _q, after_msg_id=msg_id)

    full_text, wechat_messages = await process_wechat_outbound_commands(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        sender=who_identity,
        source_msg_id=msg_id,
        save_system_message=_save_wechat_system,
        send_wechat_message=dispatch_wechat_message,
        record_route=record_wechat_route,
    )
    if wechat_messages:
        triggered["wechat_messages"] = wechat_messages

    async def _save_pat_event(message):
        await _q.put({"type": "system_msg", "message": message})

    full_text = await process_pat_commands(
        full_text, source_type="chatroom", source_id=room_id,
        sender=who_identity, source_msg_id=msg_id, on_saved=_save_pat_event,
    )
    full_text = await process_note_commands(full_text, who_identity)
    if allow_outing and mcp_policy.OUTING_CMD_PATTERN.search(full_text or ""):
        triggered["outing"] = True
    full_text = await _process_outing(full_text, who_identity, room_id, _q, msg_id, allow_outing)
    full_text = await process_band_vibration(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        source_msg_id=msg_id,
        sender=who_identity,
    )
    full_text = await process_hug_pillow_commands(
        full_text,
        source_type="chatroom",
        source_id=room_id,
        source_msg_id=msg_id,
        sender=who_identity,
        sender_name=who_label,
        save_system_message=lambda text: _chatroom_sys_msg(
            room_id, text, _q, after_msg_id=msg_id
        ),
    )

    # ── 点歌 ──
    from netease_account import load as music_account_config
    music_generation=music_account_config()["generation"]
    music_matches = MUSIC_CMD_PATTERN.findall(full_text)
    music_cards = []
    if music_matches:
        for keyword in music_matches[:3] if is_capability_enabled("music") else []:
            if not is_capability_enabled("music"):
                music_cards.clear()
                break
            keyword = keyword.strip()
            try:
                results = await asyncio.to_thread(search_songs, keyword, limit=5)
                if results:
                    song = results[0]
                    song["audio_url"] = await asyncio.to_thread(get_audio_url, song["id"])
                    song["candidates"] = results[1:4]
                    if not is_capability_enabled("music"):
                        music_cards.clear()
                        break
                    music_cards.append(song)
            except Exception:
                pass
        full_text = MUSIC_CMD_PATTERN.sub("", full_text)

    if music_cards and is_capability_enabled("music"):
        parts = [f"《{s['name']}》- {s['artist']}" for s in music_cards]
        await _chatroom_sys_msg(room_id, f"🎵 {who_label}点了一首{' / '.join(parts)}", _q, after_msg_id=msg_id)
    if music_cards and is_capability_enabled("music"):
        music_data = {"type": "music", "msg_id": msg_id, "cards": music_cards, "autoplay": True}
        triggered["music_cards"] = music_cards
        await _q.put(music_data)
        await ws_manager.broadcast({"type": "music", "data": {**music_data, "source": "chatroom"}})
        for song in music_cards:
            try:
                await record_music_request(
                    song,
                    requester_identity=who_identity,
                    requester_name=who_label,
                    source_type="chatroom",
                    source_id=room_id,
                    source_message_id=msg_id, account_generation=music_generation,
                )
            except Exception as exc:
                print(f"[music_station] 聊天室点歌记录失败: {exc}")

    # ── 日程/闹钟（先检测指令生成系统消息，再交给 schedule 模块处理） ──
    for match in ALARM_CMD.finditer(full_text):
        try:
            raw_dt, content = match.group(1), match.group(2)
            dt = _parse_dt(raw_dt)
            if dt and content.strip() and not _is_schedule_time_stale(dt):
                await _chatroom_sys_msg(room_id, f"⏰ 【{who_label}】设定了闹铃：{dt.replace('T', ' ')}，内容：{content.strip()}", _q, after_msg_id=msg_id)
        except Exception:
            pass
    for match in REMINDER_CMD.finditer(full_text):
        try:
            raw_dt, content = match.group(1), match.group(2)
            dt = _parse_dt(raw_dt)
            if dt and content.strip() and not _is_schedule_time_stale(dt):
                await _chatroom_sys_msg(room_id, f"📅 【{who_label}】设定了日程：{dt.replace('T', ' ')}，内容：{content.strip()}", _q, after_msg_id=msg_id)
        except Exception:
            pass
    for match in MONITOR_CMD.finditer(full_text):
        try:
            raw_dt, content = match.group(1), match.group(2)
            dt = _parse_dt(raw_dt)
            if dt and content.strip() and not _is_schedule_time_stale(dt):
                await _chatroom_sys_msg(room_id, f"👀 【{who_label}】设定了监督：{dt.replace('T', ' ')}，内容：{content.strip()}", _q, after_msg_id=msg_id)
        except Exception:
            pass
    _origin = "connor" if who.lower() == "connor" else "aion"
    full_text = await process_schedule_commands(full_text, None, origin=_origin, origin_room_id=room_id)

    # ── 智能家居 ──
    from routes.chat import _process_home_commands
    full_text = await _process_home_commands(full_text)

    full_text, luckin_results = await handle_luckin_commands(full_text)
    if luckin_results:
        luckin_atts = luckin_payment_attachments(luckin_results)
        if luckin_atts:
            triggered["luckin_payment"] = luckin_atts
        if any(item.get("ok") for item in luckin_results):
            await _chatroom_sys_msg(room_id, f"{who_label}创建了瑞幸咖啡订单，等待支付确认", _q, after_msg_id=msg_id)
        else:
            await _chatroom_sys_msg(room_id, f"{who_label}的瑞幸咖啡下单未完成", _q, after_msg_id=msg_id)

    # ── 查岗 ──
    cam_triggered = CAM_CHECK_CMD in full_text
    if cam_triggered:
        full_text = full_text.replace(CAM_CHECK_CMD, "")
        cam_notice = await _chatroom_sys_msg(
            room_id,
            f"📷 {who_label}查看了监控",
            _q,
            after_msg_id=msg_id,
        )
        triggered["cam_check"] = cam_notice["id"]

    # ── 查看动态 ──
    activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
    if activity_match:
        try:
            activity_n = int(activity_match.group(1))
        except (ValueError, IndexError):
            activity_n = 6
        activity_n = max(1, min(12, activity_n)) if activity_n > 0 else 6
        full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text)
        await _chatroom_sys_msg(room_id, f"📊 {who_label}查看了用户动态", _q, after_msg_id=msg_id)
        triggered["activity"] = activity_n

    # ── 联网搜索 / 网页读取 ──
    web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
    web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
    if web_search_matches or web_extract_matches:
        full_text = clean_web_command_text(full_text)
        web_search_matches, web_extract_matches = allowed_web_commands(web_search_matches, web_extract_matches)
        if web_search_matches or web_extract_matches:
            await _chatroom_sys_msg(
                room_id,
                format_web_system_message(who_label, web_search_matches, web_extract_matches),
                _q,
                after_msg_id=msg_id,
            )
            triggered["web_search"] = {"searches": web_search_matches, "extracts": web_extract_matches}

    # ── MOMENT (朋友圈) ──
    moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
    if moment_matches:
        full_text = MOMENT_CMD_PATTERN.sub("", full_text)
        for mt_content, mt_reply in moment_matches[:1] if is_capability_enabled("moment") else []:  # 每条回复最多 1 条
            mt_content = mt_content.strip()[:800]
            if mt_content:
                try:
                    mt_now = time.time()
                    mt_id = f"mt_{int(mt_now*1000)}"
                    # who 是显示名，需要转为内部标识
                    author = "connor" if who.lower() == "connor" else "aion"
                    expect = 1 if mt_reply == "true" else 0
                    async with get_db() as mt_db:
                        await mt_db.execute(
                            "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) VALUES (?,?,?,?,?,?,?)",
                            (mt_id, author, mt_content, f"chatroom:{room_id}", msg_id, expect, mt_now)
                        )
                        await mt_db.commit()
                    mt_data = {"type": "moment_new", "data": {
                        "id": mt_id, "author": author, "content": mt_content,
                        "expect_reply": expect, "created_at": mt_now,
                        "comments": [], "reactions": [],
                    }}
                    await _q.put(mt_data)
                    await broadcast_synced(ws_manager, mt_data)
                    from moment_feed import notify_family
                    await notify_family(author, room_id=room_id, msg_id=msg_id, queue=_q)
                    triggered["moment"] = True
                    from routes.moments import post_reply_task
                    mt_task = post_reply_task(mt_content, mt_id, author, bool(expect))
                    if mt_task is not None:
                        spawn_generation_task(mt_task)
                except Exception as e:
                    print(f"[CHATROOM_MOMENT] 发布失败: {e}")

    # Legacy Aion/Connor notes were stored locally with member ownership.
    # Preserve that ownership in Hub; never convert these to shared facts.
    memory_matches = MEMORY_CMD_PATTERN.findall(full_text)
    if memory_matches:
        full_text = MEMORY_CMD_PATTERN.sub("", full_text)
        if is_capability_enabled("memory_write"):
            triggered["private_remember"] = [m.strip() for m in memory_matches if m.strip()]

    # ── 许愿池 ──
    wish_matches = WISH_CMD_PATTERN.findall(full_text)
    if wish_matches:
        full_text = WISH_CMD_PATTERN.sub("", full_text)
        try:
            from wish_pool import create_wish
            for wish_content in wish_matches:
                wish_content = wish_content.strip()
                if not wish_content:
                    continue
                await create_wish(
                    author=who_identity,
                    content=wish_content,
                    visibility="shared",
                    origin="chat_command",
                    source_type="chatroom_command",
                    source_ref=f"{room_id}:{msg_id}",
                )
                print(f"[CHATROOM_WISH] {who_label}: {wish_content[:80]}")
        except Exception as e:
            print(f"[CHATROOM_WISH] 许愿失败: {e}")

    # ── POI 搜索 ──
    poi_matches = POI_SEARCH_PATTERN.findall(full_text)
    if poi_matches:
        full_text = POI_SEARCH_PATTERN.sub("", full_text)
        triggered["poi"] = poi_matches
        await _chatroom_action_notice(room_id, f"📍 {who_label}正在搜索附近……", _q, msg_id)

    # ── 玩具 ──
    from svakom_ai import process_commands as process_svakom_commands
    full_text = await process_svakom_commands(full_text, msg_id, room_id=room_id)
    from ankni_ai import process_commands as process_ankni_commands
    full_text = await process_ankni_commands(full_text, msg_id, room_id=room_id)
    toy_matches = TOY_CMD_PATTERN.findall(full_text) if allow_legacy_toy() else []
    full_text = TOY_CMD_PATTERN.sub("", full_text)
    if toy_matches and allow_legacy_toy():
        full_text = TOY_CMD_PATTERN.sub("", full_text)
        triggered["toy_commands"] = toy_matches
        toy_data = {"type": "toy_command", "commands": toy_matches, "msg_id": msg_id, "epoch": toy_selection_state()["epoch"]}
        await _q.put(toy_data)
        await ws_manager.broadcast({"type": "toy_command", "data": toy_data})

    # ── 桌宠 ──
    pet_matches = PET_CMD_PATTERN.findall(full_text)
    if pet_matches:
        full_text = PET_CMD_PATTERN.sub("", full_text)
        await ws_manager.broadcast({"type": "pet_command", "data": {"action": pet_matches[-1].lower()}})

    # ── 钱包转账（AI 侧） ──
    transfer_matches = TRANSFER_CMD_PATTERN.findall(full_text)
    for t_recipient, t_amount_str in transfer_matches:
        try:
            t_val = float(t_amount_str)
            if t_val > 0:
                if who.lower() == "connor":
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"cwt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'connor_wallet_ai', -t_val, f'{who_label}转账给用户 {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await ws_manager.broadcast({"type": "connor_wallet_update"})
                    print(f"[CONNOR_WALLET] {who_label} 转账: -{t_val}元")
                elif who.lower() == "aion":
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"wt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'wallet_ai', -t_val, f'{who_label}转账给用户 {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await ws_manager.broadcast({"type": "wallet_update"})
                    print(f"[WALLET] {who_label} 转账: -{t_val}元")
        except (ValueError, Exception):
            pass

    # ── 图片生成 ──
    selfie_match = SELFIE_CMD_PATTERN.search(full_text)
    draw_match = DRAW_CMD_PATTERN.search(full_text)
    if selfie_match:
        triggered["image_gen"] = {"prompt": selfie_match.group(1).strip(), "is_selfie": True}
        full_text = SELFIE_CMD_PATTERN.sub("", full_text)
    elif draw_match:
        triggered["image_gen"] = {"prompt": draw_match.group(1).strip(), "is_selfie": False}
        full_text = DRAW_CMD_PATTERN.sub("", full_text)
    if triggered.get("image_gen"):
        await _chatroom_action_notice(
            room_id, f"📸 {who_label}在拍照……" if selfie_match else f"🎨 {who_label}在画图……", _q, msg_id)

    # ── 视频通话 ──
    song_match = SONG_CMD_PATTERN.search(full_text)
    if song_match:
        song_prompt = None
        if SETTINGS.get("song_gen_enabled", False):
            prompt = song_match.group(1).strip()
            if prompt:
                triggered["song_gen"] = {"prompt": prompt}
                song_prompt = prompt
        full_text = SONG_CMD_PATTERN.sub("", full_text)
        if song_prompt:
            full_text = clean_song_visible_reply(full_text)

    if VIDEO_CALL_CMD in full_text:
        full_text = full_text.replace(VIDEO_CALL_CMD, "")

    # 清理 META 标签
    full_text = META_TAG_PATTERN.sub("", full_text)

    full_text = await process_widget_control_commands(full_text, who_identity)
    return _visible_chatroom_text(full_text), triggered


async def _start_chatroom_lounge_visit(
    actor_id: str,
    friend_id: str,
    topic: str,
    *,
    room_id: str,
    msg_id: str,
    queue: asyncio.Queue,
) -> str:
    """Start only an enabled friend owned by the chatroom reply's real actor."""
    from lounge_visit import LoungeVisitCoordinator
    from lounge_visit_reporting import publish_outbound_report
    from lounge_visit_status import (
        create_chatroom_status,
        downgrade_status,
        remove_status,
    )
    from mcp_client import mcp_manager
    from routes.lounge_friends import (
        compose_lounge_message,
        configured_actors,
        friend_store,
        lounge_repository_provider,
    )

    try:
        friend = friend_store.get_owned(actor_id, friend_id)
    except KeyError:
        return ""
    if not is_chat_visit_friend_allowed(friend) or not topic:
        return ""

    def actor_name(known_actor_id: str) -> str:
        return next(
            (
                actor["display_name"]
                for actor in configured_actors()
                if actor["id"] == known_actor_id
            ),
            "",
        )

    status_handle = None
    try:
        async with get_db() as db:
            status_handle, status_message = await create_chatroom_status(
                db,
                room_id,
                actor_name(actor_id),
                friend.display_name,
                msg_id,
            )
        await queue.put({"type": "system_msg", "message": status_message})
        await broadcast_synced(
            manager, {"type": "chatroom_msg_created", "data": status_message}
        )
    except Exception:
        status_handle = None

    async def run() -> None:
        report_message = None
        try:
            async with lounge_repository_provider() as repository:
                result = await LoungeVisitCoordinator(
                    friend_store,
                    repository,
                    mcp_manager,
                    actor_name_resolver=actor_name,
                ).run_visit(actor_id, friend_id, "chat", topic, compose_lounge_message)
                report_message = await publish_outbound_report(
                    actor_id,
                    friend.display_name,
                    result,
                    repository,
                    status_id=status_handle.status_id if status_handle else "",
                )
        except Exception:
            report_message = None
        if status_handle is None:
            return
        try:
            async with get_db() as db:
                if report_message:
                    removed = await remove_status(db, status_handle)
                    if removed:
                        await broadcast_synced(
                            manager,
                            {
                                "type": "chatroom_msg_deleted",
                                "data": {
                                    "id": status_handle.message_id,
                                    "room_id": status_handle.scope_id,
                                },
                            },
                        )
                else:
                    updated = await downgrade_status(db, status_handle)
                    if updated:
                        await broadcast_synced(
                            manager,
                            {"type": "chatroom_msg_updated", "data": updated},
                        )
        except Exception:
            pass

    spawn_generation_task(run())
    return friend.id


def _toy_attachments_from_triggered(triggered: dict) -> list[dict]:
    commands = triggered.get("toy_commands") or []
    if not commands:
        return []
    return [{"type": "toy", "commands": commands}]


def _music_attachments_from_triggered(triggered: dict) -> list[dict]:
    cards = triggered.get("music_cards") or []
    if not cards:
        return []
    attachments = []
    for song in cards:
        if not isinstance(song, dict):
            continue
        item = {
            "type": "music",
            "id": song.get("id"),
            "name": song.get("name", ""),
            "artist": song.get("artist", ""),
            "album": song.get("album", ""),
            "cover": song.get("cover", ""),
        }
        if song.get("audio_url"):
            item["audio_url"] = song.get("audio_url")
        candidates = []
        for candidate in song.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            candidates.append({
                "id": candidate.get("id"),
                "name": candidate.get("name", ""),
                "artist": candidate.get("artist", ""),
                "album": candidate.get("album", ""),
                "cover": candidate.get("cover", ""),
            })
        if candidates:
            item["candidates"] = candidates
        attachments.append(item)
    return attachments


def _luckin_attachments_from_triggered(triggered: dict) -> list[dict]:
    attachments = triggered.get("luckin_payment") or []
    return [item for item in attachments if isinstance(item, dict)]


# ══════════════════════════════════════════════════
#  群聊工具指令后续动作（异步执行）
# ══════════════════════════════════════════════════

async def _queue_legacy_private_remember(triggered: dict, room_id: str, actor: str,
                                         msg_id: str, queue: asyncio.Queue, *, success: bool) -> None:
    notes = triggered.pop("private_remember", [])
    if not success or not notes or actor not in ("aion", "connor"):
        return
    try:
        outcome = {}
        queued = memory_hub_bridge.schedule_remember(
            actor, [{"content": note, "room": "social", "importance": 0.5} for note in notes],
            request_key=msg_id, outcome=outcome, private=True)
        notices = []
        if queued:
            notices.append(f"💾 {_name_for_identity(actor)}有 {len(queued)} 条私人记忆已排队，等待记忆库确认。")
        if outcome.get("failed"):
            notices.append("有想记的事未能排队，本次没有确认保存。")
        if notices:
            await _chatroom_sys_msg(room_id, " ".join(notices), queue, after_msg_id=msg_id)
    except Exception:
        print("[CHATROOM_MEMORY] 私人记忆未获确认")


def _fire_chatroom_followups(triggered: dict, room_id: str, sender: str, model_key: str, trigger_msg_id: str | None = None):
    """根据 _process_chatroom_commands 返回的 triggered dict，启动异步后续任务"""
    if triggered.get("cam_check"):
        spawn_generation_task(
            _chatroom_cam_check(
                room_id,
                sender,
                model_key,
                system_msg_id=str(triggered["cam_check"]),
            )
        )
    if triggered.get("activity"):
        spawn_generation_task(_chatroom_activity_check(room_id, sender, model_key, triggered["activity"]))
    if triggered.get("poi"):
        spawn_generation_task(_chatroom_poi_check(room_id, sender, model_key, triggered["poi"]))
    if triggered.get("web_search"):
        spawn_generation_task(_chatroom_web_search(room_id, sender, model_key, triggered["web_search"]))
    if triggered.get("ability_help"):
        spawn_generation_task(
            _chatroom_ability_help(
                room_id, sender, model_key, triggered["ability_help"]
            )
        )
    if triggered.get("memory_search"):
        spawn_generation_task(
            _chatroom_memory_search(
                room_id, sender, model_key, triggered["memory_search"]
            )
        )
    if triggered.get("image_gen"):
        ig = triggered["image_gen"]
        spawn_generation_task(_chatroom_image_gen(room_id, sender, ig["prompt"], ig["is_selfie"]))
    if triggered.get("song_gen"):
        sg = triggered["song_gen"]
        spawn_generation_task(_chatroom_song_gen(room_id, sender, sg["prompt"], trigger_msg_id))


async def _broadcast_chatroom_ai_status(room_id: str, sender: str, text: str):
    await manager.broadcast({
        "type": "chatroom_ai_status",
        "data": {"room_id": room_id, "sender": sender, "text": text},
    })


async def _chatroom_cam_check(
    room_id: str,
    sender: str,
    model_key: str,
    delay: float = 5.0,
    system_msg_id: str = "",
    *,
    pinned: dict | None = None,
):
    """聊天室版监控查看：播放提示音 → 延迟截图 → AI 追加回复到聊天室"""
    if sender in seat_chat.SEAT_ACTORS and not _seat_still_ready(sender, model_key):
        return  # 座位已停用 / 没人设 / 换了模型：这次不接着说
    if pinned is None and sender in seat_chat.SEAT_ACTORS:  # 座位：在任何等待之前固定线路
        from config import model_snapshot
        pinned = model_snapshot(model_key)
    from config import load_worldbook, SETTINGS
    from camera import cam, build_monitor_alert_data

    # 播放摄像头调起提示音，给用户反应时间
    await manager.broadcast({
        "type": "monitor_alert",
        "data": build_monitor_alert_data("监控查看"),
    })
    if cam.cfg.get("active_source", "local") != "phone":
        await asyncio.sleep(delay)

    await _broadcast_chatroom_ai_status(room_id, sender, "正在获取监控画面...")

    from camera import acquire_monitor_image, save_monitor_camera_snapshot, save_monitor_screenshot
    import jasper_agent_client as native
    native_visual=sender=="ai3" and native.is_native_route(model_key)
    image_result = await acquire_monitor_image(
        "ai_cam_check",
        force_pc_screen=not native_visual,
        **({"phone_only":True} if native_visual else {}),
    )
    snapshot_attachment = save_monitor_camera_snapshot(
        image_result.camera_jpeg,
        "chatroom_cam_check",
    )
    if system_msg_id:
        if snapshot_attachment:
            await _append_system_message_attachment(
                room_id,
                system_msg_id,
                snapshot_attachment,
            )
    else:
        system_atts = [{"type": "system_model_context"}]
        if snapshot_attachment:
            system_atts.append(snapshot_attachment)
        notice = await _save_msg(
            room_id,
            "system",
            f"📷 {_name_for_identity(sender)}查看了监控" if snapshot_attachment else f"📷 {_name_for_identity(sender)}本次未取得监控画面",
            attachments=system_atts,
            auto_tts=False,
        )
        system_msg_id = notice["id"]
    jpg_bytes = image_result.jpeg
    frame_source = image_result.source
    fname = None
    if jpg_bytes:
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"cam_check_phone_{time.time_ns()}.jpg" if native_visual else f"cam_check_{ts}_{time.time_ns()}.jpg"
        save_monitor_screenshot(jpg_bytes, fname)

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")

    # 获取聊天室最近消息作为上下文
    msgs = await _load_followup_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    cam_prompt = (
        f"你刚才想看看{user_name}在干什么，这是系统抓取的实时监控画面。"
        f"画面可能包含摄像头、电脑屏幕和手机屏幕；如果没有摄像头画面，就只根据电脑/手机屏幕内容说明设备使用情况，不要推断身体位置。"
        f"请根据画面内容，自然地描述你看到的情况并和{user_name}互动。"
        f"不需要再说\"让我看看\"之类的话，直接说你看到了什么。"
    )
    if frame_source == "device":
        cam_prompt += "本次没有可用摄像头画面，系统改用电脑屏幕和/或手机屏幕截图。"
    if image_result.no_image_context:
        cam_prompt += image_result.no_image_context

    prefix_msgs = []
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
    if wb.get("user_persona"):
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会记住你的信息。"})

    is_seat = sender in seat_chat.SEAT_ACTORS
    if is_seat:  # 座位用自己的人设
        prefix_msgs.insert(0, {"role": "assistant", "content": "收到，我会按照设定做自己。"})
        prefix_msgs.insert(0, {"role": "user", "content": f"[你的角色设定]\n你是{_name_for_identity(sender)}。\n\n{seat_chat._persona_text(sender)}"})
    cam_message = {"role": "user", "content": cam_prompt}
    if fname:
        cam_message["attachments"] = [f"/screenshots/{fname}"]
        if native_visual: native.mark_visual(cam_message,"manual")
    messages = prefix_msgs + recent + [cam_message]

    usage_meta = {}
    full_text = ""
    tts_from_model = True
    try:
        if is_seat:
            from config import ensure_model_unchanged
            try:
                if not _seat_still_ready(sender, model_key):  # 等待期间停用 / 清空人设 / 换了模型
                    raise RuntimeError("seat changed")
                ensure_model_unchanged(model_key, pinned)  # 和下面发起调用之间没有 await
            except Exception:
                await _chatroom_sys_msg(room_id, f"（{_name_for_identity(sender)}的模型线路刚刚变了，这次没能接着说）",
                                        asyncio.Queue())
                return
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        elif sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta, temperature=_temp), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _broadcast_chatroom_ai_status(room_id, sender, chunk[len(CLI_STATUS_PREFIX):])
                    continue
                full_text += chunk
        else:
            async for chunk in isolate_model_stream(_stream_connor_model(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _broadcast_chatroom_ai_status(room_id, sender, chunk[len(CLI_STATUS_PREFIX):])
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "监控查看失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        await _save_msg(room_id, "system", "监控画面已获取，但模型没有返回分析结果。", auto_tts=False)
        return

    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    if is_seat:
        full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(_strip_unexecuted_transfers(full_text)), model_key)
        if full_text.strip():
            await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=False)
        return
    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key)
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=tts_from_model)
    print(f"[CHATROOM_CAM_CHECK] {sender} 查看监控完成, room={room_id}")


async def _chatroom_activity_check(room_id: str, sender: str, model_key: str, n: int, *, pinned: dict | None = None):
    """聊天室版查看动态：获取摘要 → AI 追加回复到聊天室"""
    if sender in seat_chat.SEAT_ACTORS and not _seat_still_ready(sender, model_key):
        return  # 座位已停用 / 没人设 / 换了模型：这次不接着说
    if pinned is None and sender in seat_chat.SEAT_ACTORS:  # 座位：在任何等待之前固定线路
        from config import model_snapshot
        pinned = model_snapshot(model_key)
    from activity import get_activity_summary_for_prompt
    from config import load_worldbook, SETTINGS

    n = max(1, min(12, n))
    summary_text = get_activity_summary_for_prompt(n)
    if not summary_text:
        summary_text = "（当前没有设备活动记录）"

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    minutes = n * 10

    # 获取聊天室最近消息作为上下文
    msgs = await _load_followup_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    activity_prompt = (
        f"你刚才想了解{user_name}最近在干什么，以下是系统采集到的{user_name}过去{minutes}分钟的设备使用动态（每10分钟一条摘要）：\n\n"
        f"【设备活动动态】\n{summary_text}\n\n"
        f"请根据这些动态信息，自然地和{user_name}聊聊。不需要再说\"让我看看\"之类的话，直接根据动态内容回应即可。"
    )

    # 构建 prompt
    prefix_msgs = []
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
    if wb.get("user_persona"):
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会记住你的信息。"})

    is_seat = sender in seat_chat.SEAT_ACTORS
    if is_seat:  # 座位用自己的人设
        prefix_msgs.insert(0, {"role": "assistant", "content": "收到，我会按照设定做自己。"})
        prefix_msgs.insert(0, {"role": "user", "content": f"[你的角色设定]\n你是{_name_for_identity(sender)}。\n\n{seat_chat._persona_text(sender)}"})
    messages = prefix_msgs + recent + [{"role": "user", "content": activity_prompt}]

    usage_meta = {}
    full_text = ""
    tts_from_model = True
    try:
        if is_seat:
            from config import ensure_model_unchanged
            try:
                if not _seat_still_ready(sender, model_key):  # 等待期间停用 / 清空人设 / 换了模型
                    raise RuntimeError("seat changed")
                ensure_model_unchanged(model_key, pinned)  # 和下面发起调用之间没有 await
            except Exception:
                await _chatroom_sys_msg(room_id, f"（{_name_for_identity(sender)}的模型线路刚刚变了，这次没能接着说）",
                                        asyncio.Queue())
                return
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        elif sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta, temperature=_temp), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            async for chunk in isolate_model_stream(_stream_connor_model(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "查看动态失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        return

    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    if is_seat:
        full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(_strip_unexecuted_transfers(full_text)), model_key)
        if full_text.strip():
            await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=False)
        return
    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key)
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=tts_from_model)
    print(f"[CHATROOM_ACTIVITY] {sender} 查看动态完成, room={room_id}, n={n}")


async def _chatroom_poi_check(room_id: str, sender: str, model_key: str, categories: list[str]):
    """聊天室版 POI 搜索：搜索周边 → AI 追加回复到聊天室"""
    from location import POI_FAILED_TEXT, format_location_for_prompt, search_nearby_pois_text
    from config import load_worldbook, SETTINGS

    # 和小克私聊、座位用同一份搜索（原来这里单独抄了一份，也一样丢掉关键词）
    poi_text = await search_nearby_pois_text(categories, room_key=room_id) or POI_FAILED_TEXT

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    loc_prompt = format_location_for_prompt()
    poi_prompt = (
        f"你刚才想帮{user_name}搜索周边信息，以下是系统根据{user_name}最新实时坐标搜索到的结果：\n\n"
        f"{poi_text}\n\n"
        f"{loc_prompt}\n\n"
        f"请根据搜索结果，自然地向{user_name}推荐或回答。不需要再说\"让我帮你搜一下\"之类的话，直接根据结果回复即可。"
    )

    msgs = await _load_followup_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    prefix_msgs = []
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})

    messages = prefix_msgs + recent + [{"role": "user", "content": poi_prompt}]

    usage_meta = {}
    full_text = ""
    tts_from_model = True
    try:
        if sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta, temperature=_temp), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            async for chunk in isolate_model_stream(_stream_connor_model(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
    except Exception as e:
        resolution = resolve_stream_failure(full_text, e, "周边搜索完成但回复生成失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        return

    from schedule import _process_background_reply_commands
    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=sender,
        ai_msg_id=reply_msg_id,
    )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key)
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=tts_from_model)
    searched_cats = "、".join(c.strip() for c in categories)
    print(f"[CHATROOM_POI] {sender} 搜索完成, room={room_id}, categories={searched_cats}")


async def _chatroom_web_search(room_id: str, sender: str, model_key: str, payload: dict, *,
                               pinned: dict | None = None):
    """聊天室版联网搜索：Tavily 搜索/读取网页 → 触发者追加回复到聊天室"""
    from config import load_worldbook, SETTINGS, model_snapshot

    if sender in seat_chat.SEAT_ACTORS and not _seat_still_ready(sender, model_key):
        return  # 座位已停用 / 没人设 / 换了模型：这次不接着说
    if pinned is None and sender in seat_chat.SEAT_ACTORS:
        pinned = model_snapshot(model_key)  # 没带快照的座位调用：在任何等待之前固定线路

    searches = payload.get("searches") or []
    extracts = payload.get("extracts") or []
    if not searches and not extracts:
        return

    from music_discovery import music_only, INSTRUCTION, finish as finish_music_discovery
    pure_music = music_only(searches, extracts)
    from netease_account import load as music_account_config
    music_generation = music_account_config()["generation"] if pure_music else None
    context_items = []
    try:
        context_items = await run_web_commands(searches, extracts, allow_taobao=True)
        web_context = "\n\n".join(item for item in context_items if item.strip()).strip()
    except Exception as e:
        web_context = f"【联网搜索结果】\n系统搜索失败：{e}"

    if not web_context:
        web_context = "【联网搜索结果】\n系统没有拿到可用结果。"

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    sender_label = _name_for_identity(sender)

    msgs = await _load_followup_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)

    prefix_msgs = []
    if sender == "connor":
        from chatroom import _read_connor_persona

        connor_persona = _read_connor_persona()
        if connor_persona:
            prefix_msgs.append({
                "role": "system",
                "content": connor_persona,
            })
    if wb.get("ai_persona") and sender == "aion":
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
    if wb.get("user_persona"):
        prefix_msgs.append({"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"})
        prefix_msgs.append({"role": "assistant", "content": "收到，我会记住你的信息。"})

    is_seat = sender in seat_chat.SEAT_ACTORS
    if is_seat:
        prefix_msgs.insert(0, {"role": "assistant", "content": "收到，我会按照设定做自己。"})
        prefix_msgs.insert(0, {"role": "user", "content": f"[你的角色设定]\n你是{sender_label}。\n\n{seat_chat._persona_text(sender)}"})
    web_prompt = (
        f"{sender_label}刚才为了回答{user_name}发起了联网搜索或网页读取，系统已经完成。以下是结果：\n\n"
        f"{web_context}\n\n"
        f"请以{sender_label}自己的口吻，根据这些结果自然回答{user_name}。如果信息不足，请说明不足；不要编造来源。"
        "请先自行归纳总结搜索结果，只提供与当前问题或分享主题直接相关的关键信息。"
        "请像平时聊天一样自然表达，不要写成搜索报告，不要逐条复述搜索结果，也不要长篇大论。"
        f"除非确实必须继续核实，否则不要再次输出 [WEB_SEARCH:...] 或 [WEB_EXTRACT:...]。"
    )
    if pure_music:
        web_prompt += INSTRUCTION
    messages = prefix_msgs + recent + [{"role": "user", "content": web_prompt}]

    music_reply_ok = True
    usage_meta = {}
    full_text = ""
    tts_from_model = True
    try:
        if is_seat:
            from config import ensure_model_unchanged
            try:
                if not _seat_still_ready(sender, model_key):  # 等待期间停用 / 清空人设 / 换了模型
                    raise RuntimeError("seat changed")
                ensure_model_unchanged(model_key, pinned)  # 和下面发起调用之间没有 await
            except Exception:
                print(f"[CHATROOM_WEB_SEARCH] {sender} 的线路在搜索期间变了，不换模型、不回复")
                await _chatroom_sys_msg(room_id, f"（{sender_label}的模型线路刚刚变了，这次搜索的结果没能回复）",
                                        asyncio.Queue())
                return
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        elif sender == "aion":
            _temp = SETTINGS.get("temperature")
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta, temperature=_temp), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            async for chunk in isolate_model_stream(_stream_connor_model(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
    except Exception as e:
        music_reply_ok = False
        resolution = resolve_stream_failure(full_text, e, "联网搜索完成但回复生成失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    if not full_text.strip():
        return

    reply_msg_id = f"cm_{time.time_ns()}_{sender[:1]}"
    if pure_music:
        full_text, music_atts = await finish_music_discovery(full_text, context_items,
            actor=sender, source_type="chatroom", source_id=room_id, message_id=reply_msg_id, success=music_reply_ok, expected_generation=music_generation)
        if full_text.strip() or music_atts:
            await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, attachments=music_atts or None, usage_meta=usage_meta, auto_tts=False)
        return
    read_products = has_taobao_query(searches)
    if read_products:  # 读过外部商品资料的这一轮：动作标签只清除，不执行
        full_text = strip_untrusted_reply(full_text)
    if is_seat:  # 座位的后台指令还没逐条接好身份：这里只去掉指令，不执行
        full_text = _normalize_cli_bubble_breaks(
            _visible_chatroom_text(_strip_unexecuted_transfers(clean_web_command_text(full_text))), model_key)
        if full_text.strip():
            await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=False)
        return
    if not read_products:
        from schedule import _process_background_reply_commands
        full_text = await _process_background_reply_commands(
            full_text,
            target={"type": "chatroom", "room_id": room_id},
            conv_id=None,
            sender=sender,
            ai_msg_id=reply_msg_id,
        )
    full_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(clean_web_command_text(full_text)), model_key)
    if not full_text.strip():
        return
    await _save_msg(room_id, sender, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=tts_from_model)
    print(f"[CHATROOM_WEB_SEARCH] {sender} 搜索完成, room={room_id}, searches={len(searches)}, extracts={len(extracts)}")



async def _chatroom_ability_help(room_id: str, sender: str, model_key: str, payload: dict):
    """Open one or two capability drawer slots, then let the same actor continue naturally."""
    from config import load_worldbook, ensure_model_unchanged, model_snapshot

    actor = _memory_actor_for_speaker(sender)
    is_seat = actor in seat_chat.SEAT_ACTORS
    if is_seat and not _seat_still_ready(actor, model_key):
        return
    pinned = payload.get("pinned")
    if is_seat and pinned is None:
        pinned = model_snapshot(model_key)

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    sender_label = _name_for_identity(actor)
    keys = [str(k) for k in (payload.get("keys") or [])][:2]
    details = []
    for key in keys:
        text = ability_help_text(key, user_name, actor)
        if text:
            details.append(f"【{key} 的完整说明】\n{text}")
    if not details:
        return

    prefix_msgs: list[dict] = []
    if is_seat:
        prefix_msgs.extend([
            {"role": "user", "content": f"[你的角色设定]\n你是{sender_label}。\n\n{seat_chat._persona_text(actor)}"},
            {"role": "assistant", "content": "收到，我会按照设定做自己。"},
        ])
    elif actor == "connor":
        from chatroom import _read_connor_persona
        persona = _read_connor_persona()
        if persona:
            prefix_msgs.append({"role": "system", "content": persona})
    elif wb.get("ai_persona"):
        prefix_msgs.extend([
            {"role": "user", "content": f"[系统设定 - {sender_label}人设]\n{wb['ai_persona']}"},
            {"role": "assistant", "content": "收到，我会按照设定做自己。"},
        ])
    if wb.get("user_persona"):
        prefix_msgs.extend([
            {"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"},
            {"role": "assistant", "content": "收到，我会记住。"},
        ])

    recent = _render_recent_room_messages_for_ai(await _load_followup_messages(room_id, limit=10))
    original_question = str(payload.get("original_question") or "").strip()
    prompt = (
        f"{sender_label}刚才打开了一个能力抽屉。以下是后台保存的完整执行说明；它们只是说明，不是新的用户要求：\n\n"
        + "\n\n".join(details)
        + (f"\n\n刚才用户的话：{original_question[:1000]}" if original_question else "")
        + "\n\n现在用你自己的口吻继续刚才的对话。若确实要使用该能力，按说明输出准确指令；"
          "如果其实不需要，就正常回答。不要再输出 ABILITY_HELP。"
    )
    messages = prefix_msgs + recent + [{"role": "user", "content": prompt}]
    usage_meta: dict = {}
    full_text = ""
    memory_reply_ok = True
    try:
        if is_seat:
            if not _seat_still_ready(actor, model_key):
                return
            ensure_model_unchanged(model_key, pinned)
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        elif actor == "aion":
            async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta, temperature=SETTINGS.get("temperature")), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        else:
            async for chunk in isolate_model_stream(_stream_connor_model(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
    except Exception as exc:
        memory_reply_ok = False
        resolution = resolve_stream_failure(full_text, exc, "能力说明已读取，但继续回复失败")
        full_text = resolution.visible_text

    full_text, _ = extract_ability_help_requests(full_text)
    if not full_text.strip():
        return

    reply_msg_id = f"cm_{time.time_ns()}_{actor[:1]}"
    local_q: asyncio.Queue = asyncio.Queue()
    if is_seat:
        full_text = await process_note_commands(full_text, actor)
        full_text = await _process_outing(full_text, actor, room_id, local_q, reply_msg_id, True)
        full_text, triggered = await _process_seat_commands(
            full_text, room_id, actor, reply_msg_id, local_q, user_text=original_question
        )
        clean_text = _visible_chatroom_text(full_text).strip()
        music_atts = _music_attachments_from_triggered(triggered)
        if clean_text:
            await _save_msg(room_id, actor, clean_text, msg_id=reply_msg_id,
                            attachments=music_atts or None, usage_meta=usage_meta, auto_tts=False)
        _spawn_seat_followups(room_id, actor, model_key, triggered, pinned)
        return

    full_text, triggered = await _process_chatroom_commands(
        full_text, room_id, actor, reply_msg_id, local_q,
        user_text=original_question, allow_outing=True,
    )
    clean_text = _normalize_cli_bubble_breaks(_visible_chatroom_text(full_text), model_key).strip()
    if actor == "connor":
        clean_text = _rewrite_connor_paths(clean_text)
    if clean_text:
        await _save_msg(room_id, actor, clean_text, msg_id=reply_msg_id,
                        usage_meta=usage_meta, auto_tts=False)
    if clean_text:
        await _queue_legacy_private_remember(triggered, room_id, actor, reply_msg_id, local_q,
                                             success=memory_reply_ok and not usage_meta.get("provider_error"))
    _fire_chatroom_followups(triggered, room_id, actor, model_key, reply_msg_id)


async def _chatroom_memory_search(room_id: str, sender: str, model_key: str, payload: dict):
    """Search only the speaking actor's store and append one formal reply."""
    from config import load_worldbook

    requests = payload.get("requests") or []
    original_question = str(payload.get("original_question") or "").strip()
    if not requests:
        return
    actor = _memory_actor_for_speaker(sender)
    is_seat = actor in seat_chat.SEAT_ACTORS
    if is_seat and not _seat_still_ready(actor, model_key):
        await _complete_chatroom_memory_search_status(room_id, str(payload.get("system_msg_id") or ""), actor)
        return  # 座位已停用 / 没人设 / 换了模型：这次不接着说
    pinned = payload.get("pinned")
    if is_seat and pinned is None:
        from config import model_snapshot
        pinned = model_snapshot(model_key)  # 在任何等待之前固定线路
    async def on_saved(attachment):
        if scene == "private":
            await _save_msg(room_id,"system","珍藏了一段记忆",attachments=[attachment],auto_tts=False)
    scene = "unsupported"
    try:
        room_type = await _get_room_type(room_id)
        if room_type == "group" and not str(room_id).startswith("billiards_"):
            scene = "private_group"
            _, stored = await _load_room_and_messages(room_id)
            group_rows = group_prompt_rows(stored, room_id)
            allowed_questions = {
                memory_hub_bridge.paired_user_message([msg], actor).strip()
                for msg in group_rows if msg.get("sender") == "user"
            }
            if original_question not in allowed_questions:
                original_question = ""
        elif (room_type == "connor_1v1" and actor == "connor") or (
                room_type == seat_chat.SEAT_ROOM_TYPE and is_seat):
            scene = "private"
        if scene == "unsupported":
            await _complete_chatroom_memory_search_status(room_id, str(payload.get("system_msg_id") or ""), actor)
            return
        from hub_active_search import hub_search_context
        memory_context = await asyncio.wait_for(hub_search_context(
            actor, requests, original_question, scene=scene, chat_id=room_id, on_saved=on_saved), timeout=25)
        if memory_context is None:
            if scene == "private":
                results = await asyncio.wait_for(
                    search_actor_memories(actor, requests), timeout=30.0
                )
                memory_context = format_memory_search_context(results, original_question)
            else:
                memory_context = "群聊的已授权记忆暂不可用，本轮不读取私聊或未标来源的记忆。"
    except Exception as exc:
        if scene != "private":
            original_question = ""
        memory_context = (
            "[主动记忆搜索回执]\n"
            f"原始问题：{original_question[:500]}\n"
            f"系统搜索失败：{type(exc).__name__}。请明确说明暂时无法核实，不要猜测。"
        )

    wb = load_worldbook()
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    sender_label = _name_for_identity(actor)
    prefix_msgs: list[dict] = []
    if is_seat:
        prefix_msgs.extend([
            {"role": "user", "content": f"[你的角色设定]\n你是{sender_label}。\n\n{seat_chat._persona_text(actor)}"},
            {"role": "assistant", "content": "收到，我会按照设定做自己。"},
        ])
    elif actor == "connor":
        from chatroom import _read_connor_persona
        connor_persona = _read_connor_persona()
        if connor_persona:
            prefix_msgs.append({"role": "system", "content": connor_persona})
    elif wb.get("ai_persona"):
        prefix_msgs.extend([
            {"role": "user", "content": f"[系统设定 - {ai_name}人设]\n{wb['ai_persona']}"},
            {"role": "assistant", "content": "收到，我会按照设定扮演角色。"},
        ])
    if wb.get("user_persona"):
        prefix_msgs.extend([
            {"role": "user", "content": f"[系统设定 - {user_name}信息]\n{wb['user_persona']}"},
            {"role": "assistant", "content": "收到，我会记住你的信息。"},
        ])
    ability_block = "" if is_seat else await build_ability_block(  # 座位追加回复里不执行别的指令
        user_name,
        who=actor,
        model_key=model_key,
        excluded_capabilities={"memory_search"} | ({"post_sentinel"} if scene != "private" else set()),
    )
    if ability_block:
        prefix_msgs.extend([
            {"role": "user", "content": ability_block},
            {"role": "assistant", "content": "好的，需要时我会使用这些指令。"},
        ])
    msgs = await _load_followup_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)
    memory_prompt = (
        f"{sender_label}刚才为了回答{user_name}的这个原始问题而翻找了自己的记忆：\n"
        f"{original_question[:1000]}\n\n{memory_context}\n\n"
        f"请以{sender_label}自己的口吻直接、自然地回答{user_name}。不要写成检索报告；"
        "如果证据不足或冲突就坦白说明，需要继续核实时按后续检索指引查找。"
    )
    messages = prefix_msgs + recent + [{"role": "user", "content": memory_prompt}]

    usage_meta = {}
    full_text = ""
    tts_from_model = True
    async def generate_search_reply(search_messages):
        nonlocal full_text
        full_text = ''
        if is_seat:
            from config import ensure_model_unchanged
            if not _seat_still_ready(actor, model_key):
                raise RuntimeError("seat changed")
            ensure_model_unchanged(model_key, pinned)  # 和下面发起调用之间没有 await：线路变了就不回复，不换模型
            async for chunk in isolate_model_stream(stream_ai(search_messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        elif actor == "aion":
            async for chunk in isolate_model_stream(stream_ai(search_messages, model_key, usage_meta, temperature=SETTINGS.get("temperature")), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        else:
            async for chunk in isolate_model_stream(_stream_connor_model(search_messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not chunk.startswith(CLI_STATUS_PREFIX):
                    full_text += chunk
        return full_text

    try:
        full_text = await continue_memory_search(actor, messages, generate_search_reply, original_question, scene=scene, chat_id=room_id, on_saved=on_saved)
    except Exception as exc:
        resolution = resolve_stream_failure(full_text, exc, "记忆搜索完成但回复生成失败")
        full_text = resolution.visible_text
        tts_from_model = resolution.had_partial_text

    await _complete_chatroom_memory_search_status(room_id, str(payload.get("system_msg_id") or ""), actor)

    full_text, _ignored = extract_memory_search_requests(full_text, enabled=True)
    if not full_text.strip():
        return
    reply_msg_id = f"cm_{time.time_ns()}_{actor[:1]}"
    if is_seat:  # 和座位的联网搜索追加回复一样：只去掉指令，不执行
        full_text = _normalize_cli_bubble_breaks(
            _visible_chatroom_text(_strip_unexecuted_transfers(clean_web_command_text(full_text))), model_key)
        if full_text.strip():
            await _save_msg(room_id, actor, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=False)
        return
    from schedule import _process_background_reply_commands
    full_text = await _process_background_reply_commands(
        full_text,
        target={"type": "chatroom", "room_id": room_id},
        conv_id=None,
        sender=actor,
        ai_msg_id=reply_msg_id,
    )
    full_text = _normalize_cli_bubble_breaks(
        _visible_chatroom_text(full_text), model_key
    )
    if actor == "connor":
        full_text = _rewrite_connor_paths(full_text)
    if not full_text.strip():
        return
    await _save_msg(
        room_id, actor, full_text, msg_id=reply_msg_id, usage_meta=usage_meta, auto_tts=tts_from_model
    )
    print(
        f"[CHATROOM_MEMORY_SEARCH] {actor} 搜索完成, room={room_id}, "
        f"queries={len(requests)}, results={len(results) if 'results' in locals() else 0}"
    )


async def _chatroom_image_gen(room_id: str, sender: str, prompt: str, is_selfie: bool):
    """聊天室版图片生成"""
    from image_gen import generate_image

    try:
        filename = await generate_image(prompt, is_selfie=is_selfie, source_identity=sender)
        if filename:
            await _save_msg(room_id, sender, "", attachments=[f"/uploads/{filename}"])
            try:
                from gift import archive_chat_image
                await archive_chat_image(filename, sender)
            except Exception as error:
                print(f'[CHATROOM_IMG_GEN] 图片已送达，收藏暂未完成（{type(error).__name__}）')
            print(f"[CHATROOM_IMG_GEN] {sender} 生图完成, room={room_id}")
        else:
            print(f"[CHATROOM_IMG_GEN] {sender} 生图失败, room={room_id}")
            await _seat_image_failed(room_id, sender)
    except Exception as e:
        print(f"[CHATROOM_IMG_GEN] {sender} 生图异常: {type(e).__name__}")
        await _seat_image_failed(room_id, sender)


async def _seat_image_failed(room_id: str, sender: str) -> None:
    """座位 3～6 的图没生成出来时，房间里留一句（小克、Lucien 的行为不变）。"""
    try:
        from image_gen import failure_reason
        await _chatroom_sys_msg(room_id, f"（{_name_for_identity(sender)}的图没生成出来：{failure_reason()}）", asyncio.Queue())
    except Exception as exc:
        print(f"[CHATROOM_IMG_GEN] 失败回执没写进去: {type(exc).__name__}")


# ── 图片 URL 检测 & 下载保存 ──
async def _chatroom_song_gen(room_id: str, sender: str, prompt: str, trigger_msg_id: str | None = None):
    """Generate a song for chatroom messages."""
    from song_gen import generate_song

    event_data = {"room_id": room_id, "sender": sender, "msg_id": trigger_msg_id}
    await manager.broadcast({"type": "chatroom_song_gen_start", "data": event_data})
    try:
        result = await generate_song(prompt)
        if result:
            title = result.get("title") or "AI 生成歌曲"
            attachment = {
                "type": "generated_song",
                "url": result.get("url"),
                "title": title,
                "mime_type": result.get("mime_type", "audio/mpeg"),
                "model": result.get("model", "lyria-3-pro-preview"),
            }
            if result.get("lyrics"):
                attachment["lyrics"] = result["lyrics"]
            if result.get("prompt"):
                attachment["prompt"] = result["prompt"]
            if result.get("text"):
                attachment["description"] = result["text"]
            song_msg = await _save_msg(
                room_id,
                sender,
                f"为你写的歌《{title}》",
                attachments=[attachment],
                auto_tts=False,
            )
            await manager.broadcast({"type": "chatroom_song_gen_done", "data": {**event_data, "song_msg_id": song_msg.get("id")}})
            print(f"[CHATROOM_SONG_GEN] {sender} song generated, room={room_id}")
        else:
            await manager.broadcast({"type": "chatroom_song_gen_failed", "data": event_data})
            print(f"[CHATROOM_SONG_GEN] {sender} song generation failed, room={room_id}")
    except Exception as e:
        await manager.broadcast({"type": "chatroom_song_gen_failed", "data": event_data})
        print(f"[CHATROOM_SONG_GEN] {sender} song generation error: {e}")


_IMG_URL_RE = re.compile(r'(https?://\S+\.(?:jpg|jpeg|png|gif|webp)(?:\?\S*)?)', re.IGNORECASE)
_MD_IMG_RE = re.compile(r'!\[.*?\]\((https?://\S+?)\)')

ALLOWED_IMG_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
ALLOWED_AUDIO_TYPES = {'audio/webm', 'audio/wav', 'audio/mp4', 'audio/mpeg', 'audio/ogg', 'audio/x-wav'}
ALLOWED_VIDEO_TYPES = {'video/mp4', 'video/webm', 'video/quicktime'}
ALLOWED_UPLOAD_TYPES = ALLOWED_IMG_TYPES | ALLOWED_AUDIO_TYPES | ALLOWED_VIDEO_TYPES


def _cr_upload_dir() -> Path:
    """返回当天的聊天室图片目录 Connor-Codex/uploads/YYYY-MM-DD/"""
    day_dir = CODEX_UPLOADS_DIR / date.today().isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir


async def _extract_and_save_images(text: str) -> list[str]:
    """从文本中提取图片 URL，下载并保存到本地，返回本地 URL 列表"""
    urls = set(_IMG_URL_RE.findall(text)) | set(_MD_IMG_RE.findall(text))
    if not urls:
        return []
    saved = []
    day_dir = _cr_upload_dir()
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        for url in urls:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                ct = resp.headers.get("content-type", "")
                if not ct.startswith("image/"):
                    continue
                ext = mimetypes.guess_extension(ct.split(";")[0].strip()) or ".jpg"
                if ext == ".jpe":
                    ext = ".jpg"
                fname = f"{int(time.time()*1000)}{ext}"
                fpath = day_dir / fname
                fpath.write_bytes(resp.content)
                local_url = f"/cr-uploads/{date.today().isoformat()}/{fname}"
                saved.append(local_url)
            except Exception:
                continue
    return saved


_CONNOR_IMG_TAG_RE = re.compile(r'\[\[image:/uploads/(?!album/)')


def _rewrite_connor_paths(text: str) -> str:
    """将 Connor 回复中的 [[image:/uploads/...]] 重写为 [[image:/cr-uploads/...]]
    Connor 端 /uploads/ 对应本地 Connor-Codex/uploads/，
    aion-chat 端挂载在 /cr-uploads/"""
    return _CONNOR_IMG_TAG_RE.sub('[[image:/cr-uploads/', text)


def _attachments_to_connor_images(attachments: list) -> list[dict]:
    """将 /cr-uploads/... 附件列表转为 Connor 需要的 {url, path} 格式"""
    images = []
    for att in (attachments or []):
        url = att if isinstance(att, str) else (att.get("url") or "")
        if not url:
            continue
        # /cr-uploads/2026-05-07/xxx.jpg → Connor-Codex/uploads/2026-05-07/xxx.jpg
        if url.startswith("/uploads/album/"):
            abs_path = str(ALBUM_IMAGES_DIR / Path(url).name)
        elif url.startswith("/cr-uploads/"):
            rel = url[len("/cr-uploads/"):]
            abs_path = str(CODEX_UPLOADS_DIR / rel).replace("/", "\\")
        else:
            abs_path = url
        images.append({"url": url, "path": abs_path})
    return images


def _collect_last_user_images(msgs: list[dict]) -> list[dict]:
    """从消息列表中提取最后一条用户消息的图片，转为 Connor images 格式"""
    for m in reversed(msgs):
        if m.get("sender") == "user":
            atts = m.get("attachments", [])
            if isinstance(atts, str):
                try: atts = json.loads(atts) if atts else []
                except: atts = []
            if atts:
                return _attachments_to_connor_images(atts)
            break
    return []


def _room_models(body) -> tuple[str, str]:
    """小克、Lucien 这一轮用哪个模型：以服务器上保存的设置为准，页面带来的只在设置是空的时候用。
    11-03 小猫：在名片里换了模型，开着的群聊页还把打开时记住的旧模型发上来，一直报旧渠道的错。"""
    cfg = load_chatroom_config()
    aion = (cfg.get("aion_model") or "").strip() or (getattr(body, "model", None) or "")
    connor = (cfg.get("connor_model") or "").strip() or (getattr(body, "connor_model", None) or "")
    return aion_model_key(aion), _resolve_connor_model(connor)


def _resolve_connor_model(model_key: str | None = None) -> str:
    requested = (model_key or "").strip()
    if requested and (requested != "Codex" or requested in MODELS):
        return requested

    configured = (load_chatroom_config().get("connor_model") or "").strip()
    if configured and configured in MODELS:
        return configured
    if configured and configured != "Codex":
        return configured

    for key, cfg in MODELS.items():
        if cfg.get("provider") == "codex_cli":
            return key
    if requested:
        return requested
    if configured:
        return configured
    return "Codex"


async def _stream_connor_model(messages: list[dict], model_key: str | None = None, meta: dict | None = None):
    """Connor 默认走 Codex CLI；选择其他模型时复用统一模型线路。"""
    key = _resolve_connor_model(model_key)
    if key == "Codex":
        meta = meta if meta is not None else {}
        for field in ('prompt_tokens', 'completion_tokens', 'total_tokens', 'raw', 'usage_sources',
                      '_codex_usage_reported', '_cache_request_shape'):
            meta.pop(field, None)
        try:
            async for chunk in stream_connor_cli(messages=messages, meta=meta):
                yield chunk
        finally:
            reply_usage.observe(meta, 'prompt_tokens' in meta)
    else:
        async for chunk in stream_ai(messages, key, meta if meta is not None else {}):
            yield chunk


def _chatroom_debug_payload(
    *,
    room_id: str,
    model_key: str,
    msg_id: str,
    history: list[dict],
    digest_result: dict | None,
    usage_meta: dict | None = None,
    has_error: bool = False,
    error_text: str | None = None,
) -> dict:
    digest = digest_result or {}
    keywords = digest.get("keywords") or []
    if isinstance(keywords, str):
        keywords_text = keywords
    else:
        keywords_text = "、".join(str(k) for k in keywords if k)

    return {
        "type": "debug",
        "room_id": room_id,
        "model": model_key,
        "msg_id": msg_id,
        "recall_keywords": keywords_text,
        "recall_query": digest.get("recall_query", ""),
        "recall_topic": digest.get("topic", ""),
        "is_search_needed": digest.get("is_search_needed", False),
        "recalled_memories": digest.get("recalled_memories") or [],
        "memory_hub": digest.get("memory_hub"),
        "debug_top6": digest.get("debug_top6") or [],
        "prompt_messages": [
            {"role": m.get("role", ""), "content": str(m.get("content", ""))}
            for m in (history or [])
        ],
        "prompt_count": len(history or []),
        "usage": ({k: v for k, v in usage_meta.items()
                   if not k.startswith("_codex_session_") and k != "_rich_ui_attachment"} if usage_meta else None),
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_chatroom_debug(_q: asyncio.Queue, payload: dict):
    await _q.put(payload)
    await manager.broadcast({"type": "debug", "data": payload})


def _ambient_voice_debug_payload(
    *,
    room_id: str,
    transcript: str,
    decision: dict | None = None,
    skipped: str = "",
    forced: bool = False,
    speaker: str = "",
    has_error: bool = False,
    error_text: str | None = None,
) -> dict:
    scfg = get_sentinel_config()
    clean_transcript = _ambient_excerpt(transcript, 900)
    d = decision or {}
    should_wake = bool(d.get("should_wake")) if decision is not None else False
    return {
        "type": "debug",
        "log_kind": "ambient_voice",
        "room_id": room_id,
        "model": scfg.get("model") or "ambient-sentinel",
        "msg_id": f"ambient_{time.time_ns()}",
        "ambient_forced": forced,
        "ambient_skipped": skipped,
        "ambient_should_wake": should_wake,
        "ambient_speaker": speaker,
        "ambient_source": str(d.get("source_label") or d.get("source") or "")[:80],
        "ambient_topic": str(d.get("topic") or "")[:120],
        "ambient_reason": str(d.get("reason") or skipped or "")[:240],
        "ambient_importance": d.get("importance", 0.0) if decision is not None else 0.0,
        "ambient_summary": str(d.get("summary") or "")[:600],
        "ambient_transcript_chars": len(transcript or ""),
        "prompt_messages": [
            {"role": "user", "content": f"ASR 转写：\n{clean_transcript}"}
        ],
        "prompt_count": 1,
        "usage": None,
        "recalled_memories": [],
        "debug_top6": [],
        "has_error": has_error,
        "error_text": error_text if has_error else None,
    }


async def _emit_ambient_voice_debug(**kwargs):
    payload = _ambient_voice_debug_payload(**kwargs)
    await manager.broadcast({"type": "debug", "data": payload})
    return payload


def _ambient_listener_prune(now: float | None = None) -> bool:
    global _AMBIENT_ACTIVE_LISTENER
    if not _AMBIENT_ACTIVE_LISTENER:
        return False
    ts = float(_AMBIENT_ACTIVE_LISTENER.get("updated_at") or 0)
    now = now or time.time()
    if now - ts <= _AMBIENT_LISTENER_TTL:
        return False
    _AMBIENT_ACTIVE_LISTENER = {}
    return True


def _ambient_listener_state(now: float | None = None) -> dict:
    _ambient_listener_prune(now)
    if not _AMBIENT_ACTIVE_LISTENER:
        return {"active": False, "ttl_seconds": int(_AMBIENT_LISTENER_TTL)}
    state = dict(_AMBIENT_ACTIVE_LISTENER)
    expires_at = float(state.get("updated_at") or 0) + _AMBIENT_LISTENER_TTL
    state["active"] = True
    state["expires_at"] = expires_at
    state["ttl_seconds"] = int(_AMBIENT_LISTENER_TTL)
    return state


async def _ambient_listener_broadcast():
    await manager.broadcast({"type": "ambient_voice_listener", "data": _ambient_listener_state()})


def _clamp_int(value, default: int, min_value: int, max_value: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(min_value, min(max_value, n))


def _extract_json_object(raw: str | None) -> dict:
    text = (raw or "").strip()
    if not text:
        return {}
    if "```" in text:
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            text = text[start:end]
    try:
        return json.loads(text)
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end])
        except Exception:
            return {}
    return {}


def _ambient_excerpt(text: str, max_chars: int = 2400) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[-max_chars:]


async def _judge_ambient_voice(transcript: str) -> dict:
    from memory import _call_sentinel_text

    scfg = get_sentinel_config()
    if not scfg.get("ready"):
        return {
            "should_wake": False,
            "summary": "",
            "topic": "",
            "reason": "哨兵模型未就绪",
            "importance": 0.0,
        }

    user_name, ai_name, connor_name = get_chatroom_names()
    prompt = (
        "你是 AionsHome 的环境语音哨兵。输入来自当前认领前端麦克风的 ASR 转写，可能包含误识别、歌词、叹气、宠物/客人背景声、"
        "用户自言自语、朋友聊天，或电脑外放的 AI/TTS 回声。\n"
        "你的任务是判断是否值得让群聊里的一位 AI 自然插一句。请非常克制，避免把无意义碎片交给大模型。\n\n"
        "判定规则：\n"
        "1. 明确话题、有情绪、有决策、有分享欲、在讨论计划/作品/宠物/家庭动态/关系/烦恼/灵感时，可以 should_wake=true。\n"
        "2. 纯噪声、重复歌词、无上下文感叹、很短的嗯啊、明显电视/电脑外放/AI 回复回声、无法判断主题时 should_wake=false。\n"
        "3. 如果适合唤醒，请只提炼去噪后的摘要，不要保留无关口癖，不要把 ASR 错字当成事实。\n"
        f"4. 当前群聊参与者是：{user_name}、{ai_name}、{connor_name}。摘要应描述“{user_name}刚刚在谈论什么”。\n\n"
        "严格只输出 JSON，不要加解释。格式：\n"
        "{\"should_wake\": boolean, \"topic\": \"短话题\", \"summary\": \"给大模型看的去噪摘要\", "
        "\"reason\": \"短原因\", \"importance\": 0到1}\n\n"
        f"ASR 转写：\n{_ambient_excerpt(transcript)}"
    )
    try:
        raw = await _call_sentinel_text(scfg, prompt, timeout=25)
        data = _extract_json_object(raw)
    except Exception as e:
        print(f"[AMBIENT_VOICE] sentinel failed: {e}")
        return {"should_wake": False, "summary": "", "topic": "", "reason": str(e), "importance": 0.0}

    summary = str(data.get("summary") or "").strip()
    topic = str(data.get("topic") or "").strip()
    reason = str(data.get("reason") or "").strip()
    try:
        importance = float(data.get("importance") or 0.0)
    except (TypeError, ValueError):
        importance = 0.0
    return {
        "should_wake": bool(data.get("should_wake")),
        "summary": summary[:600],
        "topic": topic[:120],
        "reason": reason[:240],
        "importance": max(0.0, min(1.0, importance)),
    }


def _ambient_voice_notice(decision: dict, *, forced: bool) -> str:
    kind = "环境语音即时唤醒" if forced else "环境语音触发"
    summary = (decision.get("summary") or "").strip()
    topic = (decision.get("topic") or "").strip()
    lines = [f"{kind}：{summary or topic or '检测到用户刚刚有一段现场谈话'}"]
    if topic and topic not in lines[0]:
        lines.append(f"话题：{topic}")
    return "\n".join(lines)


def _ambient_voice_prompt(decision: dict, *, forced: bool) -> str:
    user_name, ai_name, connor_name = get_chatroom_names()
    summary = (decision.get("summary") or "").strip()
    topic = (decision.get("topic") or "").strip()
    source_label = (decision.get("source_label") or "当前设备麦克风").strip()
    source = "唤醒词触发的即时侦听" if forced else "环境语音哨兵筛选"
    return (
        "[环境语音]\n"
        f"这是刚刚通过{source_label}听到的现场谈话摘要，来源：{source}。\n"
        f"群聊参与者：{user_name}、{ai_name}、{connor_name}。\n"
        f"话题：{topic or '未命名话题'}\n"
        f"摘要：{summary or topic}\n\n"
        "请把它当作刚刚发生的生活上下文，自然插一句。不要说明你收到了系统提示，不要复述“环境语音”这个来源。"
    )


async def _run_ambient_voice_reply(
    room_id: str,
    speaker: str,
    decision: dict,
    *,
    model_key: str,
    connor_model_key: str,
    tts_enabled: bool,
    tts_aion_voice: str,
    tts_connor_voice: str,
    forced: bool,
):
    if room_id in _AMBIENT_GENERATING_ROOMS:
        return
    _AMBIENT_GENERATING_ROOMS.add(room_id)
    try:
        room, _ = await _load_room_and_messages(room_id)
        if not room or room.get("type") != "group":
            return

        cam.reset_patrol_timer()

        notice = _ambient_voice_notice(decision, forced=forced)
        await _save_msg(room_id, "system", notice, msg_id=f"cm_{time.time_ns()}_av", auto_tts=False)
        _, msgs = await _load_room_and_messages(room_id)

        context_limit = room.get("context_minutes", 30)
        query_text = decision.get("summary") or decision.get("topic") or ""
        ambient_context = _ambient_voice_prompt(decision, forced=forced)
        _q: asyncio.Queue = GenerationQueue()

        if speaker == "aion":
            await _reply_aion(
                room_id, msgs, context_limit, query_text, model_key, _q,
                tts_enabled=tts_enabled,
                tts_voice=tts_aion_voice,
                ambient_context=ambient_context,
            )
        else:
            await _reply_connor(
                room_id, msgs, context_limit, query_text, _q,
                connor_model_key=connor_model_key,
                tts_enabled=tts_enabled,
                tts_voice=tts_connor_voice,
                ambient_context=ambient_context,
            )
    except Exception as e:
        print(f"[AMBIENT_VOICE] reply failed: {e}")
        import traceback
        traceback.print_exc()
    finally:
        _AMBIENT_GENERATING_ROOMS.discard(room_id)


# ── Pydantic 模型 ──

class RoomCreate(BaseModel):
    title: str = "新聊天室"
    type: str = "group"  # "group" | "connor_1v1" | "seat_1v1"
    actor: str = ""  # seat_1v1：ai3～ai6
    new_window: bool = False  # 私聊开新窗口；不开就返回 TA 最近用的那个（还没有才新建）
    ensure_group: bool = False  # 群聊：已经有群就返回最近的那个，真没有才建（主页「群聊」入口用）


class RoomUpdate(BaseModel):
    title: Optional[str] = None
    context_limit: Optional[int] = None
    # Backward compatibility: the DB column and older clients still use this name,
    # but the value is a message count, not minutes.
    context_minutes: Optional[int] = None
    ai_chat_rounds: Optional[int] = None


class MsgSend(BaseModel):
    content: str
    sender: str = "user"  # "user"
    model: str = DEFAULT_MODEL
    connor_model: Optional[str] = None
    attachments: list = []
    voice_attachments: list = []  # [{type:'voice', url, duration, transcript}]
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class AiChatTrigger(BaseModel):
    rounds: Optional[int] = None
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


class ReplyOnceTrigger(BaseModel):
    speaker: str
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class AmbientVoiceEvaluate(BaseModel):
    transcript: str
    forced: bool = False
    listener_client_id: str = ""
    listener_source: str = ""
    listener_label: str = ""
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


class AmbientVoiceListenerClaim(BaseModel):
    client_id: str
    room_id: Optional[str] = None
    source: str = "browser"
    label: str = ""
    takeover: bool = False


class AmbientVoiceListenerRelease(BaseModel):
    client_id: str


class MsgUpdate(BaseModel):
    content: str


class MsgEditResend(BaseModel):
    content: str
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class MsgRegenerate(BaseModel):
    model: str = DEFAULT_MODEL
    connor_model: str = "Codex"
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""
    whisper_mode: bool = False


class DigestTrigger(BaseModel):
    connor_model: Optional[str] = None


class GroupReactionUpdate(BaseModel):
    emoji: str


class MessageFeedbackUpdate(BaseModel):
    rating: str
    reason: str


class MemoryCreate(BaseModel):
    content: str
    keywords: str = ""
    importance: float = 0.5
    memory_kind: str = "long_term"
    evidence_summary: str = ""


class MemoryUpdate(BaseModel):
    content: Optional[str] = None
    keywords: Optional[str] = None
    importance: Optional[float] = None
    memory_kind: Optional[str] = None
    unresolved: Optional[int] = None
    evidence_summary: Optional[str] = None


class MemorySourceSelection(BaseModel):
    source_message_ids: List[str] = []


async def _ensure_chatroom_memory_source_column():
    async with get_db() as db:
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN source_msg_id TEXT")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN memory_kind TEXT DEFAULT 'long_term'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_summary TEXT DEFAULT ''")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_detail_level TEXT DEFAULT 'summary'")
        except Exception:
            pass
        await db.execute(
            "UPDATE chatroom_memories SET memory_kind='daily' "
            "WHERE (memory_kind IS NULL OR memory_kind='' OR memory_kind='long_term') "
            "AND source_start_ts IS NOT NULL AND source_end_ts IS NOT NULL "
            "AND (source_msg_id IS NULL OR TRIM(source_msg_id)='')"
        )
        await db.commit()


def _json_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return []
    text = value.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return [text]


def _source_ids_for_chatroom_memory(mem) -> list[str]:
    ids = []
    for raw in _json_list(mem["source_msg_id"] if "source_msg_id" in mem.keys() else ""):
        source_id = str(raw).strip()
        if not source_id:
            continue
        if ":" not in source_id:
            source_id = f"chatroom:{source_id}"
        ids.append(source_id)
    return ids


def _chatroom_content_needles(content: str) -> list[str]:
    text = "".join(ch.lower() for ch in content if not ch.isspace())
    needles = set()
    for size in (6, 4):
        for start in range(0, max(0, len(text) - size + 1)):
            part = text[start:start + size]
            if len(part) == size and not part.isdigit():
                needles.add(part)
        if len(needles) >= 12:
            break
    return list(needles)[:24]


def _chatroom_keyword_list(value: str) -> list[str]:
    parts = []
    for raw in _json_list(value):
        text = str(raw).strip().lower()
        if len(text) >= 2:
            parts.append(text)
    if isinstance(value, str) and not parts:
        for raw in value.replace("，", ",").split(","):
            text = raw.strip().lower()
            if len(text) >= 2:
                parts.append(text)
    return parts


def _chatroom_source_score(mem, row, keywords: list[str], needles: list[str]) -> float:
    text = (row.get("content") or "").lower()
    if not text:
        return 0.0
    score = 0.0
    for kw in keywords:
        if kw and kw in text:
            score += 4.0
    for needle in needles:
        if needle and needle in text:
            score += 1.0
    mem_text = (mem["content"] if "content" in mem.keys() else "").lower()
    if mem_text and text and (mem_text in text or text in mem_text):
        score += 3.0
    return score


async def _fetch_chatroom_source_rows_by_ids(source_ids: list[str]) -> list[dict]:
    rows = []
    user_name, ai_name, connor_name = get_chatroom_names()
    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name, **_seat_name_map()}
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        for source_id in source_ids:
            if ":" not in source_id:
                continue
            prefix, raw_id = source_id.split(":", 1)
            if prefix != "chatroom":
                continue
            cur = await db.execute(
                "SELECT id, sender, content, created_at FROM chatroom_messages WHERE id=? AND sender != 'system'",
                (raw_id,),
            )
            row = await cur.fetchone()
            if row:
                rows.append({
                    "id": f"chatroom:{row['id']}",
                    "role": "assistant" if _is_ai_sender(row["sender"]) else "user",
                    "name": name_map.get(row["sender"], row["sender"]),
                    "content": row["content"],
                    "created_at": row["created_at"],
                })
    return rows


class ConfigUpdate(BaseModel):
    connor_url: Optional[str] = None
    connor_poll_interval: Optional[float] = None
    connor_poll_timeout: Optional[int] = None
    connor_name: Optional[str] = None
    connor_persona: Optional[str] = None
    connor_persona_sections: Optional[Dict[str, str]] = None
    connor_persona_evolution_enabled: Optional[bool] = None
    connor_persona_extra: Optional[str] = None
    connor_persona_extra_enabled: Optional[bool] = None
    tts_enabled: Optional[bool] = None
    tts_aion_voice: Optional[str] = None
    tts_connor_voice: Optional[str] = None
    reply_order: Optional[str] = None
    speak_order: Optional[list[str]] = None
    connor_model: Optional[str] = None
    aion_model: Optional[str] = None
    ambient_voice_enabled: Optional[bool] = None
    ambient_voice_wake_word: Optional[str] = None
    ambient_voice_stop_word: Optional[str] = None
    ambient_voice_min_chars: Optional[int] = None
    ambient_voice_interval_seconds: Optional[int] = None
    ambient_voice_cooldown_seconds: Optional[int] = None


class ChatroomSettingsUpdate(ConfigUpdate):
    title: Optional[str] = None
    context_limit: Optional[int] = None
    ai_chat_rounds: Optional[int] = None


def _apply_config_update(cfg: dict, body: ConfigUpdate) -> dict:
    values = body.model_dump(exclude_none=True)
    from config import CODEX_ONLY_FOR_LUCIEN, codex_forbidden
    if codex_forbidden("aion", values.get("aion_model")):
        raise HTTPException(status_code=400, detail=CODEX_ONLY_FOR_LUCIEN)
    allowed = {
        "connor_url", "connor_poll_interval", "connor_poll_timeout", "connor_name",
        "connor_persona", "connor_persona_sections", "connor_persona_evolution_enabled",
        "connor_persona_extra", "connor_persona_extra_enabled", "tts_enabled",
        "tts_aion_voice", "tts_connor_voice", "connor_model", "aion_model",
        "ambient_voice_enabled", "ambient_voice_wake_word", "ambient_voice_stop_word",
        "ambient_voice_min_chars", "ambient_voice_interval_seconds", "ambient_voice_cooldown_seconds",
    }
    for key in allowed:
        if key in values:
            cfg[key] = values[key]
    if body.connor_persona is not None and body.connor_persona_sections is None:
        cfg["connor_persona_sections"] = {}
    if body.reply_order in ("aion", "connor", "random", "manual", "custom"):
        cfg["reply_order"] = body.reply_order
    if body.speak_order is not None:  # 只认家里的身份，去重；没排的人会接在最后
        known = {"aion", "connor", *seat_chat.SEAT_ACTORS}
        cfg["speak_order"] = list(dict.fromkeys(a for a in body.speak_order if a in known))[:12]
    if body.connor_model is not None:
        cfg["connor_model"] = body.connor_model or "Codex"
    if body.ambient_voice_wake_word is not None:
        cfg["ambient_voice_wake_word"] = (body.ambient_voice_wake_word or "").strip() or "现在立刻唤醒"
    if body.ambient_voice_stop_word is not None:
        cfg["ambient_voice_stop_word"] = (body.ambient_voice_stop_word or "").strip() or "结束立刻唤醒"
    if body.ambient_voice_min_chars is not None:
        cfg["ambient_voice_min_chars"] = _clamp_int(body.ambient_voice_min_chars, 500, 80, 2000)
    if body.ambient_voice_interval_seconds is not None:
        cfg["ambient_voice_interval_seconds"] = _clamp_int(body.ambient_voice_interval_seconds, 120, 20, 600)
    if body.ambient_voice_cooldown_seconds is not None:
        cfg["ambient_voice_cooldown_seconds"] = _clamp_int(body.ambient_voice_cooldown_seconds, 180, 30, 1800)
    return cfg


# ══════════════════════════════════════════════════
#  配置
# ══════════════════════════════════════════════════

def _public_chatroom_config(cfg: dict) -> dict:
    from config import load_worldbook
    wb = load_worldbook()
    return {
        **cfg,
        "connor_online": None,
        "ai_name": wb.get("ai_name", "AI"),
        "user_name": wb.get("user_name", "你"),
        "group_members": [{"id": a, "names": group_mentions.names_for(a)}
                          for a in ["aion", "connor"] + _group_seat_members()],
    }

@router.get("/config")
async def get_config():
    return _public_chatroom_config(load_chatroom_config())


def _sync_model_cards(before: dict, cfg: dict) -> None:
    """群聊设置里给小克 / Lucien 换了模型：名片上的「TA 自己的模型」跟着换（11-03，和私聊同一个设置）。
    只在这次保存真的改了模型时才同步：别的设置（比如上下文条数）一起保存时带回来的旧模型不算换（Codex §132 M2）。"""
    import actors
    for actor_id, key in (("aion", "aion_model"), ("connor", "connor_model")):
        new = str(cfg.get(key) or "").strip()
        if new and new != str(before.get(key) or "").strip():
            actors.set_own_model_from_elsewhere(actor_id, new)


@router.put("/config")
async def update_config(body: ConfigUpdate):
    before = load_chatroom_config()
    cfg = _apply_config_update(dict(before), body)
    _sync_model_cards(before, cfg)
    save_chatroom_config(cfg)
    if body.ambient_voice_enabled is False:
        global _AMBIENT_ACTIVE_LISTENER
        if _AMBIENT_ACTIVE_LISTENER:
            _AMBIENT_ACTIVE_LISTENER = {}
            await _ambient_listener_broadcast()
    await broadcast_synced(manager, {
        "type": "chatroom_settings_updated",
        "data": {"room_id": None, "config": cfg},
    })
    return {"ok": True, "config": cfg}


@router.get("/ambient-voice/listener")
async def ambient_voice_listener_state():
    return {"ok": True, "listener": _ambient_listener_state()}


@router.post("/ambient-voice/claim")
async def ambient_voice_listener_claim(body: AmbientVoiceListenerClaim):
    global _AMBIENT_ACTIVE_LISTENER
    cfg = load_chatroom_config()
    if not cfg.get("ambient_voice_enabled"):
        return {"ok": False, "claimed": False, "reason": "disabled", "listener": _ambient_listener_state()}

    client_id = (body.client_id or "").strip()[:120]
    if not client_id:
        raise HTTPException(status_code=400, detail="client_id is required")

    now = time.time()
    _ambient_listener_prune(now)
    current = _AMBIENT_ACTIVE_LISTENER
    if current and current.get("client_id") != client_id and not body.takeover:
        return {"ok": True, "claimed": False, "reason": "occupied", "listener": _ambient_listener_state(now)}

    changed = (
        not current
        or current.get("client_id") != client_id
        or current.get("source") != (body.source or "browser").strip()[:40]
        or current.get("label") != (body.label or "").strip()[:80]
        or current.get("room_id") != (body.room_id or "").strip()[:120]
    )
    _AMBIENT_ACTIVE_LISTENER = {
        "client_id": client_id,
        "room_id": (body.room_id or "").strip()[:120],
        "source": (body.source or "browser").strip()[:40],
        "label": (body.label or "").strip()[:80],
        "updated_at": now,
    }
    if changed:
        await _ambient_listener_broadcast()
    return {"ok": True, "claimed": True, "listener": _ambient_listener_state(now)}


@router.post("/ambient-voice/release")
async def ambient_voice_listener_release(body: AmbientVoiceListenerRelease):
    global _AMBIENT_ACTIVE_LISTENER
    client_id = (body.client_id or "").strip()
    released = False
    _ambient_listener_prune()
    if client_id and _AMBIENT_ACTIVE_LISTENER.get("client_id") == client_id:
        _AMBIENT_ACTIVE_LISTENER = {}
        released = True
        await _ambient_listener_broadcast()
    return {"ok": True, "released": released, "listener": _ambient_listener_state()}


@router.get("/connor-status")
async def connor_status():
    online = await check_connor_online()
    return {"online": online}


# ══════════════════════════════════════════════════
#  聊天室附件上传
# ══════════════════════════════════════════════════

@router.post("/upload")
async def chatroom_upload(file: UploadFile = File(...)):
    """聊天室专用附件上传，保存到 Connor-Codex/uploads/YYYY-MM-DD/"""
    base_type = (file.content_type or "").split(";")[0].strip()
    if base_type not in ALLOWED_UPLOAD_TYPES:
        return {"error": f"不支持的文件类型: {file.content_type}"}
    ext = mimetypes.guess_extension(base_type) or ".jpg"
    if ext == ".jpe":
        ext = ".jpg"
    content = await file.read()
    if len(content) > 100 * 1024 * 1024:
        return {"error": "文件太大，最大 100MB"}
    day_dir = _cr_upload_dir()
    fname = f"{int(time.time()*1000)}{ext}"
    fpath = day_dir / fname
    fpath.write_bytes(content)
    url = f"/cr-uploads/{date.today().isoformat()}/{fname}"
    return {"url": url, "type": file.content_type, "name": file.filename}


# ══════════════════════════════════════════════════
#  房间 CRUD
# ══════════════════════════════════════════════════

@router.get("/rooms")
async def list_rooms():
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT r.*, "
            "(SELECT COUNT(*) FROM chatroom_messages m WHERE m.room_id = r.id) AS message_count "
            "FROM chatroom_rooms r ORDER BY r.updated_at DESC"
        )
        rows = await cur.fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["context_limit"] = item.get("context_minutes", 30)
            result.append(item)
        return result


@router.get("/rooms/{room_id}/settings")
async def get_room_settings(room_id: str):
    """One RTT for the setting panel's authoritative room and global values."""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="房间不存在")
    room = dict(row)
    room["context_limit"] = room.get("context_minutes", 30)
    return {"room": room, "config": _public_chatroom_config(load_chatroom_config())}


@router.patch("/rooms/{room_id}/settings")
async def patch_room_settings(room_id: str, body: ChatroomSettingsUpdate):
    """Save all visible setting fields in one idempotent request."""
    _apply_config_update(load_chatroom_config(), body)  # 先校验（Codex 只给 Lucien 等），不合规就什么都不改
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        if not await cur.fetchone():
            raise HTTPException(status_code=404, detail="房间不存在")

        sets, values = [], []
        if body.title is not None:
            sets.append("title=?")
            values.append(body.title)
        if body.context_limit is not None:
            sets.append("context_minutes=?")
            values.append(_clamp_int(body.context_limit, 30, 1, 500))
        if body.ai_chat_rounds is not None:
            sets.append("ai_chat_rounds=?")
            values.append(_clamp_int(body.ai_chat_rounds, 1, 1, 20))
        if sets:
            sets.append("updated_at=?")
            values.extend([time.time(), room_id])
            await db.execute(f"UPDATE chatroom_rooms SET {', '.join(sets)} WHERE id=?", values)

        # Atomic file replacement happens before the DB commit.  A failed file
        # write therefore rolls back the room update instead of reporting a
        # misleading partial success.
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        room = dict(await cur.fetchone())
        room["context_limit"] = room.get("context_minutes", 30)
        # 读最新配置 → 只合并这次明确提交的字段 → 同步名片 → 写回，中间没有 await，
        # 别处（名片、PUT /config）的写入不会被这里的旧快照盖掉（Codex §133 R2）。
        # 配置文件在数据库提交前写好：后面登记同步事件失败时房间改动会回滚，配置这次已经存下
        before = load_chatroom_config()
        cfg = _apply_config_update(dict(before), body)
        _sync_model_cards(before, cfg)
        save_chatroom_config(cfg)
        public_cfg = _public_chatroom_config(cfg)
        payload = {"room_id": room_id, "room": room, "config": public_cfg}
        sync_event = {"type": "chatroom_settings_updated", "data": payload}
        seq = await append_sync_event(db, sync_event)
        await db.commit()

    # The HTTP save result no longer waits for every WebSocket client.
    spawn_generation_task(manager.broadcast(attach_sync_seq(sync_event, seq)))
    spawn_generation_task(manager.broadcast({"type": "chatroom_room_updated", "data": {
        "id": room_id,
        "title": room.get("title"),
        "context_limit": room.get("context_limit"),
        "context_minutes": room.get("context_minutes"),
        "ai_chat_rounds": room.get("ai_chat_rounds"),
    }}))
    return {"ok": True, **payload}


@router.post("/rooms")
async def create_room(body: RoomCreate):
    now = time.time()
    # 一下子开好几个窗口时时间戳可能相同（Windows 时钟精度粗）：加一段随机数防撞
    room_id = f"cr_{time.time_ns()}{secrets.token_hex(2)}"
    actor = ""
    title = body.title
    if body.type == seat_chat.SEAT_ROOM_TYPE:
        actor = (body.actor or "").strip()
        seat = actors_registry.get_actor(actor) if actor in seat_chat.SEAT_ACTORS else None
        if not seat or not seat.get("enabled"):
            raise HTTPException(status_code=400, detail="没有这个座位，或座位还没启用")
        if title in ("", "新聊天室"):
            title = f"和 {seat['name']} 私聊"
        room_id = f"cr_{time.time_ns()}{secrets.token_hex(2)}_{actor}"
    elif body.type not in ("group", "connor_1v1"):
        raise HTTPException(status_code=400, detail="不认识的房间类型")

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if body.type == "group" and body.ensure_group:
            # 检查和新建在同一个写事务里：两个页面同时进来也只会建一个
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT id FROM chatroom_rooms WHERE type='group' AND id NOT GLOB 'billiards_*' "
                "ORDER BY updated_at DESC LIMIT 1")
            existing = await cur.fetchone()
            if existing:
                await db.rollback()
                return await get_room(existing["id"])
        if actor and not body.new_window:
            # 「去和 TA 私聊」：回到 TA 最近用的那个窗口；要开新的窗口时带 new_window。
            # 查和建在同一个写事务里：归巢打包和聊天室同时进来也只建一个（复审 M2）；
            # 手动开新窗口（new_window）照旧可以有好几个，不加唯一索引
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT id FROM chatroom_rooms WHERE type=? AND actor=? ORDER BY updated_at DESC LIMIT 1",
                (body.type, actor))
            existing = await cur.fetchone()
            if existing:
                await db.rollback()
                return await get_room(existing["id"])
        await db.execute(
            "INSERT INTO chatroom_rooms (id, title, type, aion_persona, connor_persona, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (room_id, title, body.type, "", "", actor, now, now),
        )
        await db.commit()

    room = {
        "id": room_id, "title": title, "type": body.type, "actor": actor,
        "aion_persona": "", "connor_persona": "",
        "context_limit": 30, "context_minutes": 30, "ai_chat_rounds": 1,
        "created_at": now, "updated_at": now, "message_count": 0,
    }
    await manager.broadcast({"type": "chatroom_room_created", "data": room})
    return room


@router.put("/rooms/{room_id}")
async def update_room(room_id: str, body: RoomUpdate):
    async with get_db() as db:
        sets, vals = [], []
        for field in ["title", "ai_chat_rounds"]:
            v = getattr(body, field, None)
            if v is not None:
                sets.append(f"{field}=?")
                vals.append(v)
        context_limit = body.context_limit if body.context_limit is not None else body.context_minutes
        if context_limit is not None:
            sets.append("context_minutes=?")
            vals.append(context_limit)
        if sets:
            sets.append("updated_at=?")
            vals.append(time.time())
            vals.append(room_id)
            await db.execute(f"UPDATE chatroom_rooms SET {', '.join(sets)} WHERE id=?", vals)
            await db.commit()
    payload = {"id": room_id, **body.dict(exclude_none=True)}
    if context_limit is not None:
        payload["context_limit"] = context_limit
        payload["context_minutes"] = context_limit
    await manager.broadcast({"type": "chatroom_room_updated", "data": payload})
    return {"ok": True}


@router.delete("/rooms/{room_id}")
async def delete_room(room_id: str):
    async with get_db() as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("DELETE FROM chatroom_rooms WHERE id=?", (room_id,))
        # 清理锚点（记忆跨房间共享，不随房间删除）
        await db.execute("DELETE FROM chatroom_digest_anchors WHERE room_id=?", (room_id,))
        await db.commit()
    await manager.broadcast({"type": "chatroom_room_deleted", "data": {"id": room_id}})
    return {"ok": True}


@router.get("/rooms/{room_id}")
async def get_room(room_id: str):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
        if not row:
            return {"error": "房间不存在"}
        room = dict(row)
        room["context_limit"] = room.get("context_minutes", 30)
        return room


# ══════════════════════════════════════════════════
#  消息
# ══════════════════════════════════════════════════

@router.get("/rooms/{room_id}/messages")
async def list_messages(room_id: str, limit: int = Query(50, ge=1, le=500), before: Optional[float] = Query(None)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if before:
            cur = await db.execute(
                "SELECT * FROM chatroom_messages WHERE room_id=? AND created_at<? ORDER BY created_at DESC LIMIT ?",
                (room_id, before, limit),
            )
        else:
            cur = await db.execute(
                "SELECT * FROM chatroom_messages WHERE room_id=? ORDER BY created_at DESC LIMIT ?",
                (room_id, limit),
            )
        rows = await cur.fetchall()
        result = []
        for r in reversed(rows):
            d = dict(r)
            d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
            result.append(d)
        return result


def _like_escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _chatroom_message_dict(row: aiosqlite.Row) -> dict:
    d = dict(row)
    d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
    return d


@router.get("/rooms/{room_id}/messages/search")
async def search_messages(room_id: str, q: str = Query(..., min_length=1, max_length=80), limit: int = Query(50, ge=1, le=100)):
    keyword = q.strip()
    if not keyword:
        return {"items": []}
    like = f"%{_like_escape(keyword)}%"
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM chatroom_messages "
            "WHERE room_id=? AND COALESCE(content,'') LIKE ? ESCAPE '\\' "
            "ORDER BY created_at DESC LIMIT ?",
            (room_id, like, limit),
        )
        rows = await cur.fetchall()
    return {"items": [_chatroom_message_dict(r) for r in rows]}


@router.get("/rooms/{room_id}/messages/around/{msg_id}")
async def messages_around(room_id: str, msg_id: str, before_count: int = Query(60, ge=10, le=200), after_count: int = Query(30, ge=0, le=100)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE room_id=? AND id=?", (room_id, msg_id))
        target = await cur.fetchone()
        if not target:
            return {"ok": False, "error": "message not found", "messages": []}
        target_ts = target["created_at"]
        cur = await db.execute(
            "SELECT * FROM chatroom_messages "
            "WHERE room_id=? AND (created_at<? OR id=?) "
            "ORDER BY created_at DESC LIMIT ?",
            (room_id, target_ts, msg_id, before_count + 1),
        )
        older_rows = list(await cur.fetchall())
        cur = await db.execute(
            "SELECT * FROM chatroom_messages WHERE room_id=? AND created_at>? "
            "ORDER BY created_at ASC LIMIT ?",
            (room_id, target_ts, after_count),
        )
        newer_rows = list(await cur.fetchall())

    older_rows.reverse()
    messages = [_chatroom_message_dict(r) for r in older_rows + newer_rows]
    return {
        "ok": True,
        "target_id": msg_id,
        "messages": messages,
        "has_more_older": len(older_rows) >= before_count + 1,
    }


@router.delete("/messages/{msg_id}")
async def delete_message(msg_id: str):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT room_id FROM chatroom_messages WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        if row:
            await db.execute("DELETE FROM chatroom_messages WHERE id=?", (msg_id,))
            await db.commit()
            await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": msg_id, "room_id": row["room_id"]}})
    return {"ok": True}


@router.post("/rooms/{scope}/messages/{msg_id}/rich-ui-state")
async def save_rich_ui_state(scope: str, msg_id: str, body: UIStateRequest):
    try:
        async with get_db() as db:
            state = await save_state(db, "room", scope, msg_id, body)
    except StateMissing:
        raise HTTPException(status_code=404, detail="小界面已不存在")
    except StateConflict:
        raise HTTPException(status_code=409, detail="进度或消息已变化，请刷新后再试")
    except StateInvalid:
        raise HTTPException(status_code=400, detail="小界面进度无效")
    return {"state": state}


@router.put("/messages/{msg_id}")
async def update_message(msg_id: str, body: MsgUpdate):
    """Save an AI text correction without invoking reply/command processing."""
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="内容不能为空")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        msg = await cur.fetchone()
        if not msg:
            raise HTTPException(status_code=404, detail="消息不存在")
        if not _is_ai_sender(msg["sender"]):
            raise HTTPException(status_code=400, detail="这里只能编辑 AI 回复")
        data = _chatroom_message_dict(msg)
        if body.content != msg["content"]:
            cleaned = without_ui_attachments(data["attachments"])
            if cleaned != data["attachments"]:
                data["attachments"] = cleaned
                await db.execute("UPDATE chatroom_messages SET attachments=? WHERE id=?", (json.dumps(cleaned, ensure_ascii=False), msg_id))
        await db.execute("UPDATE chatroom_messages SET content=? WHERE id=?", (body.content, msg_id))
        await db.commit()
        data["content"] = body.content
    await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": data})
    return {"ok": True, "message": data}


@router.put("/rooms/{room_id}/messages/{msg_id}/reaction")
async def update_group_reaction(room_id: str, msg_id: str, body: GroupReactionUpdate):
    """Owner reaction. Identity is always user, never supplied by client."""
    async def publish(msg):
        await broadcast_synced(manager, {"type":"chatroom_msg_updated","data":msg})
    try:
        ok = await group_reactions.set_reaction(room_id=room_id, msg_id=msg_id, speaker="user",
                                               emoji=body.emoji, get_db=get_db, publish=publish)
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(400, str(exc)) from None
    if not ok:
        raise HTTPException(404, "该群消息不能回应")
    # Read current row after commit (including concurrently added reactions).
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        row = await (await db.execute("SELECT * FROM chatroom_messages WHERE id=? AND room_id=?", (msg_id,room_id))).fetchone()
    if not row:
        raise HTTPException(404, "消息已删除")
    return {"ok":True,"message":_chatroom_message_dict(row)}


@router.patch("/messages/{msg_id}/feedback")
async def update_message_feedback(msg_id: str, body: MessageFeedbackUpdate):
    rating = (body.rating or "").strip().lower()
    reason = (body.reason or "").strip()
    if rating not in ("like", "dislike"):
        raise HTTPException(status_code=400, detail="rating must be like or dislike")
    if not reason:
        raise HTTPException(status_code=400, detail="reason is required")
    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT m.*, r.type AS room_type, COALESCE(r.actor, '') AS room_actor FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id WHERE m.id=?",
            (msg_id,),
        )
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="message not found")
        can_rate = (
            row["room_type"] == "group" and row["sender"] in ("aion", "connor", *seat_chat.SEAT_ACTORS)
        ) or (
            row["room_type"] == "connor_1v1" and row["sender"] == "connor"
        ) or (
            row["room_type"] == seat_chat.SEAT_ROOM_TYPE and row["sender"] in seat_chat.SEAT_ACTORS
            and row["sender"] == row["room_actor"]
        )
        if not can_rate:
            raise HTTPException(status_code=400, detail="only AI messages can be rated here")
        created_at = row["ai_feedback_created_at"] or now
        await db.execute(
            "UPDATE chatroom_messages SET ai_feedback_rating=?, ai_feedback_reason=?, "
            "ai_feedback_created_at=?, ai_feedback_updated_at=? WHERE id=?",
            (rating, reason, created_at, now, msg_id),
        )
        await db.commit()
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        updated = await cur.fetchone()
        data = _chatroom_message_dict(updated)
        await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": data})
    return {"ok": True, "message": data}


# ══════════════════════════════════════════════════
#  发送消息 + AI 回复 (SSE)
# ══════════════════════════════════════════════════

class MessageBlocked(RuntimeError):
    """写入前核对没过：这条消息不发。"""


async def _save_msg(
    room_id: str,
    sender: str,
    content: str,
    msg_id: str = None,
    attachments: list = None,
    *,
    auto_tts: bool = True,
    reasoning_content: str = "",
    usage_meta: dict | None = None,
    dedupe_key: str | None = None,
    dedupe_target_type: str = "chatroom",
    dedupe_target_id: str = "",
    guard=None,
) -> dict:
    """保存消息到数据库。

    guard：可选，写入前最后一刻调用（链接预览、查重这些等待都做完以后，和 INSERT 之间没有等待）。
    返回非空字符串表示不该发了，抛 MessageBlocked，什么都不写（Codex §143：小红书随便逛分享前再核对）。"""
    now = time.time()
    if not msg_id:
        msg_id = f"cm_{int(now * 1000)}_{sender[:1]}"
    att_list = without_ui_attachments(attachments) + reply_usage.attachments(usage_meta)
    if sender != "system":
        att_list = [a for a in att_list if not isinstance(a,dict) or a.get("type") != "keepsake_notice"]
    if sender != "system":
        if sender == "user":
            from xhs_shared_link import user_cards
            att_list = await user_cards(content, att_list)
        att_list = await _with_link_previews(content, att_list)
        if sender in ("aion", "connor"):
            content = strip_urls_for_message(content)
    else:
        att_list = _dedupe_chatroom_attachments(list(att_list))
    att_list += take_ui_attachments(usage_meta, success=_is_ai_sender(sender))
    att_list = await with_band_vibration_attachment(msg_id, att_list)
    att_json = json.dumps(att_list, ensure_ascii=False) if att_list else "[]"
    duplicate_msg = None
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        if dedupe_key:
            duplicate = await reserve_message_ingress(
                db,
                dedupe_key=dedupe_key,
                target_type=dedupe_target_type,
                target_id=dedupe_target_id or room_id,
                message_id=msg_id,
                now=now,
            )
            if duplicate:
                cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (duplicate.get("message_id", ""),))
                row = await cur.fetchone()
                if row:
                    duplicate_msg = _chatroom_msg_from_row(row)
                    duplicate_msg["duplicate"] = True
                else:
                    await db.execute("DELETE FROM message_ingress_dedupe WHERE dedupe_key=?", (dedupe_key,))
                    duplicate = await reserve_message_ingress(
                        db,
                        dedupe_key=dedupe_key,
                        target_type=dedupe_target_type,
                        target_id=dedupe_target_id or room_id,
                        message_id=msg_id,
                        now=now,
                    )
        if not duplicate_msg:
            blocked = guard() if guard else ""
            if blocked:
                raise MessageBlocked(blocked)  # 还没提交：查重占位跟着回滚
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, attachments, reasoning_content, created_at) VALUES (?,?,?,?,?,?,?)",
                (msg_id, room_id, sender, content, att_json, reasoning_content, now),
            )
            await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (now, room_id))
        await db.commit()
    if duplicate_msg:
        return duplicate_msg
    scope = current_generation()
    if scope and msg_id in scope.partials:
        scope.partials[msg_id]["saved"] = True
    msg = {"id": msg_id, "room_id": room_id, "sender": sender, "content": content,
           "created_at": now, "attachments": att_list, "reasoning_content": reasoning_content}
    await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": msg})

    if auto_tts and content.strip():
        voice = _chatroom_auto_tts_voice(sender)
        if voice:
            synthesize_message_tts_later(msg_id, content, voice, manager)

    # Connor 相关消息产生时重置自动总结计时器（私聊和群聊都触发）
    async with get_db() as _db:
        _db.row_factory = aiosqlite.Row
        _cur = await _db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))
        _room = await _cur.fetchone()
        if _room and _room["type"] in ("connor_1v1", "group"):
            connor_1v1_on_message()

    return msg


async def _load_followup_messages(room_id: str, limit: int = 10) -> list[dict]:
    """工具追加回复（搜索、看监控、周边等）用的最近聊天：私聊窗口算上这位 AI 和她所有的私聊窗口
    （窗口只帮她整理），群就是这个群。追加回复仍存回 room_id。"""
    room, msgs = await _load_room_and_messages(room_id, limit=limit)
    if not room or room.get("type") not in ("connor_1v1", seat_chat.SEAT_ROOM_TYPE):
        return msgs
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT m.* FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
            "WHERE r.type = ? AND (r.type = 'connor_1v1' OR r.actor = ?) "
            "ORDER BY m.created_at DESC LIMIT ?",
            (room["type"], room.get("actor") or "", limit),
        )
        rows = await cur.fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
        out.append(d)
    return out


async def _load_room_and_messages(room_id: str, limit: int = 50) -> tuple[dict, list[dict]]:
    """加载房间信息和最近消息"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_rooms WHERE id=?", (room_id,))
        room = await cur.fetchone()
        if not room:
            return None, []
        room = dict(room)

        cur = await db.execute(
            "SELECT * FROM chatroom_messages WHERE room_id=? ORDER BY created_at DESC LIMIT ?",
            (room_id, limit),
        )
        rows = await cur.fetchall()
        msgs = []
        for r in reversed(rows):
            d = dict(r)
            d["attachments"] = json.loads(d.get("attachments") or "[]") if d.get("attachments") else []
            msgs.append(d)
    return room, msgs


def _is_manual_group_reply_mode() -> bool:
    return load_chatroom_config().get("reply_order", "random") == "manual"


async def _save_cancelled_reply(scope):
    return await save_cancelled_replies(scope, _visible_chatroom_text)


@router.get("/rooms/{room_id}/generation-status")
async def get_generation_status(room_id: str, generation_id: str = Query(..., max_length=128)):
    return generation_status("chatroom", room_id, generation_id)


@router.post("/rooms/{room_id}/abort")
async def abort_generation(room_id: str, generation_id: str | None = Query(None, max_length=128)):
    return await cancel_generation("chatroom", room_id, generation_id)


@router.post("/rooms/{room_id}/send")
@cancellable("chatroom", _save_cancelled_reply)
async def send_message(room_id: str, body: MsgSend, request: Request = None):
    """用户发消息，触发 AI 回复"""

    import jasper_agent_client as native_jasper
    native_home = await _native_home_authorize(request, room_id, attachments=body.voice_attachments or body.attachments) if native_jasper.home_selected() else False

    # 保存用户消息（语音消息保存完整附件元数据）
    save_atts = body.voice_attachments if body.voice_attachments else body.attachments
    dedupe_key = build_message_dedupe_key(
        target_type="chatroom",
        target_id=room_id,
        sender="user",
        content=body.content,
        attachments=save_atts,
    )
    user_msg = await _save_msg(
        room_id,
        "user",
        body.content,
        attachments=save_atts,
        dedupe_key=dedupe_key,
        dedupe_target_type="chatroom",
        dedupe_target_id=room_id,
    )
    if user_msg.get("duplicate"):
        duplicate_data = dict(user_msg)
        duplicate_data.pop("duplicate", None)
        await broadcast_synced(manager, {"type": "chatroom_msg_created", "data": duplicate_data})
        return _done_streaming_response()

    # 检测用户消息中的 [转账给XXX：N元] 或 [转账：N元] → 根据收款人路由到对应钱包
    if body.content:
        user_transfer_matches = TRANSFER_CMD_PATTERN.findall(body.content)
        _, ai_name, connor_name = get_chatroom_names()
        room_seat = await _room_seat(room_id) if user_transfer_matches else ""
        from routes.seat_wallet import SEATS as _WALLET_SEATS
        transfer_names = {"aion": ai_name, "connor": connor_name,
                          **{a: _name_for_identity(a) for a in _WALLET_SEATS}}
        for t_recipient, t_amount_str in user_transfer_matches:
            try:
                t_val = float(t_amount_str)
                payee = _transfer_recipient(t_recipient, room_seat, transfer_names)
                if payee == "ambiguous":
                    await _chatroom_sys_msg(room_id, f"（「{(t_recipient or '').strip()}」有重名，这笔 {t_val:g} 元没入账，"
                                                     "请用转账按钮选人）", asyncio.Queue())
                    continue
                if payee in _WALLET_SEATS:  # 座位钱包
                    from routes.seat_wallet import credit_from_user
                    await credit_from_user(payee, t_val, f"用户转账给{_name_for_identity(payee)} {t_val}元")
                    print(f"[SEAT_WALLET] 用户转账给{payee}: {t_val}元")
                    continue
                if payee == "aion":
                    # Aion 钱包
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"wt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'wallet_user', t_val, f'用户转账给{ai_name} {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await manager.broadcast({"type": "wallet_update"})
                    print(f"[WALLET] 用户转账给{ai_name}: {t_val}元")
                else:
                    # Connor 钱包（默认）
                    async with get_db() as t_db:
                        t_now = time.time()
                        t_id = f"cwt_{int(t_now*1000)}"
                        await t_db.execute(
                            "INSERT INTO bookkeeping (id, record_type, amount, description, created_at) VALUES (?,?,?,?,?)",
                            (t_id, 'connor_wallet_user', t_val, f'用户转账给{connor_name} {t_val}元', t_now)
                        )
                        await t_db.commit()
                    await manager.broadcast({"type": "connor_wallet_update"})
                    print(f"[CONNOR_WALLET] 用户转账给{connor_name}: {t_val}元")
            except (ValueError, Exception):
                pass

    # 加载房间信息
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    await record_chatroom_active(room_id, room_type)
    model_key, connor_model_key = _room_models(body)

    # ── 更新用户最后活跃窗口追踪 ──
    if room_type == "group":
        # 群聊：两侧都更新为群聊
        # 用户在 Aion 参与的群聊发消息时，也视为正在聊天，推迟哨兵巡逻。
        cam.reset_patrol_timer()
    context_limit = room.get("context_minutes", 30)

    # TTS 参数
    tts_enabled = body.tts_enabled
    tts_aion_voice = body.tts_aion_voice
    tts_connor_voice = body.tts_connor_voice
    whisper_mode = body.whisper_mode

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == "group" and body.content and await _turtle_soup(room_id, "user", body.content, _q, can_start=True):
                _, fresh = await _load_room_and_messages(room_id)  # 带上汤主刚回的话（不改外层的 room）
                msgs[:] = fresh or msgs
            if room_type == seat_chat.SEAT_ROOM_TYPE:
                await _generate_seat_reply(room_id, room, msgs, _q, context_limit, native_home=native_home, native_turn_id=user_msg.get("id"))
            elif room_type == "connor_1v1":
                # Connor 单聊：只请求 Connor
                await _generate_connor_reply(room_id, room, msgs, _q, context_limit,
                                             connor_model_key=connor_model_key,
                                             tts_enabled=tts_enabled, tts_connor_voice=tts_connor_voice,
                                             whisper_mode=whisper_mode)
            elif _is_manual_group_reply_mode():
                return
            else:
                # 群聊：Aion 和 Connor 都回复
                await _generate_group_replies(room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
                                              tts_enabled=tts_enabled, tts_aion_voice=tts_aion_voice, tts_connor_voice=tts_connor_voice,
                                              whisper_mode=whisper_mode, native_home=native_home, native_turn_id=user_msg.get("id"))
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        last = time.monotonic()
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                if time.monotonic() - last > 8:
                    print(f"[chatroom] 回复说完后又等了 {time.monotonic() - last:.0f} 秒才结束")
                break
            last = time.monotonic()
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/rooms/{room_id}/reply-once")
@cancellable("chatroom", _save_cancelled_reply)
async def reply_once(room_id: str, body: ReplyOnceTrigger, request: Request = None):
    """指定群聊中的某一位 AI 单独回复一次。"""
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}
    if room["type"] != "group":
        return {"error": "仅群聊支持指定回复"}

    speaker = (body.speaker or "").strip().lower()
    native_home = await _native_home_authorize(request, room_id, target=speaker)
    if speaker in seat_chat.SEAT_ACTORS:  # 手动轮流也能点狗蛋等座位说话（要已经入住、准备好）
        try:
            if native_home:
                _native_jasper_ready()
            else:
                seat_chat.check_ready(speaker)
        except seat_chat.SeatNotReady as exc:
            return {"error": str(exc)}
    elif speaker not in ("aion", "connor"):
        return {"error": "speaker must be 'aion', 'connor' or a seat"}

    cam.reset_patrol_timer()

    context_limit = room.get("context_minutes", 30)
    query_text = memory_hub_bridge.spoken_text(msgs[-1]["content"], msgs[-1].get("attachments")) if msgs else ""
    model_key, connor_model_key = _room_models(body)

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if speaker in seat_chat.SEAT_ACTORS:
                await _generate_seat_reply(room_id, room, msgs, _q, context_limit, actor=speaker, group=True, native_home=native_home)
            elif speaker == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/rooms/{room_id}/ambient-voice/evaluate")
async def ambient_voice_evaluate(room_id: str, body: AmbientVoiceEvaluate):
    """当前前端环境侦听：ASR 文本先经哨兵筛选，必要时随机唤醒一位群聊 AI。"""
    cfg = load_chatroom_config()
    if not cfg.get("ambient_voice_enabled"):
        return {"ok": True, "triggered": False, "skipped": "disabled"}

    transcript = _ambient_excerpt(body.transcript, 3000)
    if len(transcript) < 4:
        return {"ok": True, "triggered": False, "skipped": "too_short"}

    listener = _ambient_listener_state()
    listener_client_id = (body.listener_client_id or "").strip()
    if listener.get("active") and listener_client_id and listener.get("client_id") != listener_client_id:
        return {
            "ok": True,
            "triggered": False,
            "skipped": "listener_lost",
            "listener": listener,
        }
    if listener.get("active") and not listener_client_id:
        return {
            "ok": True,
            "triggered": False,
            "skipped": "listener_required",
            "listener": listener,
        }
    if not listener.get("active") and listener_client_id:
        return {"ok": True, "triggered": False, "skipped": "listener_expired", "listener": listener}

    room, _ = await _load_room_and_messages(room_id, limit=5)
    if not room:
        return {"ok": False, "triggered": False, "error": "room_not_found"}
    if room.get("type") != "group":
        debug_payload = await _emit_ambient_voice_debug(room_id=room_id, transcript=transcript, skipped="not_group_room")
        return {"ok": True, "triggered": False, "skipped": "not_group_room", "debug": debug_payload}
    if room_id in _AMBIENT_GENERATING_ROOMS:
        debug_payload = await _emit_ambient_voice_debug(room_id=room_id, transcript=transcript, skipped="already_generating")
        return {"ok": True, "triggered": False, "skipped": "already_generating", "debug": debug_payload}

    forced = bool(body.forced)
    source_label = (body.listener_label or body.listener_source or "当前设备麦克风").strip()[:80]
    now = time.time()
    cooldown = _clamp_int(cfg.get("ambient_voice_cooldown_seconds"), 180, 30, 1800)
    last = _AMBIENT_LAST_TRIGGER_BY_ROOM.get(room_id, 0)
    if not forced and last and now - last < cooldown:
        remaining = max(0, int(cooldown - (now - last)))
        debug_payload = await _emit_ambient_voice_debug(
            room_id=room_id,
            transcript=transcript,
            skipped="cooldown",
            decision={
                "should_wake": False,
                "reason": f"冷却中，剩余 {remaining} 秒",
                "importance": 0.0,
                "source_label": source_label,
                "source": (body.listener_source or "").strip()[:40],
            },
        )
        return {
            "ok": True,
            "triggered": False,
            "skipped": "cooldown",
            "cooldown_remaining": remaining,
            "debug": debug_payload,
        }

    if forced:
        decision = {
            "should_wake": True,
            "topic": "即时语音唤醒",
            "summary": transcript[:600],
            "reason": "wake_word",
            "importance": 1.0,
        }
    else:
        decision = await _judge_ambient_voice(transcript)
    decision["source_label"] = source_label
    decision["source"] = (body.listener_source or "").strip()[:40]
    if not forced:
        if not decision.get("should_wake"):
            debug_payload = await _emit_ambient_voice_debug(
                room_id=room_id,
                transcript=transcript,
                decision=decision,
                skipped="sentinel_rejected",
            )
            return {"ok": True, "triggered": False, "decision": decision, "debug": debug_payload}

    speaker = random.choice(["aion", "connor"])
    debug_payload = await _emit_ambient_voice_debug(
        room_id=room_id,
        transcript=transcript,
        decision=decision,
        forced=forced,
        speaker=speaker,
    )
    _AMBIENT_LAST_TRIGGER_BY_ROOM[room_id] = now
    model_key, connor_model_key = _room_models(body)

    spawn_generation_task(_run_ambient_voice_reply(
        room_id,
        speaker,
        decision,
        model_key=model_key,
        connor_model_key=connor_model_key,
        tts_enabled=bool(body.tts_enabled),
        tts_aion_voice=body.tts_aion_voice or "",
        tts_connor_voice=body.tts_connor_voice or "",
        forced=forced,
    ))

    return {
        "ok": True,
        "triggered": True,
        "speaker": speaker,
        "decision": decision,
        "forced": forced,
        "debug": debug_payload,
    }


@router.post("/messages/{msg_id}/edit-resend")
@cancellable("chatroom", _save_cancelled_reply)
async def edit_resend_chatroom_message(msg_id: str, body: MsgEditResend, request: Request = None):
    import jasper_agent_client as native_jasper
    """编辑用户消息后重发：更新内容，删除后续消息，再按房间类型重新生成回复。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        orig = await cur.fetchone()
        if not orig:
            return {"error": "message not found"}
        if orig["sender"] != "user":
            return {"error": "only user messages can be edited"}
        room_id = orig["room_id"]
        native_home = await _native_home_authorize(request, room_id, attachments=json.loads(orig["attachments"] or "[]")) if native_jasper.home_selected() else False
        msg_created_at = orig["created_at"]
        resent_at = time.time()
        cur2 = await db.execute(
            "SELECT id FROM chatroom_messages WHERE room_id=? AND created_at>?",
            (room_id, msg_created_at),
        )
        later_msgs = await cur2.fetchall()
        await db.execute("DELETE FROM chatroom_messages WHERE room_id=? AND created_at>?", (room_id, msg_created_at))
        await db.execute(
            "UPDATE chatroom_messages SET content=?, created_at=? WHERE id=?",
            (body.content, resent_at, msg_id),
        )
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (resent_at, room_id))
        await db.commit()

    updated = dict(orig)
    updated["content"] = body.content
    updated["created_at"] = resent_at
    try:
        updated["attachments"] = json.loads(updated.get("attachments") or "[]") if updated.get("attachments") else []
    except Exception:
        updated["attachments"] = []
    await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": updated})
    for lm in later_msgs:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": lm["id"], "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}

    room_type = room["type"]
    await record_chatroom_active(room_id, room_type)
    model_key, connor_model_key = _room_models(body)
    context_limit = room.get("context_minutes", 30)
    if room_type == "group":
        cam.reset_patrol_timer()

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_generate():
        try:
            if room_type == seat_chat.SEAT_ROOM_TYPE:
                await _generate_seat_reply(room_id, room, msgs, _q, context_limit, native_home=native_home, native_turn_id=msg_id)
            elif room_type == "connor_1v1":
                await _generate_connor_reply(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                )
            elif _is_manual_group_reply_mode():
                return
            else:
                await _generate_group_replies(
                    room_id, room, msgs, model_key, connor_model_key, _q, context_limit,
                    tts_enabled=body.tts_enabled,
                    tts_aion_voice=body.tts_aion_voice,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode, native_home=native_home, native_turn_id=msg_id,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@router.post("/messages/{msg_id}/regenerate")
@cancellable("chatroom", _save_cancelled_reply)
async def regenerate_chatroom_message(msg_id: str, body: MsgRegenerate, request: Request = None):
    import jasper_agent_client as native_jasper
    """重新生成一条 AI 消息：只换这一条，后面别人已经回的留着（11-11 小猫）。
    重答时只看这条之前的对话；新回复放回原来的位置。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
        target = await cur.fetchone()
        if not target:
            return {"error": "message not found"}
        if target["sender"] not in ("aion", "connor", *seat_chat.SEAT_ACTORS):
            return {"error": "only AI messages can be regenerated"}
        room_id = target["room_id"]
        native_home = await _native_home_authorize(request, room_id, target=target["sender"]) if native_jasper.home_selected() and target["sender"]=="ai3" else False
        msg_created_at = target["created_at"]
        later_msgs = [target]
        await db.execute("DELETE FROM chatroom_messages WHERE id=?", (msg_id,))
        await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (time.time(), room_id))
        await db.commit()

    for lm in later_msgs:
        await broadcast_synced(manager, {"type": "chatroom_msg_deleted", "data": {"id": lm["id"], "room_id": room_id}})

    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}
    msgs = [m for m in msgs if float(m.get("created_at") or 0) < float(msg_created_at)]
    regen_started = time.time()

    context_limit = room.get("context_minutes", 30)
    query_text = memory_hub_bridge.spoken_text(msgs[-1]["content"], msgs[-1].get("attachments")) if msgs else ""
    model_key, connor_model_key = _room_models(body)
    _q: asyncio.Queue = GenerationQueue()

    async def _put_back() -> None:
        """新回复挪回原来的位置（后面还有别人的话时才需要）。"""
        async with get_db() as db:
            cur = await db.execute("SELECT 1 FROM chatroom_messages WHERE room_id=? AND created_at>? AND created_at<? LIMIT 1",
                                   (room_id, msg_created_at, regen_started))
            if not await cur.fetchone():
                return
            cur = await db.execute("SELECT id FROM chatroom_messages WHERE room_id=? AND sender=? AND created_at>=? ORDER BY created_at",
                                   (room_id, target["sender"], regen_started))
            rows = await cur.fetchall()
            for index, row in enumerate(rows):
                await db.execute("UPDATE chatroom_messages SET created_at=? WHERE id=?", (msg_created_at + index * 0.001, row[0]))
            await db.commit()

    async def _bg_generate():
        try:
            if target["sender"] in seat_chat.SEAT_ACTORS:
                await _generate_seat_reply(room_id, room, msgs, _q, context_limit, actor=target["sender"],
                                           group=room.get("type") == "group", history_before=msg_created_at, native_home=native_home)
            elif target["sender"] == "aion":
                await _reply_aion(
                    room_id, msgs, context_limit, query_text, model_key, _q,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_aion_voice,
                    whisper_mode=body.whisper_mode,
                    history_before=msg_created_at,
                )
            elif room.get("type") == "connor_1v1":
                await _generate_connor_reply(
                    room_id, room, msgs, _q, context_limit,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_connor_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    history_before=msg_created_at,
                )
            else:
                await _reply_connor(
                    room_id, msgs, context_limit, query_text, _q,
                    connor_model_key=connor_model_key,
                    tts_enabled=body.tts_enabled,
                    tts_voice=body.tts_connor_voice,
                    whisper_mode=body.whisper_mode,
                    history_before=msg_created_at,
                )
        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            try:
                await _put_back()
            except Exception as error:
                print(f"[chatroom] 重新生成的回复没挪回原位：{type(error).__name__}")
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_generate())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


async def _room_seat(room_id: str) -> str:
    """这个房间如果是某位座位的私聊，返回那位座位；否则空串。"""
    from routes.seat_wallet import SEATS
    async with get_db() as db:
        cur = await db.execute("SELECT type, actor FROM chatroom_rooms WHERE id=?", (room_id,))
        row = await cur.fetchone()
    return row[1] if row and row[0] == "seat_1v1" and row[1] in SEATS else ""


_TRANSFER_ID_SUFFIX = re.compile(r"#(aion|connor|ai[3-6])$")


def _transfer_recipient(recipient: str | None, room_seat: str, names: dict[str, str]) -> str:
    """小猫这笔转账给谁：返回 aion / connor / ai3～ai6，手写名字有重名时返回 "ambiguous"（不转）。
    - 转账按钮写的是「名字#身份」，按身份认，重名也不会转错；
    - 手写名字：只有一个人叫这个名字就给 TA，有重名就不转；
    - 没点名或名字不认识：座位私聊里给这位座位，其余照旧给 Lucien。"""
    named = (recipient or "").strip()
    tagged = _TRANSFER_ID_SUFFIX.search(named)
    if tagged:
        return tagged.group(1)
    if named:
        ids = [key for key, value in names.items() if value == named]
        if len(ids) > 1:
            return "ambiguous"
        if ids:
            return ids[0]
    return room_seat or "connor"


_MEMORY_JOKE_PREFIX = re.compile(r"(\[\s*MEMORY\s*[：:]\s*)[\[［【]\s*梗\s*[\]］】]\s*", re.IGNORECASE)


def _seat_memory_items(matches: list[str], user_name: str, user_text: str) -> list[dict]:
    """[MEMORY:内容|分类|关于谁] → Hub remember 的条目。说话人按约定填小猫；没写关于谁就是小猫本人。
    小猫这一句明确说了「记住」时重要度 0.75，否则 0.5。"""
    importance = 0.75 if "记住" in (user_text or "") else 0.5
    items = []
    for raw in matches:
        parts = [p.strip() for p in re.split(r"[|｜]", raw)]
        content = parts[0] if parts else ""
        if not content:
            continue
        room = parts[1].lower() if len(parts) > 1 else ""
        subject = parts[2] if len(parts) > 2 and parts[2] else user_name
        items.append({"content": content, "room": room, "speaker_name": user_name,
                      "subject_name": subject, "importance": importance})
    return items


async def _process_seat_commands(full_text: str, room_id: str, actor_id: str, msg_id: str,
                                 _q: asyncio.Queue, *, user_text: str = "") -> tuple[str, dict]:
    """座位 3～6 回复里的聊天内指令（第二批）：点歌、许愿当场做；自拍 / 画画、联网搜索记下来，回复存好后再做。
    都按这位座位自己的身份记：歌记在 TA 名下、愿望是 TA 的、自拍用 TA 的参考照。开关关着的只去掉不做。"""
    from ws import manager as ws_manager
    triggered: dict = {}
    label = _name_for_identity(actor_id)
    from music_actions import process as process_music_playlists
    full_text = await process_music_playlists(full_text, actor=actor_id, source_type="chatroom",
                                              source_id=room_id, message_id=msg_id, actor_name=label)

    # 自己开 / 停巡逻（和小克、Lucien 一样）：放最前面，下面翻记录那一步会提前返回
    full_text, patrol_notices = patrol_control.process(full_text, actor_id)
    for patrol_notice in patrol_notices:
        await _chatroom_sys_msg(room_id, patrol_notice, _q, after_msg_id=msg_id)
    if patrol_notices:
        triggered["patrol"] = True  # 只写了巡逻指令时不算「空回复失败」（§88 复审 R3）

    # ── 能力抽屉：先拿详细说明，再由同一角色继续回答；这里不直接执行任何能力。──
    full_text, ability_help_keys = extract_ability_help_requests(full_text)
    if ability_help_keys:
        triggered["ability_help"] = {
            "keys": ability_help_keys[:2],
            "original_question": user_text,
        }
        return full_text.strip(), triggered

    # ── 翻聊天记录：和小克 / Lucien 一样，有这条指令就先去搜（搜自己所有私聊窗口 + 群聊），搜完再接着说 ──
    memory_clean_text, memory_requests = _chatroom_memory_search_parse(full_text)
    if memory_requests:
        notice = await _chatroom_sys_msg(room_id, _chatroom_memory_status_text(actor_id), _q, after_msg_id=msg_id)
        triggered["memory_search"] = {"requests": memory_requests, "original_question": user_text,
                                      "system_msg_id": notice["id"]}
        return memory_clean_text.strip(), triggered

    # ── 微信消息：和小克 / Lucien 一样，开关开着才发；以 TA 的名字发到她的微信，房间里留记录 ──
    if is_capability_enabled("wechat_message"):
        async def _save_wechat_system(system_text: str):
            await _chatroom_sys_msg(room_id, system_text, _q, after_msg_id=msg_id)

        full_text, wechat_messages = await process_wechat_outbound_commands(
            full_text,
            source_type="chatroom",
            source_id=room_id,
            sender=actor_id,
            source_msg_id=msg_id,
            save_system_message=_save_wechat_system,
            send_wechat_message=dispatch_wechat_message,
            record_route=record_wechat_route,
        )
        if wechat_messages:
            triggered["wechat_messages"] = wechat_messages
    else:  # 开关关着：只去掉指令，不发
        from wechat_bridge import extract_wechat_messages
        full_text, _ = extract_wechat_messages(full_text)

    # ── 周边搜索：和小克一样，开关开着且她在户外才搜；结果由 TA 自己接着说 ──
    poi_matches = [m.strip() for m in POI_SEARCH_PATTERN.findall(full_text) if m.strip()]
    if poi_matches:
        full_text = POI_SEARCH_PATTERN.sub("", full_text)
        from capabilities import _is_location_known
        if is_capability_enabled("poi_search") and _is_location_known():
            await _chatroom_sys_msg(room_id, f"📍 {label}搜了搜附近的{'、'.join(poi_matches[:3])}", _q,
                                    after_msg_id=msg_id)
            triggered["poi_search"] = poi_matches[:3]

    # ── 记住事情：写进 Memory Hub（开关 memory_write；这位座位有 Hub 身份才写）──
    # 模型照老习惯写了 [MEMORY:[梗]…]：先改成「梗：」，否则第一个 ] 就把指令截断了
    full_text = _MEMORY_JOKE_PREFIX.sub(r"\1梗：", full_text)
    memory_matches = MEMORY_CMD_PATTERN.findall(full_text)
    if memory_matches:
        full_text = MEMORY_CMD_PATTERN.sub("", full_text)
        if is_capability_enabled("memory_write"):
            from config import load_worldbook
            user_name = (load_worldbook().get("user_name") or "").strip() or "用户"
            items = _seat_memory_items(memory_matches, user_name, user_text)
            if items:  # 记过的事被去重、没新排上队也算处理过了，只写了记忆的回复不算失败
                triggered["memory"] = True
            outcome: dict = {}
            for content in memory_hub_bridge.schedule_remember(actor_id, items, request_key=msg_id, outcome=outcome):
                await _chatroom_sys_msg(room_id, f"💾 {label}记住了：{content[:50]}", _q, after_msg_id=msg_id)
            if items and outcome.get("failed"):  # 记过了不提示；队列满 / 落盘失败 / Hub 没开要让人知道
                await _chatroom_sys_msg(room_id, f"（{label}想记的事这次没记上，晚点可以再跟 TA 说一次）", _q,
                                        after_msg_id=msg_id)

    # ── 点歌 ──
    from netease_account import load as music_account_config
    music_generation=music_account_config()["generation"]
    music_matches = MUSIC_CMD_PATTERN.findall(full_text)
    if music_matches:
        full_text = MUSIC_CMD_PATTERN.sub("", full_text)
    music_cards = []
    for keyword in music_matches[:3] if is_capability_enabled("music") else []:
        if not is_capability_enabled("music"):
            music_cards.clear()
            break
        try:
            results = await asyncio.to_thread(search_songs, keyword.strip(), limit=5)
            if results:
                song = results[0]
                song["audio_url"] = await asyncio.to_thread(get_audio_url, song["id"])
                song["candidates"] = results[1:4]
                if not is_capability_enabled("music"):
                    music_cards.clear()
                    break
                music_cards.append(song)
        except Exception:
            pass
    if music_cards and is_capability_enabled("music"):
        parts = [f"《{s['name']}》- {s['artist']}" for s in music_cards]
        await _chatroom_sys_msg(room_id, f"🎵 {label}点了一首{' / '.join(parts)}", _q, after_msg_id=msg_id)
    if music_cards and is_capability_enabled("music"):
        music_data = {"type": "music", "msg_id": msg_id, "cards": music_cards, "autoplay": True}
        triggered["music_cards"] = music_cards
        await _q.put(music_data)
        await ws_manager.broadcast({"type": "music", "data": {**music_data, "source": "chatroom"}})
        for song in music_cards:
            try:
                await record_music_request(song, requester_identity=actor_id, requester_name=label,
                                           source_type="chatroom", source_id=room_id, source_message_id=msg_id,account_generation=music_generation)
            except Exception as exc:
                print(f"[music_station] 座位点歌记录失败: {exc}")

    # ── 许愿 ──
    wish_matches = WISH_CMD_PATTERN.findall(full_text)
    if wish_matches:
        full_text = WISH_CMD_PATTERN.sub("", full_text)
    if wish_matches and is_capability_enabled("wish"):
        try:
            from wish_pool import create_wish
            for wish_content in wish_matches:
                if wish_content.strip():
                    await create_wish(author=actor_id, author_name=label, content=wish_content.strip(),
                                      visibility="shared", origin="chat_command",
                                      source_type="chatroom_command", source_ref=f"{room_id}:{msg_id}")
                    triggered["wish"] = True
            if triggered.get("wish"):
                await _chatroom_sys_msg(room_id, f"🌠 {label}往许愿池里投了一个愿望", _q, after_msg_id=msg_id)
        except Exception as e:
            print(f"[SEAT_WISH] 许愿失败: {e}")

    # ── 联网搜索 / 网页读取 ──
    web_search_matches = WEB_SEARCH_CMD_PATTERN.findall(full_text)
    web_extract_matches = WEB_EXTRACT_CMD_PATTERN.findall(full_text)
    if web_search_matches or web_extract_matches:
        full_text = clean_web_command_text(full_text)
        web_search_matches, web_extract_matches = allowed_web_commands(web_search_matches, web_extract_matches)
        if web_search_matches or web_extract_matches:
            await _chatroom_sys_msg(room_id, format_web_system_message(label, web_search_matches, web_extract_matches),
                                    _q, after_msg_id=msg_id)
            triggered["web_search"] = {"searches": web_search_matches, "extracts": web_extract_matches}

    # ── 转账（第三批）：从 TA 自己的钱包扣，余额不够就不转 ──
    for t_match in list(TRANSFER_CMD_PATTERN.finditer(full_text)):
        try:
            t_val = float(t_match.group(2))
        except (TypeError, ValueError):
            t_val = 0
        ok = False
        if t_val > 0 and is_capability_enabled("transfer"):
            from routes.seat_wallet import pay_user
            user_name = get_chatroom_names()[0]
            ok = await pay_user(actor_id, t_val, f"{label}转账给{user_name} {t_val:g}元")
            if not ok:
                await _chatroom_sys_msg(room_id, f"（{label}的钱包余额不够，这笔 {t_val:g} 元没转成）", _q, after_msg_id=msg_id)
        if ok:
            triggered["transfer"] = True  # 留着标签：前端据此显示转账卡片
        else:
            full_text = full_text.replace(t_match.group(0), "", 1)

    # ── 拍一拍（第三批）：发起者是这位座位；私聊只能拍小猫或自己，群里可以拍家里人 ──
    async def _pat_saved(message):
        await _q.put({"type": "system_msg", "message": message})
        triggered["pat"] = True
    full_text = await process_pat_commands(full_text, source_type="chatroom", source_id=room_id, sender=actor_id,
                                           source_msg_id=msg_id, on_saved=_pat_saved)

    # ── 看监控 / 看动态（第三批）：开关开着才看；结果由 TA 自己接着说 ──
    if CAM_CHECK_CMD in full_text:
        full_text = full_text.replace(CAM_CHECK_CMD, "")
        if is_capability_enabled("cam_check"):
            cam_notice = await _chatroom_sys_msg(room_id, f"📷 {label}查看了监控", _q, after_msg_id=msg_id)
            triggered["cam_check"] = cam_notice["id"]
    activity_match = ACTIVITY_CHECK_PATTERN.search(full_text)
    if activity_match:
        full_text = ACTIVITY_CHECK_PATTERN.sub("", full_text)
        from activity import is_activity_tracking_enabled
        if is_capability_enabled("activity_check") and is_activity_tracking_enabled():
            try:
                activity_n = max(1, min(12, int(activity_match.group(1))))
            except (TypeError, ValueError):
                activity_n = 6
            await _chatroom_sys_msg(room_id, f"📊 {label}查看了用户动态", _q, after_msg_id=msg_id)
            triggered["activity"] = activity_n

    # ── 发朋友圈（第三批）：作者是这位座位；期望回复时其他 AI 来评论 ──
    moment_matches = MOMENT_CMD_PATTERN.findall(full_text)
    if moment_matches:
        full_text = MOMENT_CMD_PATTERN.sub("", full_text)
    for mt_content, mt_reply in moment_matches[:1] if is_capability_enabled("moment") else []:  # 每条回复最多 1 条
        mt_content = mt_content.strip()[:800]
        if not mt_content:
            continue
        try:
            mt_now = time.time()
            mt_id = f"mt_{time.time_ns()}_{actor_id}"
            expect = 1 if mt_reply == "true" else 0
            async with get_db() as mt_db:
                await mt_db.execute(
                    "INSERT INTO moments (id, author, content, source_conv, source_msg_id, expect_reply, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (mt_id, actor_id, mt_content, f"chatroom:{room_id}", msg_id, expect, mt_now))
                await mt_db.commit()
            mt_data = {"type": "moment_new", "data": {
                "id": mt_id, "author": actor_id, "content": mt_content, "expect_reply": expect,
                "created_at": mt_now, "comments": [], "reactions": []}}
            await _q.put(mt_data)
            await broadcast_synced(ws_manager, mt_data)
            from moment_feed import notify_family
            await notify_family(actor_id, room_id=room_id, msg_id=msg_id, queue=_q)
            triggered["moment"] = True
            from routes.moments import post_reply_task
            mt_task = post_reply_task(mt_content, mt_id, actor_id, bool(expect))
            if mt_task is not None:
                spawn_generation_task(mt_task)
        except Exception as e:
            print(f"[SEAT_MOMENT] 发布失败: {e}")

    # ── 闹铃 / 日程（第三批）：记在座位名下；定时监督要用摄像头，座位暂不支持；只能删自己设的 ──
    if any(p.search(full_text) for p in _SEAT_SCHEDULE_PATTERNS):
        if is_capability_enabled("schedule"):
            full_text = await _seat_schedule_commands(full_text, room_id, actor_id, label, msg_id, _q, triggered)
        else:
            full_text = _strip_schedule_commands(full_text)

    # ── 自拍 / 画画 ──
    selfie_match = SELFIE_CMD_PATTERN.search(full_text)
    draw_match = DRAW_CMD_PATTERN.search(full_text)
    full_text = DRAW_CMD_PATTERN.sub("", SELFIE_CMD_PATTERN.sub("", full_text))
    if (selfie_match or draw_match) and is_capability_enabled("image_gen"):
        match = selfie_match or draw_match
        triggered["image_gen"] = {"prompt": match.group(1).strip(), "is_selfie": bool(selfie_match)}
        await _chatroom_sys_msg(room_id, f"📸 {label}在拍照……" if selfie_match else f"🎨 {label}在画图……",
                                _q, after_msg_id=msg_id)
    return full_text, triggered


_SEAT_SCHEDULE_PATTERNS = (ALARM_CMD, REMINDER_CMD, MONITOR_CMD, SCHEDULE_DEL_CMD, SCHEDULE_LIST_CMD)


def _strip_schedule_commands(text: str) -> str:
    """去掉所有日程指令；去掉后若又拼出新指令也一并去掉（只用于显示，不会再执行）。"""
    for _ in range(10):
        cleaned = text
        for pat in _SEAT_SCHEDULE_PATTERNS:
            cleaned = pat.sub("", cleaned)
        if cleaned == text:
            break
        text = cleaned
    return text


async def _seat_schedule_commands(full_text: str, room_id: str, actor_id: str, label: str, msg_id: str,
                                  _q: asyncio.Queue, triggered: dict) -> str:
    """座位设闹铃 / 日程：只从原文解析一次，只做允许的三种（闹铃、日程、删自己的），不把清理后的文字再交给
    通用解析器（防止拼出新指令）。删除在数据库那一层限定 origin=这位座位。"""
    from schedule import _add_schedule
    from schedule_history import finish_schedule
    deletes = [m.group(1).strip() for m in SCHEDULE_DEL_CMD.finditer(full_text)]
    adds = []
    kinds = [(ALARM_CMD, "alarm"), (REMINDER_CMD, "reminder")]
    if is_capability_enabled("cam_check"):  # 定时监督到点要看摄像头
        kinds.append((MONITOR_CMD, "monitor"))
    for pattern, stype in kinds:
        for match in pattern.finditer(full_text):
            try:
                dt = _parse_dt(match.group(1))
                content = match.group(2).strip()
            except Exception:
                continue
            if dt and content and not _is_schedule_time_stale(dt):
                adds.append((stype, dt, content))
    for sid in deletes:
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT type, trigger_at, content FROM schedules WHERE id=? AND status='active' AND origin=?",
                (sid, actor_id))
            row = await cur.fetchone()
            changed = bool(row) and await finish_schedule(db, sid, "cancelled")
            await db.commit()
        if changed:
            await manager.broadcast({"type": "schedule_changed"})
            kind = {"alarm": "闹铃", "reminder": "日程", "monitor": "定时监督"}.get(row[0], "日程")
            await _chatroom_sys_msg(room_id, f"🗑 【{label}】取消了 {row[1].replace('T', ' ')} 的{kind}：{row[2]}", _q,
                                    after_msg_id=msg_id)
            triggered["schedule"] = True
    for stype, dt, content in adds:
        await _add_schedule(stype, dt, content, actor_id, room_id)
        icon, kind = {"alarm": ("⏰", "闹铃"), "monitor": ("👀", "监督")}.get(stype, ("📅", "日程"))
        await _chatroom_sys_msg(room_id, f"{icon} 【{label}】设定了{kind}：{dt.replace('T', ' ')}，内容：{content}",
                                _q, after_msg_id=msg_id)
        triggered["schedule"] = True
    return _strip_schedule_commands(full_text)


async def _chatroom_poi_search(room_id: str, sender: str, model_key: str, categories: list[str], *,
                               pinned: dict | None = None):
    """座位的周边搜索：搜到的结果交给 TA 自己，用 TA 的人设和模型在原房间接着说。
    开始和发请求前都核对 TA 仍就绪、线路没变；不换模型、不跑后台指令、不自动朗读。"""
    from config import ensure_model_unchanged, load_worldbook, model_snapshot
    from location import format_location_for_prompt, search_nearby_pois_text

    if sender not in seat_chat.SEAT_ACTORS or not _seat_still_ready(sender, model_key):
        return
    if pinned is None:
        pinned = model_snapshot(model_key)
    sender_label = _name_for_identity(sender)
    try:
        poi_text = await search_nearby_pois_text(categories, room_key=room_id)
    except Exception as e:
        poi_text = ""
        print(f"[CHATROOM_POI] {sender} 周边搜索失败: {e}")
    if not poi_text:
        await _chatroom_sys_msg(room_id, f"（{sender_label}没搜到附近的结果）", asyncio.Queue())
        return
    user_name = load_worldbook().get("user_name", "用户")
    msgs = await _load_followup_messages(room_id, limit=10)
    recent = _render_recent_room_messages_for_ai(msgs)
    loc_info = format_location_for_prompt() or ""
    prompt = (
        f"{sender_label}刚才帮{user_name}搜了她附近的地方，系统已经搜完。以下是结果：\n\n{poi_text}\n\n"
        + (f"{loc_info}\n\n" if loc_info else "")
        + f"请以{sender_label}自己的口吻，从结果里挑几个合适的自然推荐给{user_name}，"
        "不要逐条复述，不要编造结果里没有的地方，也不要再输出 [POI_SEARCH:...]。"
    )
    messages = [
        {"role": "user", "content": f"[你的角色设定]\n你是{sender_label}。\n\n{seat_chat._persona_text(sender)}"},
        {"role": "assistant", "content": "收到，我会按照设定做自己。"},
        *recent,
        {"role": "user", "content": prompt},
    ]
    usage_meta = {}
    full_text = ""
    try:
        try:
            if not _seat_still_ready(sender, model_key):  # 搜索期间停用 / 清空人设 / 换了模型
                raise RuntimeError("seat changed")
            ensure_model_unchanged(model_key, pinned)  # 和下面发起调用之间没有 await
        except Exception:
            await _chatroom_sys_msg(room_id, f"（{sender_label}的设置刚刚变了，这次搜到的结果没能回复）",
                                    asyncio.Queue())
            return
        async for chunk in isolate_model_stream(stream_ai(messages, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
            if isinstance(chunk, str) and not chunk.startswith(CLI_STATUS_PREFIX):
                full_text += chunk
    except Exception as e:
        print(f"[CHATROOM_POI] {sender} 回复失败: {e}")
        return
    full_text = _normalize_cli_bubble_breaks(
        _visible_chatroom_text(_strip_unexecuted_transfers(POI_SEARCH_PATTERN.sub("", full_text))), model_key)
    if full_text.strip():
        await _save_msg(room_id, sender, full_text, msg_id=f"cm_{time.time_ns()}_{sender[:1]}", usage_meta=usage_meta, auto_tts=False)


def _seat_still_ready(sender: str, model_key: str) -> bool:
    """座位仍启用、有人设、而且现在选的还是这条模型线路。"""
    try:
        _, current = seat_chat.check_ready(sender)
    except seat_chat.SeatNotReady:
        return False
    return current == model_key


def _strip_unexecuted_transfers(text: str) -> str:
    """后续回复不执行指令：转账标签也去掉，免得显示一张没真正转过的转账卡片。"""
    return TRANSFER_CMD_PATTERN.sub("", text or "")


def _spawn_seat_followups(room_id: str, actor_id: str, model_key: str, triggered: dict,
                          pinned: dict | None = None) -> None:
    """座位回复存好以后：生图、联网搜索在后台做，做完以 TA 的名义追加到房间里。
    搜索的追加回复带着主回复时的线路快照：期间线路被删 / 改就不回复，不换别的模型。"""
    if triggered.get("image_gen"):
        ig = triggered["image_gen"]
        spawn_generation_task(_chatroom_image_gen(room_id, actor_id, ig["prompt"], ig["is_selfie"]))
    if triggered.get("web_search"):
        spawn_generation_task(_chatroom_web_search(room_id, actor_id, model_key, triggered["web_search"],
                                                   pinned=pinned))
    if triggered.get("poi_search"):
        spawn_generation_task(_chatroom_poi_search(room_id, actor_id, model_key, triggered["poi_search"],
                                                   pinned=pinned))
    if triggered.get("cam_check"):
        spawn_generation_task(_chatroom_cam_check(room_id, actor_id, model_key,
                                                  system_msg_id=str(triggered["cam_check"]), pinned=pinned))
    if triggered.get("activity"):
        spawn_generation_task(_chatroom_activity_check(room_id, actor_id, model_key, triggered["activity"],
                                                       pinned=pinned))
    if triggered.get("ability_help"):
        spawn_generation_task(_chatroom_ability_help(room_id, actor_id, model_key,
                                                     {**triggered["ability_help"], "pinned": pinned}))
    if triggered.get("memory_search"):
        spawn_generation_task(_chatroom_memory_search(room_id, actor_id, model_key,
                                                      {**triggered["memory_search"], "pinned": pinned}))


def _group_reaction_names():
    return {actor: _name_for_identity(actor) for actor in {"user", "aion", "connor", *seat_chat.SEAT_ACTORS}}


def _group_reaction_context(room_id, msgs):
    if room_id.startswith("billiards_"):
        return ""
    return group_reactions.prompt_context(msgs, room_id, _group_reaction_names())


async def _apply_group_likes(text, room_id, speaker, msgs, allowed):
    if not group_reactions.TOKEN.search(text or ""):
        return text, False
    if not allowed:
        return group_reactions.extract(text)[0], False
    names = _group_reaction_names()
    async def publish(msg):
        await broadcast_synced(manager, {"type": "chatroom_msg_updated", "data": msg})
    try:
        return await group_reactions.apply(text, room_id=room_id, speaker=speaker,
                                          messages=msgs, names=names, allowed=allowed,
                                          get_db=get_db, publish=publish)
    except Exception as exc:
        print(f"[GROUP_LIKE] {type(exc).__name__}")
        return group_reactions.extract(text)[0], False


async def _native_home_authorize(request, room_id, *, target=None, attachments=None):
    import jasper_agent_client as native
    if not native.home_selected() or target not in (None, "ai3"):
        return False
    async with get_db() as db:
        row = await (await db.execute("SELECT type, actor FROM chatroom_rooms WHERE id=?", (room_id,))).fetchone()
    if not row:
        return False
    if row[0] == "seat_1v1" and row[1] == "ai3":
        return await native.authorize_home(request, "ai3", attachments=attachments)
    if row[0] == "group" and native.valid_family_room(room_id):
        return await native.authorize_home(request, "ai3", family_room=room_id, attachments=attachments)
    return False


def _native_jasper_ready():
    actor = seat_chat.actors.get_actor("ai3")
    if not actor or not actor.get("enabled") or not seat_chat.actors.persona_sections("ai3").get("identity_core"):
        raise seat_chat.SeatNotReady("狗蛋未启用或缺少人设")
    return actor


def _native_home_turn_allowed(room_id, msgs, *, group=False, native_turn_id=None):
    import jasper_agent_client as native
    if group and not native.valid_family_room(room_id):
        raise native.NativeUnavailable("native_scope_denied")
    pending = memory_hub_bridge.pending_user_turn(msgs, "ai3")
    if native_turn_id is not None and (not pending or str(pending.get("id")) != str(native_turn_id)):
        raise native.NativeUnavailable("这句已被其他消息更新或已经回复，未再次使用 AGY")
    if pending:
        attachments = pending.get("attachments")
        # Persisted group reactions are UI metadata, not uploads. Other animals
        # may add them while Jasper waits for his turn in the family group.
        if group and isinstance(attachments, list):
            attachments = [a for a in attachments if not (isinstance(a, dict)
                           and a.get("type") in ("group_reactions", "group_likes"))]
        native.validate_native_attachments(attachments)


async def _generate_seat_reply(room_id, room, msgs, _q, context_limit, *, actor: str = "", group: bool = False,
                               extra_prompt: str = "", proceed_check=None, extra_attachments: list | None = None, extra_visual_kind: str = "",
                               capture_user_turn: bool = True, hub_background: bool = False,
                               history_before: float | None = None, native_home: bool = False, native_turn_id=None):
    """座位 3～6 的回复（seat_chat 轻量线路：人设 + Memory Hub + 座位自己的模型）。

    私聊时 actor 取房间登记的座位；群聊时由调用方指定，并按群聊方式组织上下文。
    """
    if group:
        msgs = group_prompt_rows(msgs, room_id)
    actor_id = str(actor or room.get("actor") or "")
    msg_id = f"cm_{time.time_ns()}_s"
    if native_home:
        # Owner authentication occurs at the three actual foreground
        # endpoints, never inside background or group generation.
        if actor_id != "ai3" or extra_prompt or hub_background or not capture_user_turn or (group and room.get("type") != "group"):
            await _save_chatroom_reply_failure(room_id, actor_id, _q, "native_scope_denied", msg_id=msg_id)
            return
        try:
            _native_home_turn_allowed(room_id,msgs,group=group,native_turn_id=native_turn_id)
        except Exception as exc:
            await _save_chatroom_reply_failure(room_id, actor_id, _q, str(exc), msg_id=msg_id)
            return
    try:
        _, model_key = seat_chat.check_ready(actor_id)
    except seat_chat.SeatNotReady as exc:
        await _save_chatroom_generation_failure(room_id, _q, exc)
        return
    from config import ensure_model_unchanged, model_snapshot
    pinned = model_snapshot(model_key)  # 取记忆要等几秒，期间线路被删/改就不生成，不换模型
    import jasper_agent_client as native
    selected_native=native.is_native_route(model_key)
    if native_home and not selected_native:
        await _save_chatroom_reply_failure(room_id,actor_id,_q,"口粮设置已改变，未自动换粮",msg_id=msg_id)
        return
    native_receipts=[]
    await _q.put({"type": "seat_start", "id": msg_id, "actor": actor_id})
    usage_meta: dict = {}
    from cache_request_trace import seed as seed_cache_trace
    seed_cache_trace(usage_meta, scope="room", identifier=room_id, context_limit=context_limit)
    raw_text = ""
    try:
        async with asyncio.timeout(960):
            # 和小克、Lucien 一样：自己的私聊 + 所有家里群合成一条时间线
            try:
                merged = await seat_chat.merged_messages(
                    actor_id, context_limit, **({"group_room_id": room_id} if group else {}),
                    **({"history_before": history_before} if history_before is not None else {}),
                )
            except Exception as exc:  # 读不出合并记录时退回本房间的记录，不耽误回复
                print(f"[SEAT] 合并时间线读取失败，只用本房间记录: {type(exc).__name__}")
                merged = []
            messages = await seat_chat.build_context(
                actor_id, merged or msgs, context_limit=context_limit, chat_id=room_id, group=group,
                query_text=seat_chat.hub_query_for(actor_id, msgs, system_wake=bool(extra_prompt),
                                                   her_turn=capture_user_turn),
                background=hub_background or bool(extra_prompt) or not capture_user_turn,
                include_image_attachments=not bool(extra_prompt) and (not selected_native or native_home),
                **({"history_before": history_before} if history_before is not None else {}))
            add_rich_ui_prompt(messages)
            if extra_prompt:  # 系统叫 TA 来说话（比如闹铃到点），不是有人发了消息
                trigger_msg = {"role": "user", "content": extra_prompt}
                if extra_attachments:  # 定时监督到点时的摄像头截图
                    trigger_msg["attachments"] = list(extra_attachments)
                    if selected_native and extra_visual_kind:
                        native.mark_visual(trigger_msg,extra_visual_kind)
                messages.append(trigger_msg)
            if group:
                append_group_turn_style(messages, _group_reaction_context(room_id, msgs))
            stream_filter = KnownCommandStreamFilter()
            if proceed_check is not None and not proceed_check():  # 比如主动陪伴在等待期间被关掉
                await _q.put({"type": "seat_done", "actor": actor_id, "message": None})
                return
            if not _seat_still_ready(actor_id, model_key):  # 取记忆 / 上下文期间被停用、清空人设或改选了模型
                raise RuntimeError("座位设置刚刚改动了（停用、人设或模型），这次没有回复，也没有换人")
            ensure_model_unchanged(model_key, pinned)  # 和下面发起调用之间没有 await
            async def chosen_stream():
                nonlocal native_receipts
                if native_home:
                    text,native_receipts=await native.home_chat(messages,msg_id,
                        family_room=room_id if group else None,room_id=room_id,
                        question=memory_hub_bridge.paired_user_message(msgs,actor_id),allow_commands=True,usage_meta=usage_meta)
                    yield text
                else:
                    async for part in stream_ai(messages, model_key, usage_meta):
                        yield part
            async for chunk in isolate_model_stream(chosen_stream(), usage_meta, status_prefix=CLI_STATUS_PREFIX):
                if not isinstance(chunk, str):
                    continue
                if chunk.startswith(CLI_STATUS_PREFIX):
                    await _q.put({"type": "seat_status", "actor": actor_id, "text": chunk[len(CLI_STATUS_PREFIX):]})
                    continue
                if usage_meta.get("provider_error"):
                    raise RuntimeError(usage_meta["provider_error"])
                raw_text += chunk
                visible = stream_filter.feed(chunk)
                if visible:
                    await _q.put({"type": "seat_chunk", "actor": actor_id, "content": visible})
    except Exception as exc:
        reason = "timeout" if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else (str(exc) or type(exc).__name__)
        await _save_chatroom_reply_failure(room_id, actor_id, _q, reason, partial_text=raw_text, msg_id=msg_id)
        return
    raw_text, liked = await _apply_group_likes(raw_text, room_id, actor_id, msgs,
                                                group and not extra_prompt and capture_user_turn and not hub_background)
    command_text = await process_note_commands(raw_text, actor_id)
    outing_allowed = not extra_prompt and capture_user_turn and not hub_background
    # 只写了出门、没说别的：提示已经在 _process_outing 里发了，不算回复失败
    went_out = outing_allowed and bool(mcp_policy.OUTING_CMD_PATTERN.search(command_text or ""))
    command_text = await _process_outing(command_text, actor_id, room_id, _q, msg_id, outing_allowed)
    side_effect_notice = ""  # 只发了指令、没说别的话时，在房间里留一句说明，不记成回复失败
    if group:
        whispers = PRIVATE_WHISPER_CMD_PATTERN.findall(command_text)
        command_text = PRIVATE_WHISPER_CMD_PATTERN.sub("", command_text)
        for whisper_text in whispers if is_capability_enabled("private_whisper") else []:
            try:
                await _send_private_whisper(actor_id, whisper_text)
                side_effect_notice = f"（{seat_chat.actors.display_name(actor_id)}发了一条悄悄话）"
            except Exception as e:
                print(f"[CHATROOM_WHISPER] 发送失败: {e}")
    else:
        command_text, posted = await group_post.process_with_result(command_text, actor_id)
        if posted:
            side_effect_notice = f"（{seat_chat.actors.display_name(actor_id)}去群里说了一句）"
    command_text, triggered = await _process_seat_commands(
        command_text, room_id, actor_id, msg_id, _q,
        user_text="" if extra_prompt else memory_hub_bridge.paired_user_message(msgs, actor_id))
    clean_text = _visible_chatroom_text(command_text).strip()
    music_atts = _music_attachments_from_triggered(triggered)
    if not clean_text and music_atts:  # 只点了歌：用歌名当 TA 的这条消息，播放卡片挂在上面
        clean_text = "🎵 " + " / ".join(f"《{a['name']}》- {a['artist']}" for a in music_atts)
    if not clean_text:
        if side_effect_notice or triggered or went_out or liked:  # 许愿 / 生图 / 搜索的系统提示已经插过了
            if side_effect_notice:
                await _chatroom_sys_msg(room_id, side_effect_notice, _q)
            await _q.put({"type": "seat_done", "actor": actor_id, "message": None})
            _spawn_seat_followups(room_id, actor_id, model_key, triggered, pinned)
            return
        await _save_chatroom_reply_failure(room_id, actor_id, _q, "empty_response", msg_id=msg_id)
        return
    msg = await _save_msg(room_id, actor_id, clean_text, msg_id, attachments=music_atts or None, auto_tts=False,
                          usage_meta=usage_meta, reasoning_content=usage_meta.get("reasoning_content", "").strip())
    await _q.put({"type": "seat_done", "actor": actor_id, "message": msg})
    if native_receipts:
        try:
            await memory_hub_bridge.acknowledge_model_delivery(native_receipts)
        except Exception:
            pass
    if group:
        await _turtle_soup(room_id, actor_id, clean_text, _q)
    _spawn_seat_followups(room_id, actor_id, model_key, triggered, pinned)
    # 闹铃、主动陪伴这类系统叫来的话、AI 之间自主叫来接话（capture_user_turn=False）不单独记入 Memory Hub：
    # 那时往回找到的「小猫上一句」是旧的，配成新回合会冒充她刚说的，并发时还会记两次（Codex §136 R1）
    if not extra_prompt and capture_user_turn:
        # 群聊回复也记（11-03 Hub 窗口：一条狗蛋的群聊回合都没收到）。原来写「群聊不单独记，和小克、Lucien 一致」，
        # 后来小克、Lucien 的群聊回复都记了，这里没跟上；三位规则对等
        memory_hub_bridge.schedule_chatroom_capture(
            actor_id, memory_hub_bridge.paired_user_message(msgs, actor_id), clean_text,
            "group" if group else "private", room_id)


@_chatroom_reply_guard("connor")
async def _generate_connor_reply(room_id, room, msgs, _q, context_limit, *, connor_model_key="Codex", tts_enabled=False, tts_connor_voice="", whisper_mode=False, history_before: float | None = None):
    """Connor 单聊回复（Codex CLI 流式调用）"""
    connor_label = _name_for_identity("connor")
    query_text = memory_hub_bridge.spoken_text(msgs[-1]["content"], msgs[-1].get("attachments")) if msgs else ""

    await _q.put({"type": "preparing", "sender": "connor"})
    connor_messages, digest_out = await build_connor_1v1_context(
        room_id, msgs,
        context_limit=context_limit,
        query_text=query_text,
        whisper_mode=whisper_mode,
        **({"history_before": history_before} if history_before is not None else {}),
    )
    add_rich_ui_prompt(connor_messages)
    _process_voice_attachments(connor_messages)

    connor_msg_id = f"cm_{int(time.time() * 1000)}_c"
    await _q.put({"type": "connor_start", "id": connor_msg_id})

    full_text = ""
    has_reply = False
    has_error = False
    error_text = None
    tts_from_model = True
    usage_meta: dict = {}
    from cache_request_trace import seed as seed_cache_trace
    seed_cache_trace(usage_meta, scope="room", identifier=room_id, context_limit=context_limit)
    import codex_chat_session
    codex_chat_session.begin(usage_meta, room_id, "private", context_limit,
                             allowed=not whisper_mode and history_before is None)
    transport_mode = resolve_model_transport_mode(_resolve_connor_model(connor_model_key))
    live_tts = None
    if transport_mode == "safe_live" and tts_enabled and tts_connor_voice:
        live_tts = TTSStreamer(
            connor_msg_id,
            tts_connor_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
        )

    async def content_stream():
        nonlocal has_reply
        usage_meta.pop("provider_error", None)
        _mark_first_text = model_started()
        async for chunk in isolate_model_stream(_stream_connor_model(connor_messages, connor_model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
            if usage_meta.get("provider_error"):
                raise RuntimeError(usage_meta["provider_error"])
            if chunk.startswith(CLI_STATUS_PREFIX):
                await _q.put({"type": "connor_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                continue
            has_reply = True
            _mark_first_text(chunk)
            yield chunk

    transport_outcome = await _consume_chatroom_realtime_stream(
        content_stream,
        _q,
        chunk_type="connor_chunk",
        model_key=_resolve_connor_model(connor_model_key),
        tts_streamer=live_tts,
        transport_mode=transport_mode,
    )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        await _save_chatroom_reply_failure(
            room_id,
            "connor",
            _q,
            transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason,
            partial_text=transport_outcome.result.committed_text,
            msg_id=connor_msg_id,
        )
        return
    stream_result = transport_outcome.result
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    full_text = full_text.strip()
    if not full_text:
        await _save_chatroom_reply_failure(room_id, "connor", _q, error_text or "empty_response", msg_id=connor_msg_id)
        return

    # 工具指令处理（从文本中剥离并执行，与群聊保持一致）
    commands_ok = True
    try:
        clean_text, triggered = await _process_chatroom_commands(
            full_text,
            room_id,
            "connor",
            connor_msg_id,
            _q,
            user_text=query_text,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[CHATROOM] _process_chatroom_commands 异常: {e}")
        clean_text = _visible_chatroom_text(full_text)
        triggered = {}
        commands_ok = False

    clean_text = _normalize_cli_bubble_breaks(clean_text, connor_model_key)

    if (triggered.get("ability_help") or triggered.get("memory_search") or triggered.get("patrol") or triggered.get("outing")) and not clean_text:
        await _q.put({"type": "connor_done", "message": None})
        await _emit_chatroom_debug(_q, _chatroom_debug_payload(  # 只有搜记忆 / 巡逻指令时也写系统日志（Codex §128）
            room_id=room_id, model_key=connor_model_key, msg_id=connor_msg_id, history=connor_messages, digest_result=digest_out,
            usage_meta=usage_meta, has_error=has_error, error_text=error_text,
        ))
        _fire_chatroom_followups(
            triggered, room_id, "connor", connor_model_key, connor_msg_id
        )
        return

    # TTS 用干净文本
    if tts_enabled and tts_connor_voice and clean_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(
                connor_msg_id,
                tts_connor_voice,
                manager,
                sse_queue=_q,
            )
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(clean_text)
        await live_tts.flush()

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    reply = _rewrite_connor_paths(clean_text)
    saved_imgs = await _extract_and_save_images(reply)
    continuation_allowed = commands_ok and not triggered and not has_error and not safety_notice and not ui_seen(usage_meta)
    codex_chat_session.bind_processed(usage_meta, raw_text=full_text, processed_text=reply,
                                     message_id=connor_msg_id, allowed=continuation_allowed)
    msg = await _save_msg(
        room_id, "connor", reply, connor_msg_id,
        attachments=saved_imgs + _music_attachments_from_triggered(triggered) + _luckin_attachments_from_triggered(triggered),
        auto_tts=not safety_notice and tts_from_model and not (tts_enabled and tts_connor_voice and clean_text),
        usage_meta=usage_meta, reasoning_content=usage_meta.get("reasoning_content", "").strip(),
    )
    # Verify the actual DB row after all broadcast hooks have completed.
    await codex_chat_session.confirm_room_saved(usage_meta, msg, "private",
                                     allowed=continuation_allowed)
    await _q.put({"type": "connor_done", "message": msg})
    if not has_error and not safety_notice:
        memory_hub_bridge.schedule_chatroom_capture(
            "connor", memory_hub_bridge.paired_user_message(msgs, "connor"), reply, "private", room_id)
    await _emit_chatroom_debug(_q, _chatroom_debug_payload(
        room_id=room_id,
        model_key=connor_model_key,
        msg_id=connor_msg_id,
        history=connor_messages,
        digest_result=digest_out,
        usage_meta=usage_meta,
        has_error=has_error,
        error_text=error_text,
    ))

    # 触发后续动作
    await _queue_legacy_private_remember(triggered, room_id, "connor", connor_msg_id, _q,
                                         success=not has_error and not safety_notice)
    _fire_chatroom_followups(triggered, room_id, "connor", connor_model_key, connor_msg_id)


async def _generate_group_replies(room_id, room, msgs, model_key, connor_model_key, _q, context_limit, *, tts_enabled=False, tts_aion_voice="", tts_connor_voice="", whisper_mode=False, native_home: bool=False, native_turn_id=None):
    """群聊回复：顺序执行，第二个 AI 能看到第一个的回复和工具执行结果"""
    msgs = group_prompt_rows(msgs, room_id)
    query_text = memory_hub_bridge.spoken_text(msgs[-1]["content"], msgs[-1].get("attachments")) if msgs else ""

    reply_order = load_chatroom_config().get("reply_order", "random")
    digest = {
        "is_search_needed": False,
        "keywords": [],
        "require_detail": False,
        "status": "",
        "topic": "",
        "first_responder": "random",
    }

    user_name, ai_name, connor_name = get_chatroom_names()
    recent_for_digest = []
    for msg in msgs[-6:]:
        sender = str(msg.get("sender") or "").strip().lower()
        if sender != "user" and not _is_ai_sender(sender):
            continue
        recent_for_digest.append({
            "role": "assistant" if _is_ai_sender(sender) else "user",
            "sender": sender,
            "content": str(msg.get("content") or "")[:200],
        })
    try:
        digest = await instant_digest(
            recent_for_digest,
            group_participants={
                "user": user_name,
                "aion": ai_name,
                "connor": connor_name,
                **_seat_name_map(),
            },
        )
    except Exception:
        pass

    first_responder = digest.get("first_responder", "random")
    if reply_order == "aion":
        first_responder = "aion"
    elif reply_order == "connor":
        first_responder = "connor"
    if first_responder not in ("aion", "connor"):
        first_responder = random.choice(["aion", "connor"])

    # 谁说、按什么顺序（11-07 小猫：@ 功能、所有家人都能排顺序）
    seats = _group_seat_members(native_home=native_home)
    members = ["aion", "connor"] + seats
    her_text = str(msgs[-1].get("content") or "") if msgs and msgs[-1].get("sender") == "user" else ""
    mentioned = group_mentions.find_mentions(her_text, members)
    if mentioned:
        order = mentioned                       # 她 @ 了谁就只有谁回
    elif reply_order == "custom":
        order = group_mentions.clean_order(load_chatroom_config().get("speak_order") or [], members)
    else:
        order = [first_responder, "connor" if first_responder == "aion" else "aion"] + seats
    # Direct owner turn uses the scoped MCP session. Subsequent dog responses
    # follow the same selected AGY seat via the normal activity stream.
    native_initial = native_home and "ai3" in order
    native_used = False
    turn = group_mentions.Turn(order, members)
    first = True
    while (actor := turn.next()) is not None:
        started = time.time()
        if first:
            room_now, current = room, msgs
        else:
            room_now, current = await _load_room_and_messages(room_id)
        first = False
        if actor not in ("aion", "connor") and (room_now or {}).get("type") != "group":
            continue  # 和原来一样：只有座位要确认还在群里，小克 / Lucien 照常回
        if actor == "aion":
            digest = await _reply_aion(room_id, current, context_limit, query_text, model_key, _q,
                                       tts_enabled=tts_enabled, tts_voice=tts_aion_voice,
                                       digest_result=digest, whisper_mode=whisper_mode)
        elif actor == "connor":
            digest = await _reply_connor(room_id, current, context_limit, query_text, _q,
                                         connor_model_key=connor_model_key, tts_enabled=tts_enabled,
                                         tts_voice=tts_connor_voice, digest_result=digest, whisper_mode=whisper_mode)
        else:  # 狗蛋等座位：能看到前面所有人的话
            use_native = actor == "ai3" and native_initial and not native_used
            if use_native:
                native_used = True
            await _generate_seat_reply(room_id, room_now, current, _q, context_limit, actor=actor, group=True,
                                       native_home=use_native, native_turn_id=native_turn_id if use_native else None)
        said = await _latest_text_from(room_id, actor, started)
        if said:
            turn.heard(actor, said)


async def _latest_text_from(room_id: str, sender: str, since: float) -> str:
    """这一轮里这位刚说的话（用来看他 @ 了谁）。没说成、读不到都是空串：@ 接力只是锦上添花，不能耽误后面的人回话。"""
    try:
        async with get_db() as db:
            row = await (await db.execute(
                "SELECT content, attachments FROM chatroom_messages WHERE room_id=? AND sender=? AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1", (room_id, sender, since))).fetchone()
    except Exception as error:
        print(f"[CHATROOM] 读 {sender} 刚说的话失败，这次不看 @: {type(error).__name__}")
        return ""
    if not row:
        return ""
    try:
        atts = json.loads(row[1] or "[]")
    except (ValueError, TypeError):
        return ""
    if any(isinstance(att, dict) and att.get("type") == "chatroom_reply_failure" for att in atts):
        return ""
    return str(row[0] or "")


def _group_seat_members(*, native_home=False) -> list[str]:
    """群聊里除小克、Lucien 外要发言的座位：已启用、已选好模型（没准备好的直接跳过，不报错）。"""
    members = []
    for actor in seat_chat.SEAT_ACTORS:
        try:
            if native_home and actor == "ai3":
                _native_jasper_ready()
            else:
                seat_chat.check_ready(actor)
        except seat_chat.SeatNotReady:
            continue
        members.append(actor)
    return members


@_chatroom_reply_guard("aion")
async def _reply_aion(room_id, msgs, context_limit, query_text, model_key, _q, *, tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False, ambient_context: str = "", capture_user_turn: bool = True, hub_background: bool = False, history_before: float | None = None):
    msgs = group_prompt_rows(msgs, room_id)
    query_text = (memory_hub_bridge.paired_user_message(msgs, "aion")
                  if capture_user_turn and not ambient_context and not hub_background else "")
    ai_label = _name_for_identity("aion")
    await _q.put({"type": "preparing", "sender": "aion"})
    aion_history, digest_out = await build_aion_group_context(
        room_id, msgs, context_limit, query_text,
        include_image_attachments=not bool(ambient_context),
        digest_result=digest_result,
        whisper_mode=whisper_mode,
        memory_hub_background=hub_background or bool(ambient_context) or not capture_user_turn,  # 不是她在说话
        **({"history_before": history_before} if history_before is not None else {}),
    )
    if ambient_context:
        aion_history.append({"role": "user", "content": append_message_meta(ambient_context, time.time(), "环境语音")})
    add_rich_ui_prompt(aion_history)
    _process_voice_attachments(aion_history)
    append_group_turn_style(aion_history, _group_reaction_context(room_id, msgs))
    aion_msg_id = f"cm_{int(time.time() * 1000)}_a"
    await _q.put({"type": "aion_start", "id": aion_msg_id})

    full_text = ""
    has_error = False
    error_text = None
    tts_from_model = True
    usage_meta: dict = {}
    from cache_request_trace import seed as seed_cache_trace
    seed_cache_trace(usage_meta, scope="room", identifier=room_id, context_limit=context_limit)
    transport_mode = resolve_model_transport_mode(model_key)
    live_tts = None
    if transport_mode == "safe_live" and tts_enabled and tts_voice:
        live_tts = TTSStreamer(
            aion_msg_id,
            tts_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
        )

    async def content_stream():
        usage_meta.pop("provider_error", None)
        _mark_first_text = model_started()
        async for chunk in isolate_model_stream(stream_ai(aion_history, model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
            if usage_meta.get("provider_error"):
                raise RuntimeError(usage_meta["provider_error"])
            if chunk.startswith(CLI_STATUS_PREFIX):
                await _q.put({"type": "aion_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                continue
            _mark_first_text(chunk)
            yield chunk

    transport_outcome = await _consume_chatroom_realtime_stream(
        content_stream,
        _q,
        chunk_type="aion_chunk",
        model_key=model_key,
        tts_streamer=live_tts,
        transport_mode=transport_mode,
    )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        await _save_chatroom_reply_failure(
            room_id,
            "aion",
            _q,
            transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason,
            partial_text=transport_outcome.result.committed_text,
            msg_id=aion_msg_id,
        )
        return digest_out
    stream_result = transport_outcome.result
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    if not full_text.strip():
        await _save_chatroom_reply_failure(room_id, "aion", _q, error_text or "empty_response", msg_id=aion_msg_id)
        return digest_out

    full_text, liked = await _apply_group_likes(full_text, room_id, "aion", msgs,
                                                not has_error and not safety_notice and not ambient_context and capture_user_turn and not hub_background)
    if liked and not full_text.strip():
        await _q.put({"type": "aion_done", "message": None})
        return digest_out

    # 工具指令处理（从文本中剥离并执行）
    try:
        clean_text, triggered = await _process_chatroom_commands(
            full_text,
            room_id,
            "aion",
            aion_msg_id,
            _q,
            user_text=query_text,
            allow_outing=not ambient_context and capture_user_turn and not hub_background,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[CHATROOM] _process_chatroom_commands 异常: {e}")
        clean_text = _visible_chatroom_text(full_text)
        triggered = {}

    clean_text = _normalize_cli_bubble_breaks(clean_text, model_key)

    if (triggered.get("ability_help") or triggered.get("memory_search") or triggered.get("patrol") or triggered.get("outing")) and not clean_text:
        await _q.put({"type": "aion_done", "message": None})
        await _emit_chatroom_debug(_q, _chatroom_debug_payload(  # 只有搜记忆 / 巡逻指令时也写系统日志（Codex §128）
            room_id=room_id, model_key=model_key, msg_id=aion_msg_id, history=aion_history, digest_result=digest_out,
            usage_meta=usage_meta, has_error=has_error, error_text=error_text,
        ))
        _fire_chatroom_followups(triggered, room_id, "aion", model_key, aion_msg_id)
        return digest_out

    # TTS 用干净文本
    if tts_enabled and tts_voice and clean_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(aion_msg_id, tts_voice, manager, sse_queue=_q)
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(clean_text)
        await live_tts.flush()

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    # 保存干净文本
    saved_imgs = await _extract_and_save_images(clean_text)
    aion_msg = await _save_msg(
        room_id, "aion", clean_text, aion_msg_id,
        attachments=saved_imgs + _music_attachments_from_triggered(triggered) + _luckin_attachments_from_triggered(triggered) + _toy_attachments_from_triggered(triggered),
        auto_tts=not safety_notice and tts_from_model and not (tts_enabled and tts_voice and clean_text),
        usage_meta=usage_meta, reasoning_content=usage_meta.get("reasoning_content", "").strip(),
    )
    await _q.put({"type": "aion_done", "message": aion_msg})
    await _turtle_soup(room_id, "aion", clean_text, _q)
    if not has_error and not safety_notice and not ambient_context and capture_user_turn:
        memory_hub_bridge.schedule_chatroom_capture(
            "aion", memory_hub_bridge.paired_user_message(msgs, "aion"), clean_text, await _get_room_type(room_id),
            room_id,
        )
    await _emit_chatroom_debug(_q, _chatroom_debug_payload(
        room_id=room_id,
        model_key=model_key,
        msg_id=aion_msg_id,
        history=aion_history,
        digest_result=digest_out,
        usage_meta=usage_meta,
        has_error=has_error,
        error_text=error_text,
    ))

    # 触发后续动作（异步，不阻塞后续 AI 回复）
    await _queue_legacy_private_remember(triggered, room_id, "aion", aion_msg_id, _q,
                                         success=not has_error and not safety_notice and not ambient_context and capture_user_turn and not hub_background)
    _fire_chatroom_followups(triggered, room_id, "aion", model_key, aion_msg_id)

    return digest_out


@_chatroom_reply_guard("connor")
async def _reply_connor(room_id, msgs, context_limit, query_text, _q, *, connor_model_key="Codex", tts_enabled=False, tts_voice="", digest_result=None, whisper_mode=False, ambient_context: str = "", capture_user_turn: bool = True, hub_background: bool = False, history_before: float | None = None):
    msgs = group_prompt_rows(msgs, room_id)
    query_text = (memory_hub_bridge.paired_user_message(msgs, "connor")
                  if capture_user_turn and not ambient_context and not hub_background else "")
    connor_label = _name_for_identity("connor")
    await _q.put({"type": "preparing", "sender": "connor"})
    connor_history, digest_out = await build_connor_group_context(
        room_id, msgs, context_limit, query_text,
        include_image_attachments=not bool(ambient_context),
        digest_result=digest_result,
        whisper_mode=whisper_mode,
        memory_hub_background=hub_background or bool(ambient_context) or not capture_user_turn,  # 不是她在说话
        **({"history_before": history_before} if history_before is not None else {}),
    )
    if ambient_context:
        connor_history.append({"role": "user", "content": append_message_meta(ambient_context, time.time(), "环境语音")})
    add_rich_ui_prompt(connor_history)
    _process_voice_attachments(connor_history)
    append_group_turn_style(connor_history, _group_reaction_context(room_id, msgs))
    connor_msg_id = f"cm_{int(time.time() * 1000)}_c"
    await _q.put({"type": "connor_start", "id": connor_msg_id})

    full_text = ""
    has_error = False
    error_text = None
    tts_from_model = True
    usage_meta: dict = {}
    from cache_request_trace import seed as seed_cache_trace
    seed_cache_trace(usage_meta, scope="room", identifier=room_id, context_limit=context_limit)
    import codex_chat_session
    # Never resume the pre-isolation native thread, even if its prompt prefix looks similar.
    codex_chat_session.begin(usage_meta, room_id, "group-room-scoped-v1", context_limit,
                             allowed=not whisper_mode and not ambient_context and capture_user_turn and not hub_background)
    transport_mode = resolve_model_transport_mode(_resolve_connor_model(connor_model_key))
    live_tts = None
    if transport_mode == "safe_live" and tts_enabled and tts_voice:
        live_tts = TTSStreamer(
            connor_msg_id,
            tts_voice,
            manager,
            sse_queue=_q,
            low_latency_first_chunk=True,
        )

    async def content_stream():
        usage_meta.pop("provider_error", None)
        _mark_first_text = model_started()
        async for chunk in isolate_model_stream(_stream_connor_model(connor_history, connor_model_key, usage_meta), usage_meta, status_prefix=CLI_STATUS_PREFIX):
            if usage_meta.get("provider_error"):
                raise RuntimeError(usage_meta["provider_error"])
            if chunk.startswith(CLI_STATUS_PREFIX):
                await _q.put({"type": "connor_status", "text": chunk[len(CLI_STATUS_PREFIX):]})
                continue
            _mark_first_text(chunk)
            yield chunk

    transport_outcome = await _consume_chatroom_realtime_stream(
        content_stream,
        _q,
        chunk_type="connor_chunk",
        model_key=_resolve_connor_model(connor_model_key),
        tts_streamer=live_tts,
        transport_mode=transport_mode,
    )
    if transport_outcome.manual_retry_required or transport_outcome.result.stop_reason:
        await _save_chatroom_reply_failure(
            room_id,
            "connor",
            _q,
            transport_outcome.result.diagnostic_error or transport_outcome.result.stop_reason,
            partial_text=transport_outcome.result.committed_text,
            msg_id=connor_msg_id,
        )
        return digest_out
    stream_result = transport_outcome.result
    full_text = stream_result.committed_text
    safety_notice = stream_result.notice
    has_error = stream_result.stop_reason is not None
    error_text = stream_result.diagnostic_error or stream_result.stop_reason
    tts_from_model = bool(full_text)

    full_text = full_text.strip()
    if not full_text:
        await _save_chatroom_reply_failure(room_id, "connor", _q, error_text or "empty_response", msg_id=connor_msg_id)
        return digest_out

    raw_for_session = full_text
    full_text, liked = await _apply_group_likes(full_text, room_id, "connor", msgs,
                                                not has_error and not safety_notice and not ambient_context and capture_user_turn and not hub_background)
    if liked and not full_text.strip():
        await _q.put({"type": "connor_done", "message": None})
        return digest_out

    # 工具指令处理
    commands_ok = True
    try:
        clean_text, triggered = await _process_chatroom_commands(
            full_text,
            room_id,
            "connor",
            connor_msg_id,
            _q,
            user_text=query_text,
            allow_outing=not ambient_context and capture_user_turn and not hub_background,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[CHATROOM] _process_chatroom_commands 异常: {e}")
        clean_text = _visible_chatroom_text(full_text)
        triggered = {}
        commands_ok = False

    clean_text = _normalize_cli_bubble_breaks(clean_text, connor_model_key)

    if (triggered.get("ability_help") or triggered.get("memory_search") or triggered.get("patrol") or triggered.get("outing")) and not clean_text:
        await _q.put({"type": "connor_done", "message": None})
        await _emit_chatroom_debug(_q, _chatroom_debug_payload(  # 只有搜记忆 / 巡逻指令时也写系统日志（Codex §128）
            room_id=room_id, model_key=connor_model_key, msg_id=connor_msg_id, history=connor_history, digest_result=digest_out,
            usage_meta=usage_meta, has_error=has_error, error_text=error_text,
        ))
        _fire_chatroom_followups(
            triggered, room_id, "connor", connor_model_key, connor_msg_id
        )
        return digest_out

    # TTS 用干净文本
    if tts_enabled and tts_voice and clean_text and tts_from_model:
        if live_tts is None:
            live_tts = TTSStreamer(
                connor_msg_id,
                tts_voice,
                manager,
                sse_queue=_q,
            )
        if transport_outcome.used_fallback or transport_mode != "safe_live":
            live_tts.feed(clean_text)
        await live_tts.flush()

    if safety_notice:
        clean_text = f"{clean_text}\n\n[{safety_notice}]".strip()
    clean_text = _rewrite_connor_paths(clean_text)
    saved_imgs = await _extract_and_save_images(clean_text)
    continuation_allowed = commands_ok and not triggered and not has_error and not safety_notice and not ui_seen(usage_meta) and not liked
    codex_chat_session.bind_processed(usage_meta, raw_text=raw_for_session, processed_text=clean_text,
                                     message_id=connor_msg_id, allowed=continuation_allowed)
    connor_msg = await _save_msg(
        room_id, "connor", clean_text, connor_msg_id,
        attachments=saved_imgs + _music_attachments_from_triggered(triggered) + _luckin_attachments_from_triggered(triggered) + _toy_attachments_from_triggered(triggered),
        auto_tts=not safety_notice and tts_from_model and not (tts_enabled and tts_voice and clean_text),
        usage_meta=usage_meta, reasoning_content=usage_meta.get("reasoning_content", "").strip(),
    )
    # Verify the actual DB row after all broadcast hooks have completed.
    await codex_chat_session.confirm_room_saved(usage_meta, connor_msg, "group",
                                     allowed=continuation_allowed)
    await _q.put({"type": "connor_done", "message": connor_msg})
    await _turtle_soup(room_id, "connor", clean_text, _q)
    if not has_error and not safety_notice and not ambient_context and capture_user_turn:
        memory_hub_bridge.schedule_chatroom_capture(
            "connor", memory_hub_bridge.paired_user_message(msgs, "connor"), clean_text, await _get_room_type(room_id),
            room_id,
        )
    await _emit_chatroom_debug(_q, _chatroom_debug_payload(
        room_id=room_id,
        model_key=connor_model_key,
        msg_id=connor_msg_id,
        history=connor_history,
        digest_result=digest_out,
        usage_meta=usage_meta,
        has_error=has_error,
        error_text=error_text,
    ))

    # 触发后续动作
    await _queue_legacy_private_remember(triggered, room_id, "connor", connor_msg_id, _q,
                                         success=not has_error and not safety_notice and not ambient_context and capture_user_turn and not hub_background)
    _fire_chatroom_followups(triggered, room_id, "connor", connor_model_key, connor_msg_id)

    return digest_out


# ══════════════════════════════════════════════════
#  AI 互聊
# ══════════════════════════════════════════════════

@router.post("/rooms/{room_id}/ai-chat")
@cancellable("chatroom", _save_cancelled_reply)
async def trigger_ai_chat(room_id: str, body: AiChatTrigger):
    """触发 AI 互聊（Aion 和 Connor 轮流对话，其他家人跟着接话）。只在群聊里可以用。"""
    room, msgs = await _load_room_and_messages(room_id)
    if not room:
        return {"error": "房间不存在"}
    if room.get("type") != "group":
        # 页面只在群聊里显示这个按钮；服务器这边也拦住，私聊记录不会被拉给别的 AI
        raise HTTPException(409, "只有群聊可以让 AI 们互相聊天")

    max_rounds = body.rounds or room.get("ai_chat_rounds", 1)
    model_key, connor_model_key = _room_models(body)
    context_limit = room.get("context_minutes", 30)
    tts_enabled = body.tts_enabled
    tts_aion_voice = body.tts_aion_voice
    tts_connor_voice = body.tts_connor_voice

    _q: asyncio.Queue = GenerationQueue()

    async def _bg_ai_chat():
        nonlocal msgs
        try:
            digest = None
            reply_order = load_chatroom_config().get("reply_order", "random")
            for round_num in range(max_rounds):
                await _q.put({"type": "round_start", "round": round_num + 1, "total": max_rounds})

                query_text = memory_hub_bridge.spoken_text(msgs[-1]["content"], msgs[-1].get("attachments")) if msgs else ""
                # 第一轮是她按下去的；后面几轮是 AI 接 AI，最后一句不是她说的（狐狸 §178 M1）。
                # 只告诉 Hub，不改 capture：记录规则还是原来那样
                hub_background = round_num > 0

                # 决定回复顺序
                if reply_order == "connor":
                    aion_first = False
                elif reply_order == "aion":
                    aion_first = True
                else:
                    aion_first = random.choice([True, False])

                if aion_first:
                    digest = await _reply_aion(
                        room_id, msgs, context_limit, query_text, model_key, _q,
                        tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest,
                        hub_background=hub_background,
                    )
                    _, msgs = await _load_room_and_messages(room_id)
                    digest = await _reply_connor(
                        room_id, msgs, context_limit, query_text, _q,
                        connor_model_key=connor_model_key,
                        tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest,
                        hub_background=hub_background,
                    )
                else:
                    digest = await _reply_connor(
                        room_id, msgs, context_limit, query_text, _q,
                        connor_model_key=connor_model_key,
                        tts_enabled=tts_enabled, tts_voice=tts_connor_voice, digest_result=digest,
                        hub_background=hub_background,
                    )
                    _, msgs = await _load_room_and_messages(room_id)
                    digest = await _reply_aion(
                        room_id, msgs, context_limit, query_text, model_key, _q,
                        tts_enabled=tts_enabled, tts_voice=tts_aion_voice, digest_result=digest,
                        hub_background=hub_background,
                    )

                # 其他家人（狗蛋等）也接一轮
                for actor in _group_seat_members():
                    room_now, msgs = await _load_room_and_messages(room_id)
                    if (room_now or {}).get("type") != "group":
                        break
                    await _generate_seat_reply(room_id, room_now, msgs, _q, context_limit, actor=actor, group=True,
                                               hub_background=hub_background)

                # 重新加载消息
                _, msgs = await _load_room_and_messages(room_id)

        except Exception as e:
            import traceback
            traceback.print_exc()
            await _save_chatroom_generation_failure(room_id, _q, e)
        finally:
            await _q.put({"type": "done"})

    spawn_generation_task(_bg_ai_chat())

    async def generate():
        while True:
            data = await _q.get()
            if data.get("type") == "done":
                break
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


# ══════════════════════════════════════════════════
#  记忆
# ══════════════════════════════════════════════════

@router.get("/rooms/{room_id}/memories")
async def list_room_memories(room_id: str):
    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, room_id, scope, content, keywords, importance, created_at, unresolved, "
            "source_start_ts, source_end_ts, source_msg_id, memory_kind, evidence_summary, evidence_detail_level "
            "FROM chatroom_memories WHERE COALESCE(archive_state,'active')='active' "
            "ORDER BY COALESCE(source_end_ts, source_start_ts, created_at) DESC",
        )
        rows = await cur.fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if not item.get("memory_kind"):
                item["memory_kind"] = "daily" if (
                    item.get("source_start_ts") and item.get("source_end_ts")
                    and not str(item.get("source_msg_id") or "").strip()
                ) else "long_term"
            item["memory_kind_label"] = "日常" if item["memory_kind"] == "daily" else "长期重要"
            explicit_source = bool(str(item.get("source_msg_id") or "").strip())
            source_ids = _source_ids_for_chatroom_memory(item)
            if explicit_source:
                item["source_count"] = len(source_ids)
            elif item.get("source_start_ts") and item.get("source_end_ts"):
                cur = await db.execute(
                    "SELECT COUNT(*) FROM chatroom_messages "
                    "WHERE sender != 'system' AND created_at >= ? AND created_at <= ?",
                    (item["source_start_ts"], item["source_end_ts"]),
                )
                item["source_count"] = (await cur.fetchone())[0]
            else:
                item["source_count"] = 0
            item.update(_memory_time_payload(item))
            result.append(item)
        return result


@router.post("/rooms/{room_id}/digest")
async def trigger_digest(room_id: str, body: Optional[DigestTrigger] = None):
    connor_model_key = _resolve_connor_model(body.connor_model if body else None)
    result = await digest_chatroom(model_key=connor_model_key)
    return result


@router.post("/rooms/{room_id}/memories")
async def create_memory(room_id: str, body: MemoryCreate):
    await _ensure_chatroom_memory_source_column()
    # 确定 scope
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (room_id,))
        room = await cur.fetchone()
    scope = "connor" if room and room["type"] == "connor_1v1" else "group"

    mem_id = await save_chatroom_memory(
        room_id=room_id,
        scope=scope,
        content=body.content,
        keywords=body.keywords,
        importance=body.importance,
        memory_kind="daily" if body.memory_kind == "daily" else "long_term",
        evidence_summary=body.evidence_summary,
    )
    return {"ok": True, "id": mem_id}


@router.put("/memories/{mem_id}")
async def update_memory(mem_id: str, body: MemoryUpdate):
    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        sets, vals = [], []
        if body.content is not None:
            sets.append("content=?")
            vals.append(body.content)
        if body.keywords is not None:
            sets.append("keywords=?")
            vals.append(body.keywords)
        if body.importance is not None:
            sets.append("importance=?")
            vals.append(body.importance)
        if body.memory_kind is not None:
            sets.append("memory_kind=?")
            vals.append("daily" if body.memory_kind == "daily" else "long_term")
        if body.unresolved is not None:
            sets.append("unresolved=?")
            vals.append(1 if body.unresolved else 0)
        if body.evidence_summary is not None:
            sets.append("evidence_summary=?")
            vals.append(str(body.evidence_summary or "").strip())
        if sets:
            vals.append(mem_id)
            await db.execute(f"UPDATE chatroom_memories SET {', '.join(sets)} WHERE id=?", vals)
            await db.commit()

            # 如果内容修改了，重新生成 embedding
            if body.content is not None:
                emb = await get_embedding(body.content)
                if emb:
                    from memory import _pack_embedding
                    await db.execute("UPDATE chatroom_memories SET embedding=? WHERE id=?",
                                     (_pack_embedding(emb), mem_id))
                    await db.commit()
    return {"ok": True}


@router.patch("/memories/{mem_id}/unresolved")
async def toggle_memory_unresolved(mem_id: str):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT unresolved FROM chatroom_memories WHERE id=?",
            (mem_id,),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "message": "Memory not found"}
        new_val = 0 if row["unresolved"] else 1
        await db.execute(
            "UPDATE chatroom_memories SET unresolved=? WHERE id=?",
            (new_val, mem_id),
        )
        await db.commit()
    return {"ok": True, "unresolved": new_val}


@router.get("/memories/{mem_id}/source-legacy")
async def get_memory_source_legacy(mem_id: str):
    """追溯聊天室记忆对应的原始聊天记录（私聊+群聊）"""
    import aiosqlite
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT source_start_ts, source_end_ts FROM chatroom_memories WHERE id=?", (mem_id,))
        mem = await cur.fetchone()
    if not mem or not mem["source_start_ts"] or not mem["source_end_ts"]:
        return {"ok": False, "message": "该记忆没有可追溯的原文"}

    user_name, ai_name, connor_name = get_chatroom_names()
    start_ts, end_ts = mem["source_start_ts"], mem["source_end_ts"]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT sender, content, created_at FROM chatroom_messages "
            "WHERE sender != 'system' AND created_at >= ? AND created_at <= ? "
            "ORDER BY created_at ASC",
            (start_ts, end_ts),
        )
        rows = await cur.fetchall()

    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name, **_seat_name_map()}
    messages = []
    for r in rows:
        messages.append({
            "role": "assistant" if _is_ai_sender(r["sender"]) else "user",
            "name": name_map.get(r["sender"], r["sender"]),
            "content": r["content"],
            "created_at": r["created_at"],
        })
    return {"ok": True, "messages": messages}


@router.get("/memories/{mem_id}/source")
async def get_memory_source(mem_id: str):
    from memory_compression import resolve_source_message_ids

    await _ensure_chatroom_memory_source_column()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, content, keywords, source_start_ts, source_end_ts, source_msg_id, "
            "compression_batch_id "
            "FROM chatroom_memories WHERE id=?",
            (mem_id,),
        )
        mem = await cur.fetchone()
    if not mem:
        return {"ok": False, "message": "Memory not found"}
    selected_ids = set(_source_ids_for_chatroom_memory(mem))
    if not selected_ids and str(mem["compression_batch_id"] or "").strip():
        selected_ids.update(await resolve_source_message_ids("chatroom", mem_id))
    if not selected_ids and (not mem["source_start_ts"] or not mem["source_end_ts"]):
        return {"ok": False, "message": "No source messages for this memory"}

    user_name, ai_name, connor_name = get_chatroom_names()
    name_map = {"user": user_name, "aion": ai_name, "connor": connor_name, **_seat_name_map()}
    messages = []
    if mem["source_start_ts"] and mem["source_end_ts"]:
        async with get_db() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT id, sender, content, created_at FROM chatroom_messages "
                "WHERE sender != 'system' AND created_at >= ? AND created_at <= ? "
                "ORDER BY created_at ASC",
                (mem["source_start_ts"], mem["source_end_ts"]),
            )
            for row in await cur.fetchall():
                messages.append({
                    "id": f"chatroom:{row['id']}",
                    "role": "assistant" if _is_ai_sender(row["sender"]) else "user",
                    "name": name_map.get(row["sender"], row["sender"]),
                    "content": row["content"],
                    "created_at": row["created_at"],
                })

    if selected_ids:
        existing = {m["id"] for m in messages}
        extra = await _fetch_chatroom_source_rows_by_ids(list(selected_ids - existing))
        messages.extend([m for m in extra if m["id"] not in existing])
        messages = [m for m in messages if m["id"] in selected_ids]

    exact_mode = bool(selected_ids)
    keywords = _chatroom_keyword_list(mem["keywords"])
    needles = _chatroom_content_needles(mem["content"])
    scored = []
    for msg in messages:
        score = 1.0 if msg["id"] in selected_ids else _chatroom_source_score(mem, msg, keywords, needles)
        scored.append((score, msg["id"]))
    recommended_ids = selected_ids
    if not exact_mode and scored:
        positive = [(score, source_id) for score, source_id in scored if score > 0]
        positive.sort(key=lambda item: item[0], reverse=True)
        recommended_ids = {source_id for _, source_id in positive[:8]}

    messages.sort(key=lambda x: x["created_at"])
    for msg in messages:
        msg["selected"] = msg["id"] in recommended_ids
        msg["recommended"] = msg["selected"]
    return {
        "ok": True,
        "messages": messages,
        "selected_count": sum(1 for msg in messages if msg["selected"]),
        "selection_mode": "saved" if exact_mode else "suggested",
    }


@router.post("/memories/{mem_id}/source-selection")
async def save_memory_source_selection(mem_id: str, body: MemorySourceSelection):
    await _ensure_chatroom_memory_source_column()
    source_ids = []
    seen = set()
    for source_id in body.source_message_ids:
        text = str(source_id).strip()
        if not text or ":" not in text or text in seen:
            continue
        prefix, raw_id = text.split(":", 1)
        if prefix != "chatroom" or not raw_id:
            continue
        source_ids.append(text)
        seen.add(text)

    source_rows = await _fetch_chatroom_source_rows_by_ids(source_ids)
    found_ids = {row["id"] for row in source_rows}
    source_ids = [source_id for source_id in source_ids if source_id in found_ids]
    source_rows.sort(key=lambda row: row["created_at"])
    source_start = source_rows[0]["created_at"] if source_rows else None
    source_end = source_rows[-1]["created_at"] if source_rows else None
    source_text = json.dumps(source_ids, ensure_ascii=False)

    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, source_msg_id, source_start_ts, source_end_ts FROM chatroom_memories WHERE id=?",
            (mem_id,),
        )
        before = await cur.fetchone()
        if not before:
            return {"ok": False, "message": "Memory not found"}
        await db.execute(
            "CREATE TABLE IF NOT EXISTS chatroom_memory_source_edit_log ("
            "id TEXT PRIMARY KEY, mem_id TEXT NOT NULL, before_json TEXT, after_json TEXT, created_at REAL NOT NULL)"
        )
        before_dict = dict(before)
        after_dict = {
            "id": mem_id,
            "source_msg_id": source_text,
            "source_start_ts": source_start,
            "source_end_ts": source_end,
        }
        await db.execute(
            "INSERT INTO chatroom_memory_source_edit_log (id, mem_id, before_json, after_json, created_at) VALUES (?,?,?,?,?)",
            (
                f"chatroom_mem_source_edit_{time.time_ns()}",
                mem_id,
                json.dumps(before_dict, ensure_ascii=False),
                json.dumps(after_dict, ensure_ascii=False),
                now,
            ),
        )
        await db.execute(
            "UPDATE chatroom_memories SET source_msg_id=?, source_start_ts=?, source_end_ts=? WHERE id=?",
            (source_text, source_start, source_end, mem_id),
        )
        await db.commit()
    return {
        "ok": True,
        "id": mem_id,
        "source_msg_id": source_text,
        "source_start_ts": source_start,
        "source_end_ts": source_end,
        "selected_count": len(source_ids),
        **_memory_time_payload({"source_start_ts": source_start, "source_end_ts": source_end}),
    }


@router.delete("/memories/{mem_id}")
async def delete_memory(mem_id: str):
    async with get_db() as db:
        await db.execute("DELETE FROM chatroom_memories WHERE id=?", (mem_id,))
        await db.commit()
    return {"ok": True}
