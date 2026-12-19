"""
朋友圈 API：列表查询、发布、删除、点赞/踩、评论、AI 自动回复
"""

from generation_control import spawn_generation_task

import time, json, asyncio, random, re
from typing import Optional, Any
from datetime import datetime

import aiosqlite
from fastapi import APIRouter, Query
from pydantic import BaseModel

from config import DEFAULT_MODEL, SETTINGS, load_worldbook, resolve_model_key
from database import get_db
from ws import manager as ws_manager
from ai_providers import (
    stream_ai, CLI_STATUS_PREFIX, MODELS,
    _messages_have_images, _sentinel_describe_images,
)
from chatroom import (
    load_chatroom_config, send_to_connor, stream_connor_cli,
    _read_connor_persona, recall_chatroom_memories,
)
from context_builder import strip_tool_commands
from sync_events import broadcast_synced

router = APIRouter(prefix="/api/moments", tags=["moments"])


# ══════════════════════════════════════════════════
#  辅助函数
# ══════════════════════════════════════════════════

def _get_names() -> tuple[str, str, str]:
    """返回 (user_name, ai_name, connor_name)"""
    wb = load_worldbook()
    user_name = wb.get("user_name") or "用户"
    ai_name = wb.get("ai_name") or "AI"
    connor_name = load_chatroom_config().get("connor_name") or "AI"
    return user_name, ai_name, connor_name


def _parse_moment_reply_result(raw_text: str, *, expect_chat_decision: bool) -> tuple[str, bool, str]:
    """Parse the model reply while remaining compatible with the old plain-text format."""
    raw = (raw_text or "").strip()
    if not expect_chat_decision:
        return strip_tool_commands(raw).strip(), False, ""

    candidate = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    candidate = re.sub(r"\s*```$", "", candidate)
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start >= 0 and end > start:
        candidate = candidate[start:end + 1]

    try:
        data = json.loads(candidate)
    except Exception:
        data = None

    if not isinstance(data, dict):
        return strip_tool_commands(raw).strip(), False, ""

    comment = strip_tool_commands(str(data.get("comment") or "")).strip()
    chat_message = strip_tool_commands(str(data.get("chat_message") or "")).strip()
    send_chat_message = data.get("send_chat_message") is True and bool(chat_message)
    return comment, send_chat_message, chat_message


SEAT_AUTHORS = ("ai3", "ai4", "ai5", "ai6")
# 参考 IB 机的共享限额：AI 每条回复最多发 1 条动态；AI 动态 800 字、评论 300 字；每条动态最多 20 条评论
MAX_AI_MOMENTS_PER_REPLY = 1
MAX_AI_MOMENT_CHARS = 800
MAX_AI_COMMENT_CHARS = 300
MAX_COMMENTS_PER_MOMENT = 20


def _name_map() -> dict[str, str]:
    """内部身份 → 显示名：用户、小克、Lucien，加上已登记的座位 3～6。"""
    user_name, ai_name, connor_name = _get_names()
    names = {"user": user_name, "aion": ai_name, "connor": connor_name}
    try:
        import actors
        for actor_id in SEAT_AUTHORS:
            names[actor_id] = actors.display_name(actor_id) or actor_id
    except Exception:
        pass
    return names


def _ai_authors() -> tuple[str, ...]:
    """能回朋友圈的 AI：小克、Lucien，加上已启用、有人设、有模型的座位。"""
    import seat_chat
    ready = []
    for actor_id in SEAT_AUTHORS:
        try:
            seat_chat.check_ready(actor_id)
            ready.append(actor_id)
        except Exception:
            pass
    return ("aion", "connor", *ready)


def _author_display(author: str) -> str:
    """将内部 author 标识转换为显示名"""
    return _name_map().get(author, author)


def _normalize_attachments(raw: Any) -> list:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        try:
            items = json.loads(raw) if raw else []
        except Exception:
            items = []
    else:
        items = []
    result = []
    for item in items:
        if isinstance(item, str):
            url = item.strip()
        elif isinstance(item, dict):
            url = str(item.get("url") or "").strip()
        else:
            continue
        if url.startswith(("/uploads/", "/cr-uploads/")):
            result.append(url)
    return result


async def _prepare_moment_messages_for_model(messages: list[dict], model_key: str) -> list[dict]:
    model_key = resolve_model_key(model_key)
    cfg = MODELS.get(model_key) or {}
    provider = str(cfg.get("provider") or "")
    key = str(model_key or "").strip().lower()
    needs_sentinel = key == "codex" or (not cfg.get("vision", True)) or provider in {"codex_cli", "antigravity_cli"}
    if needs_sentinel and _messages_have_images(messages):
        return await _sentinel_describe_images(messages)
    return messages


async def _get_moment_with_comments(moment_id: str) -> Optional[dict]:
    """获取一条朋友圈及其评论和反应"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM moments WHERE id=?", (moment_id,))
        row = await cur.fetchone()
        if not row:
            return None
        moment = dict(row)
        moment["attachments"] = _normalize_attachments(moment.get("attachments"))

        cur = await db.execute(
            "SELECT *, CASE WHEN id IS NULL THEN rowid END AS read_rowid FROM moment_comments WHERE moment_id=? ORDER BY created_at ASC",
            (moment_id,),
        )
        moment["comments"] = [dict(r) for r in await cur.fetchall()]

        cur = await db.execute(
            "SELECT * FROM moment_reactions WHERE moment_id=?",
            (moment_id,),
        )
        moment["reactions"] = [dict(r) for r in await cur.fetchall()]
    return moment


def _format_moment_for_prompt(moment: dict) -> str:
    """将朋友圈及其评论格式化为 AI 可读的文本"""
    user_name, ai_name, connor_name = _get_names()
    name_map = _name_map()

    author_display = name_map.get(moment["author"], moment["author"])
    ts = datetime.fromtimestamp(moment["created_at"]).strftime("%Y-%m-%d %H:%M")
    attachments = _normalize_attachments(moment.get("attachments"))
    lines = [f"[朋友圈] {author_display} 发布于 {ts}：", moment["content"]]

    # 反应
    if attachments:
        lines.append(f"[配图] 这条朋友圈包含 {len(attachments)} 张图片，请结合图片内容评论。")

    reactions = moment.get("reactions", [])
    likes = [name_map.get(r["author"], r["author"]) for r in reactions if r["type"] == "like"]
    dislikes = [name_map.get(r["author"], r["author"]) for r in reactions if r["type"] == "dislike"]
    if likes:
        lines.append(f"👍 {', '.join(likes)}")
    if dislikes:
        lines.append(f"👎 {', '.join(dislikes)}")

    # 评论
    comments = moment.get("comments", [])
    if comments:
        lines.append("评论：")
        comment_map = {c["id"]: c for c in comments}
        for c in comments:
            c_author = name_map.get(c["author"], c["author"])
            reply_to = ""
            if c.get("reply_to_id"):
                parent = comment_map.get(c["reply_to_id"])
                if parent:
                    parent_author = name_map.get(parent["author"], parent["author"])
                    reply_to = f" 回复 {parent_author}"
            lines.append(f"  {c_author}{reply_to}：{c['content']}")

    return "\n".join(lines)


async def _get_recent_context_messages(who: str, limit: int = 30) -> list[dict]:
    """获取指定 AI 角色最近的聊天上下文（私聊+群聊合并排序）。
    who: 'aion' 或 'connor'
    """
    user_name, ai_name, connor_name = _get_names()
    name_map = _name_map()
    messages = []

    if who in SEAT_AUTHORS:
        import seat_chat
        merged = await seat_chat.merged_messages(who, limit)
        return [{"sender": m["sender"], "content": m["content"], "created_at": m["created_at"],
                 "source": "群聊" if m["source"] == "group" else "私聊"} for m in merged][-limit:]

    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        if who == "aion":
            # Aion 私聊：取最近的私聊消息
            cur = await db.execute(
                "SELECT role as sender, content, created_at FROM messages "
                "ORDER BY created_at DESC LIMIT ?", (limit,)
            )
            for row in await cur.fetchall():
                sender = "aion" if row["sender"] == "assistant" else "user"
                messages.append({
                    "sender": sender, "content": row["content"],
                    "created_at": row["created_at"], "source": "私聊"
                })
        else:
            # Connor 私聊：取 connor_1v1 房间消息
            cur = await db.execute(
                "SELECT rm.sender, rm.content, rm.created_at FROM chatroom_messages rm "
                "JOIN chatroom_rooms rr ON rm.room_id = rr.id "
                "WHERE rr.type = 'connor_1v1' AND rm.sender != 'system' "
                "ORDER BY rm.created_at DESC LIMIT ?", (limit,)
            )
            for row in await cur.fetchall():
                messages.append({
                    "sender": row["sender"], "content": row["content"],
                    "created_at": row["created_at"], "source": "私聊"
                })

        # 群聊消息（两个 AI 共享）
        cur = await db.execute(
            "SELECT rm.sender, rm.content, rm.created_at FROM chatroom_messages rm "
            "JOIN chatroom_rooms rr ON rm.room_id = rr.id "
            "WHERE rr.type = 'group' AND rm.sender != 'system' "
            "ORDER BY rm.created_at DESC LIMIT ?", (limit,)
        )
        for row in await cur.fetchall():
            messages.append({
                "sender": row["sender"], "content": row["content"],
                "created_at": row["created_at"], "source": "群聊"
            })

    # 按时间排序，取最近 limit 条
    messages.sort(key=lambda m: m["created_at"])
    messages = messages[-limit:]
    return messages


async def _get_recent_memories(who: str, limit: int = 5, query: str = "") -> list[str]:
    """获取指定 AI 角色最近的记忆。
    座位的记忆在 Memory Hub，按家里群口径（private_group）取一段——这会带私聊接续和私人记忆（memory-hub #85），
    小猫定：可以拿得到，靠提示词「涉及亲密 / 身体 / 私人情感的不写」约束，由模型自己判断。"""
    if who in SEAT_AUTHORS:
        try:
            import memory_hub_bridge
            block = await memory_hub_bridge.context_block(who, query, "moments", "private_group")
        except Exception:
            block = ""
        return [block] if block else []
    memories = []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        if who == "aion":
            # Aion 主记忆库
            cur = await db.execute(
                "SELECT content FROM memories ORDER BY created_at DESC LIMIT ?", (limit,)
            )
            memories.extend([row["content"] for row in await cur.fetchall()])
        else:
            # Connor 聊天室记忆
            cur = await db.execute(
                "SELECT content FROM chatroom_memories "
                "WHERE scope IN ('connor', 'group') "
                "ORDER BY created_at DESC LIMIT ?", (limit,)
            )
            memories.extend([row["content"] for row in await cur.fetchall()])

    return memories[:limit]


def _build_moment_reply_messages(
    who: str,
    moment: dict,
    context_msgs: list[dict],
    recent_memories: list[str],
    target_comment_id: str = None,
) -> list[dict]:
    """为 AI 回复朋友圈/评论构建 messages 列表"""
    user_name, ai_name, connor_name = _get_names()
    name_map = _name_map()
    my_name = name_map.get(who, who)

    messages = []

    # 1. 角色人设
    wb = load_worldbook()
    if who in SEAT_AUTHORS:
        import seat_chat
        messages.append({"role": "user", "content": f"[你的角色设定]\n你是{my_name}。\n\n{seat_chat._persona_text(who)}"})
        messages.append({"role": "assistant", "content": "收到，我会按照设定做自己。"})
    elif who == "aion":
        if wb.get("ai_persona"):
            messages.append({"role": "user", "content": f"[你的角色设定]\n{wb['ai_persona']}"})
            messages.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
    else:
        connor_persona = _read_connor_persona()
        if connor_persona:
            messages.append({"role": "user", "content": f"[你的角色设定]\n{connor_persona}"})
            messages.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})

    if wb.get("user_persona"):
        messages.append({"role": "user", "content": f"[{user_name}信息]\n{wb['user_persona']}"})
        messages.append({"role": "assistant", "content": "收到。"})

    # 2. 最近记忆
    if recent_memories:
        mem_text = "\n".join(f"- {m}" for m in recent_memories)
        memory_content = f"[最近的记忆]\n{mem_text}"
        hub_sources = [m for m in recent_memories if getattr(m, "_memory_hub_receipts", ())]
        if hub_sources:
            import memory_hub_bridge
            memory_content = memory_hub_bridge.with_delivery_receipts(memory_content, *hub_sources)
        messages.append({"role": "user", "content": memory_content})
        messages.append({"role": "assistant", "content": "收到，我会参考这些记忆。"})

    # 3. 最近聊天上下文
    if context_msgs:
        ctx_lines = []
        for m in context_msgs:
            sender_name = name_map.get(m["sender"], m["sender"])
            tag = f"[{m['source']}]" if m.get("source") else ""
            ctx_lines.append(f"{tag} {sender_name}: {m['content'][:300]}")
        ctx_text = "\n".join(ctx_lines)
        messages.append({"role": "user", "content": f"[最近聊天上下文]\n{ctx_text}"})
        messages.append({"role": "assistant", "content": "收到，我了解最近的对话内容了。"})

    # 4. 朋友圈内容 + 评论
    moment_text = _format_moment_for_prompt(moment)
    moment_msg = {"role": "user", "content": moment_text}
    moment_attachments = _normalize_attachments(moment.get("attachments"))
    if moment_attachments:
        moment_msg["attachments"] = moment_attachments
    messages.append(moment_msg)

    # 5. 任务指令（朋友圈全家都看得到：上面的聊天上下文里有私聊，私事不要写进评论）
    from group_post import moment_privacy_rule
    messages.append({"role": "user", "content": f"[提醒] {moment_privacy_rule(user_name)}"})
    messages.append({"role": "assistant", "content": "明白。"})
    if target_comment_id:
        # 回复某条评论
        target_comment = None
        parent_comment = None
        for c in moment.get("comments", []):
            if c["id"] == target_comment_id:
                target_comment = c
                break
        if target_comment:
            if target_comment.get("reply_to_id"):
                for c in moment.get("comments", []):
                    if c["id"] == target_comment["reply_to_id"]:
                        parent_comment = c
                        break
            commenter = name_map.get(target_comment["author"], target_comment["author"])
            reply_context = ""
            if parent_comment:
                parent_author = name_map.get(parent_comment["author"], parent_comment["author"])
                if parent_comment["author"] == who:
                    reply_context = f"TA刚刚是在回复你的评论：「{parent_comment['content']}」\n"
                else:
                    reply_context = f"TA刚刚是在回复{parent_author}的评论：「{parent_comment['content']}」\n"
            messages.append({"role": "user", "content": (
                f"[任务] {commenter}在这条朋友圈下评论了：「{target_comment['content']}」\n"
                f"{reply_context}"
                f"请你作为{my_name}，用简短自然的语气回复这条评论。"
                f"直接输出回复内容，不要加任何前缀标记。"
            )})
        else:
            messages.append({"role": "user", "content": (
                f"[任务] 请你作为{my_name}，对这条朋友圈写一条简短的评论。"
                f"直接输出评论内容，不要加任何前缀标记。"
            )})
    else:
        moment_author = name_map.get(moment["author"], moment["author"])
        if moment["author"] == "user":
            messages.append({"role": "user", "content": (
                f"[任务] {moment_author}发了一条朋友圈。"
                f"请你作为{my_name}，先写一条简短自然的朋友圈评论；"
                f"再根据这条朋友圈的内容，判断你是否还会自然地回到聊天窗口单独对{moment_author}说一句话。"
                f"聊天消息不能只是机械重复评论，要像你刚看到朋友圈后主动来找TA说话；"
                f"如果发送，需要自然包含足够的上下文，让后续聊天能知道你在回应什么。"
                f"只有确实值得单独延续到聊天时才设为 true，否则设为 false。"
                f"只输出一个 JSON 对象，不要输出 Markdown 或解释："
                f'{{"comment":"朋友圈评论","send_chat_message":false,"chat_message":""}}'
                f"其中 send_chat_message 必须是 JSON 布尔值；为 true 时 chat_message 必须填写。"
            )})
        else:
            messages.append({"role": "user", "content": (
                f"[任务] {moment_author}发了一条朋友圈。"
                f"作为{my_name}，你自己决定想不想回应。感想、调侃、鼓励、吐槽都可以，不必客套。"
                "没话想说就只输出 [PASS]；只想点赞就输出 [LIKE]；想评论就输出自然评论正文。"
                "既想点赞又想评论就在正文前加 [LIKE]。邀请不是必须回复的任务。"
            )})

    return messages


def _moment_context_limits(moment, target_comment_id):
    """Lightweight optional peer browsing, not user-directed conversation.

    Keep full context for direct comments, user posts, and disabled mode.
    The post, its comments, attachments, persona, privacy rules and Hub
    relevant recall are unaffected.
    """
    import os
    light = os.getenv("AIONSHOME_LIGHT_PEER_MOMENTS", "1").lower() not in ("0", "false", "off", "no")
    if light and target_comment_id is None and moment.get("author") in ("aion", "connor", *SEAT_AUTHORS):
        return 12, 3
    return 30, 5


async def _ai_reply_to_moment(who: str, moment_id: str, target_comment_id: str = None, *, mentioned: bool = False):
    """让指定的 AI 角色回复朋友圈或评论"""
    moment = await _get_moment_with_comments(moment_id)
    if not moment:
        return
    if mentioned and target_comment_id and not any(c["id"] == target_comment_id for c in moment.get("comments", [])):
        return  # 点名来源已删除，不再唤醒
    if len(moment.get("comments") or []) >= MAX_COMMENTS_PER_MOMENT:  # 评论满了，AI 不再加
        return

    # 获取上下文和记忆
    if who in SEAT_AUTHORS:
        import seat_chat
        from config import model_snapshot
        try:  # 停用、没人设、没模型都不回（历史评论也唤醒不了），不换别人的模型
            _, seat_model_key = seat_chat.check_ready(who)
        except seat_chat.SeatNotReady:
            return
        pinned = model_snapshot(seat_model_key)
    history_limit, memory_limit = _moment_context_limits(moment, target_comment_id)
    context_msgs = await _get_recent_context_messages(who, limit=history_limit)
    recent_memories = await _get_recent_memories(who, limit=memory_limit, query=str(moment.get("content") or ""))

    # 构建 messages
    messages = _build_moment_reply_messages(
        who, moment, context_msgs, recent_memories, target_comment_id
    )

    if mentioned:
        messages.append({"role": "user", "content": "你被这条朋友圈或评论点名 @ 了。请阅读上面的内容，自主决定是否回应。没话想说只输出 [PASS]，只点赞输出 [LIKE]，想评论直接写简短正文；点赞加评论可在正文前加 [LIKE]。不需要另发私聊消息。"})

    # 调用 AI
    full_text = ""
    try:
        if who in SEAT_AUTHORS:
            from config import ensure_model_unchanged
            model_messages = await _prepare_moment_messages_for_model(messages, seat_model_key)
            # 等待期间可能被停用、清空人设或换了模型：再核对一次，都没变才发（和下面发起调用之间没有 await）
            try:
                _, still_model = seat_chat.check_ready(who)
            except seat_chat.SeatNotReady:
                return
            if still_model != seat_model_key:
                return
            ensure_model_unchanged(seat_model_key, pinned)
            async for chunk in stream_ai(model_messages, seat_model_key, {}):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        elif who == "aion":
            # 取用户最近私聊会话选用的模型
            async with get_db() as _mdb:
                _mdb.row_factory = aiosqlite.Row
                _cur = await _mdb.execute(
                    "SELECT model FROM conversations ORDER BY updated_at DESC LIMIT 1"
                )
                _row = await _cur.fetchone()
            from config import aion_model_key
            _model = aion_model_key(_row["model"] if _row else "")  # 小克评论：不用 Codex
            _temp = SETTINGS.get("temperature")
            model_messages = await _prepare_moment_messages_for_model(messages, _model)
            async for chunk in stream_ai(model_messages, _model, temperature=_temp):
                if chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                full_text += chunk
        else:
            # Connor: 尝试 HTTP 服务，失败则走配置模型
            result = None
            if result and result != "__CONNOR_STILL_PROCESSING__":
                full_text = result
            else:
                cfg = load_chatroom_config()
                _connor_key = (cfg.get("connor_model") or "Codex").strip() or "Codex"
                model_messages = await _prepare_moment_messages_for_model(messages, _connor_key)
                if _connor_key == "Codex":
                    async for chunk in stream_connor_cli(messages=model_messages):
                        if chunk.startswith(CLI_STATUS_PREFIX):
                            continue
                        full_text += chunk
                else:
                    async for chunk in stream_ai(model_messages, _connor_key, {}):
                        if chunk.startswith(CLI_STATUS_PREFIX):
                            continue
                        full_text += chunk
    except Exception as e:
        print(f"[moments] AI 回复失败 ({who}): {e}")
        return

    expect_chat_decision = not mentioned and target_comment_id is None and moment.get("author") == "user"
    optional_peer = mentioned or (target_comment_id is None and moment.get("author") != "user")
    chosen_like = False
    if optional_peer:
        full_text, chosen_like = _peer_reaction(full_text)
    comment_text, send_chat_message, chat_message = _parse_moment_reply_result(
        full_text,
        expect_chat_decision=expect_chat_decision,
    )
    if not comment_text:
        if optional_peer and chosen_like:
            await _like_moment(who,moment_id)
        return
    comment_text = comment_text[:MAX_AI_COMMENT_CHARS]

    # 保存评论：「数一数还不满 20 条 → 插入」在同一个写事务里一次做完，生成期间名额被用完就不保存
    now = time.time()
    comment_id = f"mc_{time.time_ns()}_{who}"
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "INSERT INTO moment_comments (id, moment_id, author, content, reply_to_id, created_at) "
            "SELECT ?,?,?,?,?,? WHERE (SELECT COUNT(*) FROM moment_comments WHERE moment_id=?) < ?",
            (comment_id, moment_id, who, comment_text, target_comment_id, now, moment_id, MAX_COMMENTS_PER_MOMENT),
        )
        inserted = cur.rowcount > 0
        await db.commit()
    if not inserted:
        print(f"[moments] {who} 的评论没保存：朋友圈 {moment_id} 已满 {MAX_COMMENTS_PER_MOMENT} 条评论")
        return

    # 广播新评论
    comment_data = {
        "id": comment_id, "moment_id": moment_id, "author": who,
        "content": comment_text, "reply_to_id": target_comment_id, "created_at": now,
    }
    await broadcast_synced(ws_manager, {"type": "moment_comment", "data": comment_data})

    if send_chat_message:
        try:
            from autonomy import _save_private_message
            await _save_private_message(who, chat_message)
        except Exception as e:
            print(f"[moments] 朋友圈聊天续话发送失败 ({who}): {e}")

    # Peer top-level likes are chosen, not randomly assigned. Preserve
    # the existing user-post/direct-comment behaviour.
    if chosen_like if optional_peer else random.random() < 0.7:
        await _like_moment(who,moment_id)

    print(f"[moments] {who} 回复了朋友圈 {moment_id}: {comment_text[:50]}")

    # AI 评论了另一位 AI 的朋友圈：原作者回这一条一次（11-03 小猫：除了她，他们都不回别的 AI）。
    # 只在顶层评论时触发；作者的回复带着 target_comment_id，不会再触发，所以不会来回没完
    author = moment.get("author")
    if not mentioned:
        targets = [a for a in _moment_mentions(comment_text) if a != who]
        if targets:
            spawn_generation_task(_trigger_mentioned_roles(targets, moment_id, comment_id))
        elif target_comment_id is None and author not in (None, "", "user", who) and author in _ai_authors():
            spawn_generation_task(_ai_reply_to_moment(author, moment_id, comment_id))
    return comment_data


def _peer_reaction(raw):
    text = str(raw or "").strip()
    if text.upper() == "[PASS]":
        return "",False
    if text.upper().startswith("[LIKE]"):
        return text[6:].strip(),True
    return text,False


async def _like_moment(who,moment_id):
    now=time.time()
    rid=f"mr_{time.time_ns()}_{who}"
    try:
        async with get_db() as db:
            cur=await db.execute("""INSERT OR IGNORE INTO moment_reactions(id,moment_id,author,type,created_at)
                SELECT ?,?,?,'like',? WHERE EXISTS(SELECT 1 FROM moments WHERE id=?)""",
                (rid,moment_id,who,now,moment_id))
            await db.commit()
        if cur.rowcount:
            await broadcast_synced(ws_manager,{"type":"moment_reaction","data":{
                "id":rid,"moment_id":moment_id,"author":who,"type":"like","created_at":now}})
    except Exception as exc:
        print(f"[moments] like failed: {type(exc).__name__}")


def _moment_mentions(content: str) -> list[str]:
    from group_mentions import find_mentions
    return find_mentions(content, ("aion", "connor", *SEAT_AUTHORS))


async def _trigger_mentioned_roles(roles: list[str], moment_id: str, comment_id: str = None):
    for role in dict.fromkeys(roles):
        if role not in _ai_authors():
            continue
        try:
            await _ai_reply_to_moment(role, moment_id, comment_id, mentioned=True)
        except Exception as exc:
            print(f"[moments] mention failed: {type(exc).__name__}")


def post_reply_task(content: str, moment_id: str, author: str, expect_reply: bool):
    """A single dispatch for every publishing path, after the post commits."""
    targets = [role for role in _moment_mentions(content) if role != author]
    if targets:
        return _trigger_mentioned_roles(targets, moment_id)
    if expect_reply:
        return _trigger_ai_replies(moment_id, exclude_author=author)
    return None


@router.get("/mention-members")
async def mention_members():
    from group_mentions import names_for
    members = []
    for actor in _ai_authors():
        names = names_for(actor)
        if names:
            members.append({"id": actor, "name": names[0]})
    return {"members": members}


async def _trigger_ai_replies(moment_id: str, exclude_author: str = None):
    """触发 AI 角色回复朋友圈。exclude_author 为发布者自身，不需要自己回复自己。"""
    ai_roles = list(_ai_authors())
    reply_roles = [r for r in ai_roles if r != exclude_author]
    random.shuffle(reply_roles)

    for role in reply_roles:
        try:
            await _ai_reply_to_moment(role, moment_id)
            # 间隔一下，让回复有时间差
            await asyncio.sleep(random.uniform(1, 3))
        except Exception as e:
            print(f"[moments] {role} 回复朋友圈失败: {e}")


# ══════════════════════════════════════════════════
#  API 路由
# ══════════════════════════════════════════════════

@router.get("")
async def list_moments(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    before: Optional[float] = Query(None),
    before_id: Optional[str] = Query(None, max_length=160),
):
    """分页获取朋友圈列表（按时间倒序），包含评论和反应"""
    offset = (page - 1) * page_size
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT COUNT(*) as cnt FROM moments")
        total = (await cur.fetchone())["cnt"]
        if before is not None and before_id is not None:
            cur = await db.execute(
                "SELECT * FROM moments WHERE (created_at,id)<(?,?) ORDER BY created_at DESC,id DESC LIMIT ?",
                (before, before_id, page_size + 1),
            )
        elif before is not None:
            cur = await db.execute(
                "SELECT * FROM moments WHERE created_at<? ORDER BY created_at DESC,id DESC LIMIT ?",
                (before, page_size + 1),
            )
        else:
            cur = await db.execute(
                "SELECT * FROM moments ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                (page_size + 1, offset),
            )
        raw_moments = [dict(r) for r in await cur.fetchall()]
        has_more = len(raw_moments) > page_size
        moments = raw_moments[:page_size]

        for m in moments:
            m["attachments"] = _normalize_attachments(m.get("attachments"))
            cur = await db.execute(
                "SELECT *, CASE WHEN id IS NULL THEN rowid END AS read_rowid FROM moment_comments WHERE moment_id=? ORDER BY created_at ASC",
                (m["id"],),
            )
            m["comments"] = [dict(r) for r in await cur.fetchall()]

            cur = await db.execute(
                "SELECT * FROM moment_reactions WHERE moment_id=?",
                (m["id"],),
            )
            m["reactions"] = [dict(r) for r in await cur.fetchall()]

    return {
        "items": moments,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "next_cursor": moments[-1]["created_at"] if moments else None,
        "next_cursor_id": moments[-1]["id"] if moments else None,
    }


class MomentCreate(BaseModel):
    content: str
    attachments: list[Any] = []


@router.post("")
async def create_moment(body: MomentCreate):
    """用户发布朋友圈"""
    content = body.content.strip()
    attachments = _normalize_attachments(body.attachments)
    if not content and not attachments:
        return {"error": "内容不能为空"}

    now = time.time()
    moment_id = f"mt_{int(now * 1000)}"

    async with get_db() as db:
        await db.execute(
            "INSERT INTO moments (id, author, content, attachments, source_conv, source_msg_id, expect_reply, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (moment_id, "user", content, json.dumps(attachments, ensure_ascii=False), None, None, 1, now),
        )
        await db.commit()

    moment_data = {
        "id": moment_id, "author": "user", "content": content,
        "attachments": attachments,
        "source_conv": None, "source_msg_id": None,
        "expect_reply": 1, "created_at": now,
        "comments": [], "reactions": [],
    }

    # 广播新朋友圈
    await broadcast_synced(ws_manager, {"type": "moment_new", "data": moment_data})

    # 明确 @ 时只通知被点名的成员；没有 @ 保留既有互动逻辑。
    task = post_reply_task(content, moment_id, "user", True)
    if task is not None:
        spawn_generation_task(task)

    return moment_data


@router.delete("/{moment_id}")
async def delete_moment(moment_id: str):
    """删除朋友圈及其评论和反应"""
    async with get_db() as db:
        await db.execute("DELETE FROM moment_comments WHERE moment_id=?", (moment_id,))
        await db.execute("DELETE FROM moment_reactions WHERE moment_id=?", (moment_id,))
        await db.execute("DELETE FROM moments WHERE id=?", (moment_id,))
        await db.commit()
    await broadcast_synced(ws_manager, {"type": "moment_deleted", "data": {"id": moment_id}})
    return {"ok": True}


class ReactionBody(BaseModel):
    author: str  # user/aion/connor
    type: str  # like/dislike


@router.post("/{moment_id}/react")
async def toggle_reaction(moment_id: str, body: ReactionBody):
    """点赞/点踩（切换式：再次点击取消，换类型则替换）"""
    now = time.time()
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM moment_reactions WHERE moment_id=? AND author=?",
            (moment_id, body.author),
        )
        existing = await cur.fetchone()

        if existing:
            if existing["type"] == body.type:
                # 取消
                await db.execute("DELETE FROM moment_reactions WHERE id=?", (existing["id"],))
                await db.commit()
                await broadcast_synced(ws_manager, {"type": "moment_reaction_removed", "data": {
                    "moment_id": moment_id, "author": body.author,
                }})
                return {"ok": True, "action": "removed"}
            else:
                # 替换
                await db.execute(
                    "UPDATE moment_reactions SET type=?, created_at=? WHERE id=?",
                    (body.type, now, existing["id"]),
                )
                await db.commit()
                await broadcast_synced(ws_manager, {"type": "moment_reaction", "data": {
                    "id": existing["id"], "moment_id": moment_id,
                    "author": body.author, "type": body.type, "created_at": now,
                }})
                return {"ok": True, "action": "replaced"}
        else:
            react_id = f"mr_{int(now * 1000)}"
            await db.execute(
                "INSERT INTO moment_reactions (id, moment_id, author, type, created_at) "
                "VALUES (?,?,?,?,?)",
                (react_id, moment_id, body.author, body.type, now),
            )
            await db.commit()
            await broadcast_synced(ws_manager, {"type": "moment_reaction", "data": {
                "id": react_id, "moment_id": moment_id,
                "author": body.author, "type": body.type, "created_at": now,
            }})
            return {"ok": True, "action": "added", "id": react_id}


class CommentCreate(BaseModel):
    content: str
    reply_to_id: Optional[str] = None


@router.post("/{moment_id}/comments")
async def add_comment(moment_id: str, body: CommentCreate):
    """用户发表评论，若回复到 AI 评论则只触发被回复的 AI。"""
    content = body.content.strip()
    if not content:
        return {"error": "评论内容不能为空"}

    now = time.time()
    comment_id = f"mc_{int(now * 1000)}_u"
    target_ai_author = None

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT author FROM moments WHERE id=?", (moment_id,))
        moment_row = await cur.fetchone()
        if not moment_row:
            return {"error": "朋友圈不存在"}

        if body.reply_to_id:
            cur = await db.execute(
                "SELECT author FROM moment_comments WHERE id=? AND moment_id=?",
                (body.reply_to_id, moment_id),
            )
            parent_comment = await cur.fetchone()
            if not parent_comment:
                return {"error": "被回复的评论不存在"}
            if parent_comment["author"] in ("aion", "connor", *SEAT_AUTHORS):
                target_ai_author = parent_comment["author"]
        elif moment_row["author"] in ("aion", "connor", *SEAT_AUTHORS):
            # 用户直接评论了 AI 的朋友圈，让朋友圈作者回复。
            target_ai_author = moment_row["author"]

        await db.execute(
            "INSERT INTO moment_comments (id, moment_id, author, content, reply_to_id, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (comment_id, moment_id, "user", content, body.reply_to_id, now),
        )
        await db.commit()

    comment_data = {
        "id": comment_id, "moment_id": moment_id, "author": "user",
        "content": content, "reply_to_id": body.reply_to_id, "created_at": now,
    }
    await broadcast_synced(ws_manager, {"type": "moment_comment", "data": comment_data})

    mentioned = _moment_mentions(content)
    if mentioned:
        spawn_generation_task(_trigger_mentioned_roles(mentioned, moment_id, comment_id))
    elif target_ai_author:
        spawn_generation_task(_ai_reply_to_moment(target_ai_author, moment_id, comment_id))

    return comment_data


@router.delete("/{moment_id}/comments/{comment_id}")
async def delete_comment(moment_id: str, comment_id: str):
    """删除单条朋友圈评论，保留它下面已有的后续评论。"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id FROM moment_comments WHERE id=? AND moment_id=?",
            (comment_id, moment_id),
        )
        existing = await cur.fetchone()
        if not existing:
            return {"error": "评论不存在"}

        await db.execute(
            "UPDATE moment_comments SET reply_to_id=NULL WHERE moment_id=? AND reply_to_id=?",
            (moment_id, comment_id),
        )
        await db.execute(
            "DELETE FROM moment_comments WHERE id=? AND moment_id=?",
            (comment_id, moment_id),
        )
        await db.commit()

    await broadcast_synced(ws_manager, {"type": "moment_comment_deleted", "data": {
        "moment_id": moment_id, "comment_id": comment_id,
    }})
    return {"ok": True}


# Keep the existing 19 verified hidden duplicates out of both read queries.
_HIDDEN_POST_IDS = tuple(["mt_1795990044618", "mt_1796076261906", "mt_1796112267235", "mt_1796131659737", "mt_1796358554011", "mt_1796358561987", "mt_1796375149707", "mt_1796391178234", "mt_1796767760517", "mt_1796831984381", "mt_1796959522961", "mt_1797058331893", "mt_1797071234831", "mt_1797114132457", "mt_1797171446477", "mt_1797219444384", "mt_1797285994047", "mt_1797314444076", "mt_1797315585507"])
_TRIM = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_VISIBLE_COMMENT = """NOT EXISTS (
    SELECT 1 FROM moments AS m WHERE m.id=c.moment_id AND m.id IN (""" + ",".join("?" for _ in _HIDDEN_POST_IDS) + """)
    AND c.id IS NULL AND c.reply_to_id IS NULL AND m.author=c.author
    AND typeof(m.content)='text' AND typeof(c.content)='text'
    AND trim(m.content,?)<>'' AND trim(m.content,?)=trim(c.content,?)
    AND abs(c.created_at-m.created_at-60)<0.001
)"""
_VISIBLE_ARGS = (*_HIDDEN_POST_IDS,_TRIM,_TRIM,_TRIM)


@router.get("/unread")
async def check_unread():
    """检查是否有未读朋友圈（红点逻辑）"""
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        # 获取上次已读时间
        cur = await db.execute("SELECT last_read_at FROM moment_read_anchor WHERE id=1")
        row = await cur.fetchone()
        last_read = row["last_read_at"] if row else 0

        # 检查是否有新的朋友圈或评论
        cur = await db.execute(
            "SELECT COUNT(*) as cnt FROM moments WHERE created_at > ?", (last_read,)
        )
        new_moments = (await cur.fetchone())["cnt"]

        cur = await db.execute(
            "SELECT COUNT(*) as cnt FROM moment_comments AS c WHERE c.created_at > ? AND "+_VISIBLE_COMMENT,
            (last_read,*_VISIBLE_ARGS),
        )
        new_comments = (await cur.fetchone())["cnt"]

    return {"has_unread": (new_moments + new_comments) > 0, "new_moments": new_moments, "new_comments": new_comments}


class MomentReadReceipt(BaseModel):
    moments: list[str] = []
    comments: list[str] = []
    legacy: list[tuple[int,float]] = []


@router.post("/mark-read")
async def mark_read(body: Optional[MomentReadReceipt] = None):
    if (body is None or not 1 <= (len(body.moments)+len(body.comments)+len(body.legacy)) <= 400
            or any(not x or len(x)>160 for x in (*body.moments,*body.comments))):
        return {"ok": True, "advanced": False}
    m_ids, c_ids, legacy = set(body.moments), set(body.comments), set(body.legacy)
    now = time.time()
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute("SELECT last_read_at FROM moment_read_anchor WHERE id=1")).fetchone()
        last = row[0] if row else 0
        # The extra row makes even a batch-boundary timestamp safe.
        rows = await (await db.execute(
            "SELECT created_at,0,id,NULL FROM moments WHERE created_at>? AND created_at<=? "
            "UNION ALL SELECT c.created_at,1,c.id,c.rowid FROM moment_comments AS c "
            "WHERE c.created_at>? AND c.created_at<=? AND "+_VISIBLE_COMMENT+" ORDER BY 1 LIMIT 401",
            (last,now,last,now,*_VISIBLE_ARGS),
        )).fetchall()
        highest, group_time = last, None
        for stamp, kind, key, rowid in rows:
            if group_time is not None and stamp != group_time:
                highest = group_time
            if not (key in m_ids if not kind else key in c_ids if key is not None else (rowid,stamp) in legacy):
                break
            group_time = stamp
        else:
            if group_time is not None:
                highest = group_time
        if highest > last:
            await db.execute("INSERT OR REPLACE INTO moment_read_anchor (id,last_read_at) VALUES (1,?)",(highest,))
        await db.commit()
    return {"ok": True, "advanced": highest > last, "last_read_at": highest}
