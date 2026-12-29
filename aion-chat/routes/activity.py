"""
设备活动日志 API：上报、查询日期列表、查询指定日期日志、查询最近 N 小时日志
"""

import json, time

from fastapi import APIRouter
from pydantic import BaseModel
from typing import Literal, Optional
import aiosqlite

from activity import (
    append_activity_log, read_activity_logs, read_recent_activity,
    get_available_dates, cleanup_old_activity_logs, KEEP_HOURS,
    resolve_app_name, pc_tracker, generate_activity_summary,
    is_activity_tracking_enabled, set_activity_tracking_enabled,
    pc_display_tracker, record_phone_context, record_notification,
    remove_notification_context, get_device_context_snapshot,
    get_device_context_for_prompt, is_device_usage_entry,
)
from ws import manager
from database import get_db
from config import load_worldbook
from actors import seat_names
from chatroom import load_chatroom_config
from location import load_location_status
from autonomy_state import wake_summary_timeline_title
from memory_compression import list_compression_events
from browsing_timeline import browsing_items, xhs_items, covered_idle_event
from family_events import (
    build_user_timeline_items,
    list_grouped_user_events,
    record_user_event,
)

router = APIRouter()

SEEKY_EVENT_PHRASES = {
    "feed": "投喂了",
    "clean": "清理了",
    "play": "玩耍了",
    "tease": "逗弄了",
    "scare": "吓唬了",
    "tap_glass": "拍打了玻璃",
    "threaten": "威胁了",
}


# ── 上报 ──────────────────────────────────────────

class ActivityReport(BaseModel):
    device: str             # "phone" | "pc"
    app: str                # 应用名 / 进程名
    title: Optional[str] = ""   # 窗口标题 / 额外描述
    timestamp: Optional[float] = None  # 客户端时间戳，不传则用服务端时间


class DeviceContextBody(BaseModel):
    data: dict


class NotificationRemoveBody(BaseModel):
    key: str
    observed_at: Optional[float] = None


class FamilyEventBody(BaseModel):
    kind: Literal["seeky_feed", "seeky_clean"]
    subject_name: str = ""


@router.post("/api/activity/report")
async def report_activity(report: ActivityReport):
    """接收设备活动上报"""
    # 解析 App 名称（包名 → 中文名）
    resolved = resolve_app_name(report.app, report.title or "")
    if resolved is None:
        # 需要过滤的系统应用（桌面、SystemUI 等）
        return {"ok": True, "filtered": True}

    now = time.time()
    ts = report.timestamp or now

    entry = {
        "timestamp": ts,
        "time": time.strftime("%H:%M:%S", time.localtime(ts)),
        "date": time.strftime("%Y-%m-%d", time.localtime(ts)),
        "device": report.device,
        "app": resolved,
        "title": report.title or "",
    }

    append_activity_log(entry)

    # 每次上报后顺带清理过期数据
    try:
        cleanup_old_activity_logs()
    except Exception:
        pass

    # 广播给前端
    await manager.broadcast({
        "type": "activity_log",
        "data": entry
    })

    return {"ok": True}


@router.post("/api/device-context/phone")
async def report_phone_context(body: DeviceContextBody):
    changes = record_phone_context(body.data)
    if changes:
        try:
            cleanup_old_activity_logs()
        except Exception:
            pass
        await manager.broadcast({
            "type": "device_context_changed",
            "data": {"changed": len(changes)},
        })
    return {"ok": True, "changed": len(changes)}


@router.post("/api/device-context/notification")
async def report_notification_context(body: DeviceContextBody):
    event = record_notification(body.data)
    if event:
        try:
            cleanup_old_activity_logs()
        except Exception:
            pass
        await manager.broadcast({
            "type": "device_context_changed",
            "data": {"notification": body.data.get("key", "")},
        })
    return {"ok": True, "accepted": bool(event)}


@router.post("/api/device-context/notification/remove")
async def remove_notification(body: NotificationRemoveBody):
    event = remove_notification_context(body.key, body.observed_at)
    if event:
        await manager.broadcast({
            "type": "device_context_changed",
            "data": {"notification_removed": body.key},
        })
    return {"ok": True, "removed": bool(event)}


@router.post("/api/family-events")
async def report_family_event(body: FamilyEventBody):
    recorded = await record_user_event(
        body.kind,
        metadata={"subject_name": body.subject_name.strip()[:80]},
    )
    if recorded:
        await manager.broadcast({"type": "family_event", "data": {"kind": body.kind}})
    return {"ok": True, "recorded": recorded}


class NotificationSettingsUpdate(BaseModel):
    enabled: bool
    blocked_apps: list[dict] = []


@router.get("/api/device-context/notification-settings")
async def read_notification_settings():
    from activity import device_context_store
    from device_context import notification_settings
    return {**notification_settings(), "recent_apps": device_context_store.recent_apps()}


@router.put("/api/device-context/notification-settings")
async def update_notification_settings(body: NotificationSettingsUpdate):
    from activity import device_context_store
    from device_context import save_notification_settings
    saved = save_notification_settings(enabled=body.enabled, blocked_apps=body.blocked_apps)
    return {**saved, "recent_apps": device_context_store.recent_apps()}


@router.get("/api/device-context/status")
async def device_context_status():
    snapshot = get_device_context_snapshot()
    snapshot["prompt"] = get_device_context_for_prompt()
    snapshot["activity_tracking_enabled"] = is_activity_tracking_enabled()
    return snapshot


# ── 查询 ──────────────────────────────────────────

@router.get("/api/activity/status")
async def activity_tracker_status():
    """PC 采集线程状态诊断"""
    return {
        "pc_tracker_running": pc_tracker._running,
        "thread_alive": pc_tracker._thread is not None and pc_tracker._thread.is_alive(),
        "last_title": pc_tracker._last_title,
        "has_event_loop": pc_tracker._event_loop is not None,
        "interval": pc_tracker.interval,
        "pc_display": pc_display_tracker.get_status(),
    }

def _resolve_entries(entries: list) -> list:
    """对历史条目做名称解析 + 过滤"""
    result = []
    for e in entries:
        if not is_device_usage_entry(e):
            continue
        resolved = resolve_app_name(e.get("app", ""), e.get("title", ""))
        if resolved is None:
            continue  # 过滤系统应用
        result.append({**e, "app": resolved})
    return result


def _json_list(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _clip(text: str, max_len: int = 180) -> str:
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    return text[:max_len].rstrip() + "..."


def _timeline_names() -> dict:
    wb = load_worldbook()
    try:
        cr = load_chatroom_config()
    except Exception:
        cr = {}
    return {
        "user": wb.get("user_name", "用户"),
        "assistant": wb.get("ai_name", "AI"),
        "aion": wb.get("ai_name", "AI"),
        "connor": cr.get("connor_name", "第二位AI"),
        "system": "系统",
        **seat_names(),  # 11-01：狗蛋在家庭动态 / 活动日志里还显示成 ai3（§100 漏了这一处）
    }


def _actor_name(actor: str, names: dict) -> str:
    return names.get(actor, actor or "未知")


def _timeline_item(ts: float, kind: str, actor: str, title: str, detail: str = "", source_id: str = "", attachments=None,
                   actor_id: str = "") -> dict:
    return {
        "timestamp": ts,
        "time": time.strftime("%H:%M", time.localtime(ts)),
        "kind": kind,
        "actor": actor,
        "actor_id": actor_id,  # aion / connor / ai3… / user；「AI 动态」页按它筛某一位
        "title": title,
        "detail": detail,
        "source_id": source_id,
        "attachments": attachments or [],
    }


def _idle_event_timeline_title(row, actor: str, shown_diary_ids: set[str], shown_moment_ids: set[str]) -> Optional[str]:
    action = str(row["action"] or "")
    result_type = str(row["result_type"] or "")
    result_id = str(row["result_id"] or "")
    try:
        meta = json.loads(row["metadata"] or "{}")
    except Exception:
        meta = {}

    if meta.get("autonomy_wake_internal") and action != "wake_summary":
        return None
    if action == "select":
        return None
    if action == "wake_summary":
        return wake_summary_timeline_title(row["title"], actor, meta)
    if action == "seeky_interaction":
        phrase = SEEKY_EVENT_PHRASES.get(str(meta.get("seeky_action") or ""))
        return f"{actor}对Seeky{phrase}" if phrase else row["title"]
    if action == "home_dynamics_result":
        return None
    if action in ("billiards_invite", "billiards_result"):
        return row["title"]
    if action.endswith("_result") and result_type == "message":
        return None
    if action == "memory_browse_result":
        if result_type == "diary" and result_id in shown_diary_ids:
            return None
        if result_type == "moment" and result_id in shown_moment_ids:
            return None
        if result_type not in ("diary", "moment"):
            return None
    if action not in (
        "home_dynamics",
        "hub_handoff_saved",
        "memory_browse",
        "memory_browse_result",
        "private_chat",
        "seeky_interaction",
        "role_chat",
        "cam_check",
        "web_roam",
        "xhs_roam",
        "friend_visit_completed",
        "friend_visit_interrupted",
        "wish_pool",
        "error",
    ):
        return None
    return row["title"]


def _timeline_actor_filter(column: str, who: str, default: str = "") -> tuple[str, tuple]:
    """who=""：全家（老页面）；"ai"：除了小猫和系统的；其他：只要这一位。先在库里筛再截断（Codex §111 M1）。"""
    expr = f"COALESCE({column}, '{default}')" if default else f"COALESCE({column}, '')"
    if not who:
        return "", ()
    if who == "ai":
        return f" AND {expr} NOT IN ('user', 'system', '')", ()
    return f" AND {expr} = ?", (who,)


def _timeline_wanted(actor_id: str, who: str) -> bool:
    if not who:
        return True
    if who == "ai":
        return actor_id not in ("user", "system", "")
    return actor_id == who


def _timeline_key(item: dict) -> tuple:
    """时间线的全序：时间、类别、编号（都从大到小排）。翻页游标就是上一页最后一条的这个键。"""
    return float(item.get("timestamp") or 0), str(item.get("kind") or ""), str(item.get("source_id") or "")


def _timeline_cursor_clause(kind: str, cursor: tuple | None, ts_col: str = "created_at", id_col: str = "id") -> tuple[str, tuple]:
    """只取排在游标后面的行。同一时刻的按「类别、编号」接着往后排，不会卡在同一页（Codex §114 R1）。"""
    if cursor is None:
        return "", ()
    ts, cursor_kind, cursor_id = cursor
    if kind < cursor_kind:
        return f" AND {ts_col} <= ?", (ts,)
    if kind > cursor_kind:
        return f" AND {ts_col} < ?", (ts,)
    return f" AND ({ts_col} < ? OR ({ts_col} = ? AND CAST({id_col} AS TEXT) < ?))", (ts, ts, cursor_id)


@router.get("/api/timeline")
async def get_timeline(hours: int = 24, limit: int = 300, who: str = "", before: Optional[float] = None,
                       before_kind: str = "", before_id: str = ""):
    hours = max(1, min(hours, 24 * 30))
    limit = max(1, min(limit, 1000))
    who = (who or "").strip()[:40]
    cutoff = time.time() - hours * 3600
    # 往前翻：游标 = 上一页最后一条的（时间、类别、编号）；没给类别时按「这一刻的都还要」处理
    cursor = (float(before), str(before_kind or "￿")[:40], str(before_id or "")[:120]) if before is not None else None
    fetch_limit = limit + 1  # 每类多取一条：这样才知道后面还有没有，「再往前看」才会出现
    names = _timeline_names()
    user_name = _actor_name("user", names)
    items = []
    shown_moment_ids: set[str] = set()
    shown_diary_ids: set[str] = set()

    async def fetch(db, sql_head: str, kind: str, actor_filter: tuple, batch: int, after: tuple | None):
        clause, params = _timeline_cursor_clause(kind, after)
        cur = await db.execute(
            sql_head + " WHERE created_at >= ?" + clause + actor_filter[0]
            + " ORDER BY created_at DESC, CAST(id AS TEXT) DESC LIMIT ?",
            (cutoff, *params, *actor_filter[1], batch),
        )
        return await cur.fetchall()

    async with get_db() as db:
        db.row_factory = aiosqlite.Row

        for r in await fetch(db, "SELECT id, author, content, attachments, created_at FROM moments", "moment",
                             _timeline_actor_filter("author", who), fetch_limit, cursor):
            actor = _actor_name(r["author"], names)
            atts = _json_list(r["attachments"])
            shown_moment_ids.add(str(r["id"]))
            title = f"{actor} 发布了朋友圈"
            if atts:
                title += f"（{len(atts)}张图）"
            items.append(_timeline_item(r["created_at"], "moment", actor, title, _clip(r["content"]), r["id"], atts,
                                        actor_id=r["author"] or ""))

        for r in await fetch(db, "SELECT id, author, title, content, created_at FROM diary_entries", "diary",
                             _timeline_actor_filter("author", who), fetch_limit, cursor):
            actor = _actor_name(r["author"], names)
            shown_diary_ids.add(str(r["id"]))
            detail = r["title"] or _clip(r["content"])
            items.append(_timeline_item(r["created_at"], "diary", actor, f"{actor} 发布了日记", _clip(detail), r["id"],
                                        actor_id=r["author"] or ""))

        for r in await fetch(db, "SELECT id, image_path, message, created_at, sender FROM gifts", "gift",
                             _timeline_actor_filter("sender", who, default="aion"), fetch_limit, cursor):
            actor = _actor_name(r["sender"] or "aion", names)
            image_path = (r["image_path"] or "").strip()
            atts = [image_path if image_path.startswith("/uploads/") else f"/uploads/{image_path}"] if image_path else []
            items.append(_timeline_item(
                r["created_at"], "gift", actor,
                f"{actor} 给 {user_name} 送了礼物",
                _clip(r["message"]), r["id"], atts, actor_id=r["sender"] or "aion",
            ))

        # Independent manual and automatic visits have existing receipts.
        # Read them without creating browsing tables, changing counters or invoking models.
        from config import DB_PATH, DATA_DIR
        from browsing_room import Store
        history = getattr(Store(DB_PATH), "share_history", None)
        browser_rows, browse_tables = await browsing_items(
            db, cutoff=cutoff, limit=fetch_limit, who=who, cursor=cursor, share_history=history)
        xhs_rows, xhs_index = await xhs_items(
            DATA_DIR / "xhs_lite_runs.jsonl", cutoff=cutoff, limit=fetch_limit, who=who, cursor=cursor)
        for entry in browser_rows + xhs_rows:
            actor = _actor_name(entry["actor_id"], names)
            item = _timeline_item(entry["timestamp"], entry["kind"], actor,
                                  actor + entry["title_tail"], entry["detail"], entry["source_id"],
                                  actor_id=entry["actor_id"])
            item["sources"] = entry["sources"]
            items.append(item)

        # 自主活动里有不少不上时间线的（内部步骤、已经单独显示的日记 / 朋友圈），
        # 跳过的不算数：一批批往前读，直到凑够 limit+1 条能显示的或读完（最多 10 批）
        idle_shown = 0
        idle_after = cursor
        idle_frontier = None  # 预算用完还没读完时，扫到的最后一行；比它旧的这一页都不给，下一页从这里接着读
        for batch_no in range(10):
            rows = await fetch(db, "SELECT id, actor, action, title, detail, target_type, target_id, result_type, "
                               "result_id, metadata, created_at FROM idle_events", "idle_event",
                               _timeline_actor_filter("actor", who), fetch_limit * 2, idle_after)
            for r in rows:
                actor = _actor_name(r["actor"], names)
                title = _idle_event_timeline_title(r, actor, shown_diary_ids, shown_moment_ids)
                if not title:
                    continue
                try:
                    meta = json.loads(r["metadata"] or "{}")
                except (ValueError, TypeError):
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                if await covered_idle_event(db, r, meta, browse_tables, xhs_index):
                    continue
                album_photos = meta.get("album_photos", []) if meta.get("selected_action") == "album_browse" else []
                photo_urls = [p["url"] for p in album_photos[:2]
                              if isinstance(p, dict) and str(p.get("url", "")).startswith("/uploads/album/")]
                items.append(_timeline_item(
                    r["created_at"], "idle_event", actor,
                    title, r["detail"] if meta.get("selected_action") == "album_browse" else _clip(r["detail"]), r["id"], photo_urls,
                    actor_id=r["actor"] or "",
                ))
                idle_shown += 1
            if idle_shown >= fetch_limit or len(rows) < fetch_limit * 2:
                break
            idle_after = (float(rows[-1]["created_at"]), "idle_event", str(rows[-1]["id"]))
            if batch_no == 9:  # 10 批都满了还没凑够：不能当成「到底」（Codex §115 R1）
                idle_frontier = idle_after

    if not who:  # 小猫自己的事件只在全家视图里
        user_groups = await list_grouped_user_events(since=cutoff, limit=limit)
        items.extend({**item, "actor_id": "user"} for item in build_user_timeline_items(user_groups, user_name))
    # 记忆整理：只有小克（main）和 Lucien（chatroom）有；同样先筛人、按游标、多取一条（Codex §114 R2）
    compression_target = {"aion": "main", "connor": "chatroom"}.get(who)
    if not who or who == "ai" or compression_target:
        events = await list_compression_events(since=cutoff, limit=fetch_limit, target=compression_target,
                                               cursor=_compression_cursor(cursor))
        items.extend({**event, "actor_id": event.get("actor_id") or event.get("author") or ""} for event in events)

    status = load_location_status()
    changed_at = float(status.get("state_changed_at") or 0)
    if not who and changed_at >= cutoff:
        state = status.get("state", "unknown")
        state_label = {"at_home": "在家", "outside": "外出", "unknown": "未知"}.get(state, state)
        detail_parts = []
        if status.get("address"):
            detail_parts.append(status.get("address"))
        dist = status.get("distance_from_home")
        if isinstance(dist, (int, float)) and dist >= 0 and state == "outside":
            detail_parts.append(f"距家约 {int(dist)} 米")
        items.append(_timeline_item(
            changed_at, "location", user_name,
            f"{user_name} 的位置状态变为{state_label}",
            "；".join(detail_parts), actor_id="user",
        ))

    items = [item for item in items
             if _timeline_wanted(item.get("actor_id", ""), who) and (cursor is None or _timeline_key(item) < cursor)
             and (idle_frontier is None or _timeline_key(item) > idle_frontier)]
    items.sort(key=_timeline_key, reverse=True)
    page = items[:limit]
    next_cursor = None
    if len(items) > limit and page:
        ts, kind, source_id = _timeline_key(page[-1])
        next_cursor = {"before": ts, "kind": kind, "id": source_id}
    elif idle_frontier is not None:
        # 这一页可能不满甚至是空的，但后面还没读完：从扫到的地方接着读
        ts, kind, source_id = idle_frontier
        next_cursor = {"before": ts, "kind": kind, "id": source_id}
    return {"items": page, "hours": hours, "total": len(items), "next_cursor": next_cursor,
            "next_before": next_cursor["before"] if next_cursor else None}


def _compression_cursor(cursor: tuple | None) -> tuple | None:
    """把时间线游标换成记忆整理表自己的（completed_at, id）条件。"""
    if cursor is None:
        return None
    ts, kind, source_id = cursor
    if "memory_compression" < kind:
        return (ts, None)  # 这一刻的都还要
    if "memory_compression" > kind:
        return (ts, "")  # 这一刻的都不要
    return (ts, source_id)


@router.get("/api/activity/dates")
async def list_activity_dates():
    """返回所有有日志的日期"""
    return {"dates": get_available_dates()}


@router.get("/api/activity/logs/{date_str}")
async def get_activity_logs(date_str: str):
    """返回指定日期的活动日志"""
    entries = read_activity_logs(date_str)
    return {"entries": _resolve_entries(entries), "date": date_str}


@router.post("/api/activity/clear")
async def clear_all_activity_logs():
    """清除所有活动日志"""
    from activity import ACTIVITY_LOGS_DIR
    count = 0
    for f in ACTIVITY_LOGS_DIR.glob("*.jsonl"):
        f.unlink(missing_ok=True)
        count += 1
    return {"ok": True, "deleted": count}


@router.get("/api/activity/recent")
async def get_recent_activity(hours: int = KEEP_HOURS):
    """返回最近 N 小时的活动日志"""
    entries = read_recent_activity(hours)
    return {"entries": _resolve_entries(entries), "hours": hours}


@router.get("/api/activity/summary")
async def get_activity_summary(hours: int = KEEP_HOURS):
    """返回最近 N 小时的 10 分钟窗口活动摘要"""
    summaries = generate_activity_summary(hours)
    return {"summaries": summaries, "hours": hours}


# ── 活动追踪总开关 ──────────────────────────────────

@router.get("/api/activity/config")
async def get_activity_config():
    """获取活动追踪配置"""
    return {"activity_tracking_enabled": is_activity_tracking_enabled()}


class ActivityConfigUpdate(BaseModel):
    activity_tracking_enabled: bool


@router.put("/api/activity/config")
async def update_activity_config(body: ActivityConfigUpdate):
    """更新活动追踪配置"""
    set_activity_tracking_enabled(body.activity_tracking_enabled)
    await manager.broadcast({
        "type": "activity_config_changed",
        "data": {"activity_tracking_enabled": body.activity_tracking_enabled}
    })
    return {"ok": True, "activity_tracking_enabled": body.activity_tracking_enabled}
