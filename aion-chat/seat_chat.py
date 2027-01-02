"""
座位 3～6 的私聊（房间类型 seat_1v1）。

前两位（主 AI / 第二 AI）的私聊流程很重：本地记忆、摄像头、自主行动、归档都按它们的身份写死。
座位私聊走一条独立的轻量线路：
  人设 = 座位自己的 persona_sections（人设包导入）+ 世界书「关于用户」
  记忆 = Memory Hub（座位的 memory_hub 身份）：每轮读 incremental 上下文，新对话开头附交接卡
  模型 = 座位设置里的 model；没设或线路已停用时不回复，不偷偷换别的模型
"""

from __future__ import annotations

from clock_text import now_text
import asyncio
from datetime import datetime

import actors
import memory_hub_bridge
from config import MODELS, is_model_deprecated, load_worldbook
from context_builder import (append_message_meta, _parse_timeline_attachments,
                             _is_timeline_image_attachment, TIMELINE_IMAGE_CONTEXT_USER_TURNS,
                             shared_art_attachments, recent_shared_art_indices,
                             delivered_album_image, ALBUM_IMAGE_RECEIPT)
from group_post import group_privacy_rule
import group_mentions
from conversation_hygiene import without_ai_locks

SEAT_ROOM_TYPE = "seat_1v1"
SEAT_ACTORS = tuple(a for a in actors.SEAT_IDS if a not in ("aion", "connor"))


class SeatNotReady(Exception):
    """座位不能回复（未启用 / 没人设 / 没选模型），message 直接展示给用户。"""


def seat_model(actor_id: str) -> str:
    """返回座位自己的模型键；没设、不存在或已停用时返回空串（调用方必须跳过，不能降级）。"""
    import jasper_agent_client as native
    if actor_id == "ai3" and native.home_selected():
        return native.NATIVE_ROUTE
    actor = actors.get_actor(actor_id) or {}
    key = str(actor.get("model") or "").strip()
    if not key or key not in MODELS or is_model_deprecated(key):
        return ""
    from config import codex_forbidden
    if codex_forbidden(actor_id, key):  # 每次都核：启动时目录里还没有、后来才出现的 Codex 键也挡得住
        return ""
    return key


def check_ready(actor_id: str) -> tuple[dict, str]:
    if actor_id not in SEAT_ACTORS:
        raise SeatNotReady("这个房间没有对应的座位")
    actor = actors.get_actor(actor_id)
    if not actor or not actor.get("enabled"):
        raise SeatNotReady("这个座位还没启用")
    if not actors.persona_sections(actor_id).get("identity_core"):
        raise SeatNotReady(f"{actor['name']} 还没有人设，请先导入人设包")
    model = seat_model(actor_id)
    if not model:
        from config import CODEX_ONLY_FOR_LUCIEN, codex_forbidden
        if codex_forbidden(actor_id, actor.get("model")):
            raise SeatNotReady(f"{actor['name']} 选的是 Codex（{CODEX_ONLY_FOR_LUCIEN}），请在相遇卡里换一个模型")
        raise SeatNotReady(f"还没给 {actor['name']} 选模型（相遇卡 → 编辑 → 模型）")
    return actor, model


def _persona_text(actor_id: str) -> str:
    from persona_evolution import _compile_ai_persona_sections
    return _compile_ai_persona_sections(actors.persona_sections(actor_id))


def _speaker_name(sender: str, user_name: str) -> str:
    if sender == "user":
        return user_name
    if sender == "system":
        return "系统"
    try:
        return actors.display_name(sender) or sender
    except Exception:
        return sender


def _group_roster(user_name: str) -> str:
    """Return current family names, excluding seats that cannot actually chat."""
    names = [user_name]
    for actor_id in actors.SEAT_IDS:
        if actor_id in SEAT_ACTORS:
            try:
                actor, _ = check_ready(actor_id)
            except SeatNotReady:
                continue
            name = str(actor.get("name") or "").strip()
        else:
            name = str(actors.display_name(actor_id) or "").strip()
        if name:
            names.append(name)
    return "、".join(dict.fromkeys(name for name in names if name))


def _family_name_rule(user_name: str) -> str:
    """Give seat models the current display names without exposing legacy identity keys."""
    current = _group_roster(user_name)
    return (f"当前家庭成员姓名：{current}。称呼必须以这份当前名单为准；"
            "记忆里的旧称呼和程序内部标识都不能当作任何人的名字。")


async def merged_messages(actor_id: str, limit: int, *, group_room_id: str | None = None, history_before: float | None = None) -> list[dict]:
    """这位座位自己的私聊（所有窗口都算，窗口只是帮她整理）+ 所有家里群（不含台球等小游戏房间），
    合成一条时间线（同小克、Lucien）。每条带 source：private / group。
    系统消息不放进来，只有海龟汤「🐢 汤主」的话放进来（不然狗蛋看不到裁判的回答）。"""
    import json
    from database import get_db
    if group_room_id is not None and not group_room_id:
        return []
    where, keys = (
        ("r.type = 'group' AND m.room_id = ?", (group_room_id,)) if group_room_id is not None
        else ("(r.type = 'group' OR (r.type = ? AND r.actor = ?))", (SEAT_ROOM_TYPE, actor_id))
    )
    if history_before is not None:
        where = f"({where}) AND m.created_at < ?"
        keys = (*keys, history_before)
    async with get_db() as db:
        cur = await db.execute(
            "SELECT m.sender, m.content, m.created_at, m.attachments, r.type, m.id, m.room_id FROM chatroom_messages m "
            "JOIN chatroom_rooms r ON r.id = m.room_id "
            "WHERE (m.sender != 'system' OR (r.type = 'group' AND m.content LIKE '🐢 汤主%')) "
            + ("AND r.id NOT GLOB 'billiards_*' " if group_room_id is None else "")
            + f"AND {where} ORDER BY m.created_at DESC, m.rowid DESC LIMIT ?",
            (*keys, max(1, int(limit)) * 2),
        )
        rows = await cur.fetchall()
    out = []
    for sender, content, created_at, attachments, room_type, message_id, room_id in reversed(rows):
        try:
            atts = json.loads(attachments) if attachments else []
        except ValueError:
            atts = []
        out.append({"id": message_id, "room_id": room_id, "sender": sender, "content": content, "created_at": created_at,
                    "attachments": atts if isinstance(atts, list) else [],
                    "source": "group" if room_type == "group" else "private"})
    return without_ai_locks(out)


def _seat_image(attachment) -> bool:
    """Only known local image uploads, never link cards or unrelated metadata."""
    if isinstance(attachment, str):
        url = attachment
    elif isinstance(attachment, dict):
        kind = str(attachment.get("type") or "").lower()
        if kind and kind != "image" and not kind.startswith("image/"):
            return False
        url = attachment.get("url")
    else:
        return False
    if not isinstance(url, str) or not url.startswith(("/cr-uploads/", "/uploads/", "/screenshots/")):
        return False
    if any(c in url for c in ("?", "#", "\\", "%")) or ".." in url.split("/"):
        return False
    return _is_timeline_image_attachment(attachment)


def _history(actor_id: str, msgs: list[dict], limit: int, *, group: bool = False, user_name: str = "用户",
             image_room_id: str = "", include_image_attachments: bool = True) -> list[dict]:
    """房间消息 → 对话轮。私聊只保留用户和该座位的发言；群聊里别人（小猫和其他 AI）的话都标上名字、
    合并成 user 一侧。失败提示不进上下文。
    消息带 source（私聊 + 群聊合并的时间线）时按每条自己的来源处理，并在发送时间后标「群聊 / 私聊」。"""
    out: list[dict] = []
    window = without_ai_locks(msgs)[-max(1, limit):]
    # The merged text timeline includes this actor's other rooms. Do not carry
    # private photos into a group request, or images from another private room.
    # The local-room fallback has no source label and may lack room_id.
    def same_room(msg):
        if not image_room_id:
            return not msg.get("source")
        if msg.get("room_id"):
            return msg["room_id"] == image_room_id
        return not msg.get("source")

    eligible = [
        i for i, msg in enumerate(window)
        if msg.get("sender") == "user" and same_room(msg)
        and not any(isinstance(a, dict) and a.get("type") == "chatroom_reply_failure"
                    for a in _parse_timeline_attachments(msg.get("attachments")))
    ]
    retained = set(eligible[-TIMELINE_IMAGE_CONTEXT_USER_TURNS:]) if include_image_attachments else set()
    shared_art_indices = recent_shared_art_indices(window, local_group=group) if include_image_attachments else set()
    for idx, msg in enumerate(window):
        sender = msg.get("sender")
        atts = _parse_timeline_attachments(msg.get("attachments"))
        images = [a for a in atts if _seat_image(a)] if idx in retained else []
        source = msg.get("source")
        in_group = source == "group" if source else group
        label = ("群聊" if in_group else "私聊") if source else ""
        if any(isinstance(a, dict) and a.get("type") == "chatroom_reply_failure" for a in atts):
            continue
        content = str(msg.get("content") or "").strip()
        if delivered_album_image(msg) and (sender == actor_id or in_group):
            content = ALBUM_IMAGE_RECEIPT
        if eligible and idx == eligible[-1] and sender == "user":
            from xhs_shared_link import context_text
            content += context_text(atts)
        shared_art = shared_art_attachments(msg, local_group=group) if idx in shared_art_indices else []
        if shared_art:
            # Models consume images on user-side context, including when the
            # original artist is the receiving animal itself.
            art_text = ALBUM_IMAGE_RECEIPT if delivered_album_image(msg) else "[在家庭群分享的图片]"
            line = append_message_meta(f"【{_speaker_name(sender, user_name)}】{art_text}",
                                       msg.get("created_at"), label)
            if out and out[-1]["role"] == "user":
                out[-1]["content"] += "\n" + line
            else:
                out.append({"role": "user", "content": line})
            out[-1].setdefault("attachments", []).extend(shared_art[:1])
            continue
        if not content:
            if sender == "user" and atts:
                content = "[图片]"
            else:
                continue
        if sender == actor_id:
            out.append({"role": "assistant", "content": content})
        elif sender == "user" and not in_group:
            line = append_message_meta(content, msg.get("created_at"), label)
            if out and out[-1]["role"] == "user":
                out[-1]["content"] += "\n" + line
            else:
                out.append({"role": "user", "content": line})
            if images:
                out[-1].setdefault("attachments", []).extend(images)
        elif in_group and sender:
            line = append_message_meta(f"【{_speaker_name(sender, user_name)}】{content}", msg.get("created_at"), label)
            if out and out[-1]["role"] == "user":
                out[-1]["content"] += "\n" + line  # 连着几个人说话：并成一轮
            else:
                out.append({"role": "user", "content": line})
            if images:
                out[-1].setdefault("attachments", []).extend(images)
    while out and out[0]["role"] == "assistant":  # 前缀以 assistant 结尾，避免两条 assistant 相连
        out.pop(0)
    return out


def hub_query_for(actor_id: str, room_msgs: list[dict], *, system_wake: bool = False, her_turn: bool = True) -> str:
    """这一轮该告诉 Hub 的那句话。不从合并时间线猜：历史里的旧问题不等于她现在在问（狐狸 §175 M1）。
    - 系统叫醒（闹铃、监控、主动陪伴）：空。她没在说话，旧的「昨晚梦到什么」不能算这轮在问梦；
    - AI 之间自主接话：还是用房间最后一句来想相关的事，和原来一样；
    - 她说话：这位 AI 还没回应的她的那句原话（语音带转写）。群里轮到 TA 时最后一条常是别的 AI 说的。"""
    if system_wake:
        return ""
    if not her_turn:
        visible = without_ai_locks(room_msgs)
        last = visible[-1] if visible else {}
        return memory_hub_bridge.spoken_text(last.get("content"), last.get("attachments"))
    turn = memory_hub_bridge.pending_user_turn(room_msgs, actor_id)
    return memory_hub_bridge.spoken_text(turn.get("content"), turn.get("attachments")) if turn else ""


async def build_context(actor_id: str, msgs: list[dict], *, context_limit: int = 30, chat_id: str = "",
                        group: bool = False, query_text: str = "", background: bool = False,
                        include_image_attachments: bool = True, history_before: float | None = None) -> list[dict]:
    actor = actors.get_actor(actor_id) or {"name": actor_id}
    wb = load_worldbook()
    user_name = (wb.get("user_name") or "").strip() or "用户"
    # 新对话开头的交接卡由 context_block 自己判断并附上
    from context_builder import group_prompt_rows, scoped_group_hub, family_private_background
    if group:
        msgs = group_prompt_rows(msgs, chat_id)
        hub_task = asyncio.create_task(scoped_group_hub(actor_id, chat_id, msgs, background=background))
    else:
        hub_task = asyncio.create_task(memory_hub_bridge.context_block(
            actor_id, query_text, chat_id, "private", **({"background": True} if background else {})))

    messages: list[dict] = [
        {"role": "user", "content": f"[你的角色设定]\n你是{actor['name']}。\n\n{_persona_text(actor_id)}"},
        {"role": "assistant", "content": "收到，我会按照设定做自己。"},
    ]
    if wb.get("user_persona"):
        messages += [
            {"role": "user", "content": f"[{user_name}信息]\n{wb['user_persona']}"},
            {"role": "assistant", "content": "收到，我会记住。"},
        ]
    now = now_text(seconds=False)
    hub_block = await hub_task
    own_private = (await family_private_background(actor_id, chat_id, context_limit, history_before=history_before)
                   if group else "")
    memory_background = [hub_block, own_private]
    live_background = [f"[当前时间] {now}"]
    from capabilities import is_capability_enabled
    if is_capability_enabled("schedule"):  # 日程不会自己响，要在提示词里看得到才能「合适时机自然提起」
        try:
            from schedule import build_schedule_prompt, get_active_schedules
            live_background.append("[当前日程列表]\n" + build_schedule_prompt(await get_active_schedules(viewer=actor_id)))
        except Exception:
            pass
    if is_capability_enabled("desk_note"):
        import desk_notes
        memory_background.append(desk_notes.fresh_from_her_text(user_name))  # 一天内稳定，别放在秒级状态后面
    live_background.append(location_line())  # 位置会变，跟当前时间一起压到最后
    memory_text = "\n\n".join(b for b in memory_background if b)
    memory_text = memory_hub_bridge.with_delivery_receipts(memory_text, hub_block)
    if memory_text:
        messages += [
            {"role": "user", "content": memory_text, "_context": "memory"},
            {"role": "assistant", "content": "收到。", "_context": "memory_ack"},
        ]
    messages += [
        {"role": "user", "content": "\n\n".join(b for b in live_background if b), "_context": "live"},
        {"role": "assistant", "content": "收到。", "_context": "live_ack"},
        {"role": "user", "content": (
            f"[群聊说明]\n你现在在家里的群聊里。{_family_name_rule(user_name)}"
            f"{group_privacy_rule(user_name, own_private_context=bool(own_private))}下面是最近的聊天记录，"
            "【】里是说话的人，<meta> 里是发送时间，只供你参考，回复时都不要带。"
            "轮到你说话了：用你自己的口吻接话，可以回应任何人，不用替别人说话。"
            + group_mentions.hint_for(actor_id)
        ) if group else (
            f"[私聊说明]\n你现在在和{user_name}的私聊窗口里。下面是最近的聊天记录，"
            "<meta> 里是发送时间，只供你参考，回复时不要带。直接用你自己的口吻回复最后一条。"
        )},
        {"role": "assistant", "content": "明白了。"},
    ]
    abilities = _ability_lines(user_name, group, actor_id)
    wallet_state = ''
    if proactive_line(actor_id):
        abilities.append(proactive_line(actor_id))
    if is_capability_enabled("transfer"):  # 转账要带上 TA 自己钱包的余额
        try:
            from routes.seat_wallet import get_seat_balance
            balance = await get_seat_balance(actor_id)
            abilities.append(f"[转账：n元] — 给{user_name}转账（n为正整数），会从你自己的钱包余额中扣除。"
                             "余额不足时不要转账，系统也不会转。")
            wallet_state = f"【钱包当前状态】\n你的钱包当前余额：{balance:.2f}元。"
        except Exception:
            pass
    if abilities:
        messages += [
            {"role": "user", "content": "[你能用的指令]\n" + "\n\n".join(abilities), "_context": "abilities"},
            {"role": "assistant", "content": "好的，需要时我会用。"},
        ]
    if wallet_state:
        messages += [{"role":"user","content":wallet_state,"_context":"live"},
                     {"role":"assistant","content":"收到，我会参考当前余额。","_context":"live_ack"}]
    if any(m.get("source") for m in msgs):
        messages += [
            {"role": "user", "_context": "history", "content": (
                "[聊天记录说明]\n下面只有当前群聊。"
                if group else "[聊天记录说明]\n下面的记录把你和" + user_name
                + "的私聊、家里群聊按时间排在一起，<meta> 里标了每条是「群聊」还是「私聊」。"
            )},
            {"role": "assistant", "content": "明白了。"},
        ]
    from context_builder import _stable_window, CACHE_WINDOW_STEP
    limit = max(1,int(context_limit))
    cfg=MODELS.get(actor.get('model') or '') or {}
    if cfg.get('provider')=='custom_openai' and cfg.get('cache_marker',True) is not False:
        window = _stable_window(list(msgs[-(limit+CACHE_WINDOW_STEP):]),limit,
                                ('seat',actor_id,chat_id,group,limit))
    else:
        window = list(msgs[-limit:])
    history = _history(actor_id, window, len(window), group=group, user_name=user_name,
                       image_room_id=chat_id, include_image_attachments=include_image_attachments)
    if history:history[0] = {**history[0], "_context":"history"}
    messages += history
    # 「当前时间」在一大段记录最前面，离要回的那句太远（11-07：狗蛋早上七点说成十二点半）。
    # 在最后一条记录后面再写一遍（群里常常接在别的 AI 后面说，也要有）；系统叫醒由叫醒的提示自己写
    if messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), str):
        messages[-1] = {**messages[-1], "content": messages[-1]["content"] + f"\n\n（现在是 {now}）"}
    return messages


async def seat_target_room(actor_id: str) -> tuple[str, str]:
    """座位主动找她时去哪：和小克一样去她最近说话的地方——最近在群里说话就在那个群，
    最近在和 TA 私聊（或还没说过话）就去 TA 的私聊。别的座位私聊、Lucien 私聊、台球房不算。"""
    from database import get_db
    async with get_db() as db:
        cur = await db.execute(
            "SELECT r.id, r.type FROM chatroom_messages m JOIN chatroom_rooms r ON r.id = m.room_id "
            "WHERE m.sender = 'user' AND r.id NOT GLOB 'billiards_*' "
            "AND (r.type = 'group' OR (r.type = ? AND r.actor = ?)) "
            "ORDER BY m.created_at DESC LIMIT 1",
            (SEAT_ROOM_TYPE, actor_id),
        )
        row = await cur.fetchone()
    if row:  # 她最近说话的地方：群，或 TA 的某一个私聊窗口（可能有好几个，就用她说话的那个）
        return row[0], row[1]
    import routes.chatroom as chatroom_routes
    return await chatroom_routes._get_or_create_seat_room(actor_id), SEAT_ROOM_TYPE


def location_line() -> str:
    """和小克一样：位置上下文开关开着、位置追踪开着时，带上她现在的位置和天气。"""
    from capabilities import is_capability_enabled
    if not is_capability_enabled("location_context"):
        return ""
    try:
        from location import format_location_for_prompt, load_location_config
        if not load_location_config().get("enabled"):
            return ""
        text = format_location_for_prompt()
    except Exception:
        return ""
    return f"【位置信息】\n{text}" if text else ""


def _ability_lines(user_name: str, group: bool, actor_id: str = "") -> list[str]:
    """座位目前能用的指令：点歌、联网搜索、自拍 / 画画、许愿（第二批）；群里说悄悄话、私聊里去群里说（第一批）。"""
    from capabilities import is_capability_enabled, seat_ability_texts
    lines = seat_ability_texts(user_name, actor_id)
    if group and is_capability_enabled("private_whisper"):
        lines.append(
            f"[悄悄话：内容] — 当你想私下和{user_name}说悄悄话，不让别人听见时用。"
            f"内容会发到你和{user_name}的私聊窗口。不要在群聊正文里重复这段悄悄话。"
        )
    if not group and is_capability_enabled("group_post"):
        import group_post
        lines.append(group_post.ability_text(user_name))
    return lines


def proactive_line(actor_id: str) -> str:
    """主动陪伴开着时，座位每次回复都要给出 [NEXT_CHAT:x] / [NEXT_CHAT:NONE] 的决定。"""
    try:
        from proactive_companionship import proactive_ability_text
        return proactive_ability_text(actor_id)
    except Exception:
        return ""
