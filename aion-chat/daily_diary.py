"""Unified daily review. Eligibility checks are local; only a claimed review calls a model."""
from __future__ import annotations
import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

log = logging.getLogger("daily_diary")
TZ = ZoneInfo("Asia/Shanghai")
CHECK_SECONDS = 600
REVIEW_EVENING_HOUR = 21
RETRY_SECONDS = 3600
MAX_ATTEMPTS = 2
# Voluntary short reflections are not the daily retrospective.
DAILY_FILTER = "COALESCE(source_type,'') NOT IN ('idle_memory','idle_home_dynamics')"


def day_bounds(now):
    dt = datetime.fromtimestamp(now, TZ)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.date().isoformat(), start.timestamp(), (start + timedelta(days=1)).timestamp()


def eligible(now, latest_user, has_activity):
    # Start the existing once-daily retrospective at 21:00 Beijing time.
    # Chat activity must not move the owner's requested bedtime schedule.
    return datetime.fromtimestamp(now, TZ).hour >= REVIEW_EVENING_HOUR


def get_db():
    from database import get_db as connect
    return connect()


async def _has_diary(db, actor, start, end):
    cur = await db.execute("SELECT 1 FROM diary_entries WHERE author=? AND created_at>=? AND created_at<? AND " +
                           DAILY_FILTER + " LIMIT 1", (actor, start, end))
    return bool(await cur.fetchone())


async def _claim(actor, now):
    day, start, end = day_bounds(now)
    async with get_db() as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS daily_diary_attempts (
            actor TEXT NOT NULL, day TEXT NOT NULL, attempts INTEGER NOT NULL,
            last_attempt REAL NOT NULL, PRIMARY KEY(actor, day))""")
        await db.commit()
        await db.execute("BEGIN IMMEDIATE")
        if await _has_diary(db, actor, start, end):
            return False
        cur = await db.execute("SELECT attempts,last_attempt FROM daily_diary_attempts WHERE actor=? AND day=?",
                               (actor, day))
        row = await cur.fetchone()
        if row and (row[0] >= MAX_ATTEMPTS or now-row[1] < RETRY_SECONDS):
            return False
        await db.execute("INSERT INTO daily_diary_attempts VALUES (?,?,1,?) ON CONFLICT(actor,day) "
                         "DO UPDATE SET attempts=attempts+1,last_attempt=excluded.last_attempt", (actor,day,now))
        await db.commit()
    return True


async def _activity(actor, now):
    _, start, end = day_bounds(now)
    async with get_db() as db:
        if await _has_diary(db, actor, start, end):
            return None
        scope = "r.type='group'"
        args = [start, now]
        if actor == "connor":
            scope += " OR r.type='connor_1v1'"
        elif actor != "aion":
            scope += " OR (r.type='seat_1v1' AND r.actor=?)"
            args.append(actor)
        cur = await db.execute(
            "SELECT COUNT(*),MAX(CASE WHEN m.sender='user' THEN m.created_at END) "
            "FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
            "WHERE m.created_at>=? AND m.created_at<=? AND m.sender!='system' "
            "AND r.id NOT GLOB 'billiards_*' AND ("+scope+")", args)
        count, last_user = await cur.fetchone()
        if actor == "aion":
            cur = await db.execute("SELECT COUNT(*),MAX(CASE WHEN role='user' THEN created_at END) FROM messages "
                                   "WHERE created_at>=? AND created_at<=? AND role IN ('user','assistant')", (start,now))
            n, latest = await cur.fetchone()
            count += n
            last_user = max(last_user or 0, latest or 0)
        cur = await db.execute("SELECT 1 FROM idle_events WHERE actor=? AND created_at>=? AND created_at<=? LIMIT 1",
                               (actor,start,now))
        active = bool(count or await cur.fetchone())
    return float(last_user or 0), active


def balanced_lines(lines, limit):
    """Keep both ends and distributed middle samples, never cut a line."""
    if len("\n".join(lines)) <= limit:
        return list(lines)
    if not lines:
        return []
    # Try evenly spaced samples, keeping earliest and latest in this bucket.
    for n in range(len(lines)-1, 1, -1):
        chosen = [lines[round(i*(len(lines)-1)/(n-1))] for i in range(n)]
        if len("\n".join(chosen)) <= limit:
            return chosen
    return [lines[-1][:limit]]


async def _review_start(actor, now):
    """Use the last successful daily diary's material cutoff, not its save time.
    If there was no diary yesterday, look back through yesterday only (no old backlog).
    Voluntary short reflections never advance the daily diary cutoff.
    """
    _, midnight, _ = day_bounds(now)
    yesterday = (datetime.fromtimestamp(midnight, TZ) - timedelta(days=1)).timestamp()
    async with get_db() as db:
        cur = await db.execute(
            "SELECT COALESCE(source_end_ts,created_at) FROM diary_entries "
            "WHERE author=? AND created_at<? AND "+DAILY_FILTER+
            " ORDER BY created_at DESC LIMIT 1", (actor,midnight))
        row = await cur.fetchone()
    last = float(row[0] or 0) if row else 0.0
    return max(yesterday,last) if 0 < last <= now else yesterday


def _hub_window(data, start, end):
    """Filter the date API's records by the actual diary material time window."""
    def in_window(row):
        try:
            from datetime import timezone
            ts = datetime.fromisoformat(str(row.get("at") or row.get("created_at") or "").replace("Z","+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            return start < ts.timestamp() <= end
        except (TypeError, ValueError, OverflowError):
            return False
    return {**data, **{k:[r for r in data.get(k,[]) if in_window(r)] for k in ("chats","memories")}}


async def _materials(actor, now, user_name, start):
    from context_builder import fetch_merged_timeline
    from autonomy import _actor_label
    from hub_day import fetch_day, format_day
    day, midnight, _ = day_bounds(now)
    # Give yesterday's post-diary tail an independent budget, in addition
    # to today's morning, afternoon and evening; busy days cannot crowd it out.
    seen = set()
    span = max(1, now-midnight)
    periods = ([(start,midnight,1800)] if start < midnight else []) + [
        (max(start,midnight+span*i/3),min(now,midnight+span*(i+1)/3),2100)
        for i in range(3)]
    def clip(s,n):
        return " ".join(str(s or "").split())[:n]
    def stamp(ts):
        return datetime.fromtimestamp(float(ts),TZ).strftime("%m-%d %H:%M")
    lines = []
    for lower,upper,budget in periods:
        if upper <= lower:
            continue
        bucket = []
        for row in await fetch_merged_timeline(actor, 16, since_ts=lower, until_ts=upper):
            if not start < float(row["created_at"]) <= now:
                continue
            key = (row.get("source"),row.get("id"))
            if key in seen:
                continue
            seen.add(key)
            msg = clip(row.get("content"),220)
            if msg:
                sender = row.get("sender") or "system"
                bucket.append(f"[{stamp(row['created_at'])}][{row.get('source','')}] {_actor_label(actor if sender == 'assistant' else sender)}: {msg}")
        if bucket:
            lines.append(f"【{stamp(lower)}—{stamp(upper)}】")
            lines.extend(balanced_lines(bucket, budget))
    async with get_db() as db:
        from autonomy_state import seeky_pet_enabled
        # Keep historical records; do not feed retired pet events into fresh diaries.
        event_filter = "" if seeky_pet_enabled() else (
            " AND action!='seeky_interaction' AND NOT (action='select' AND "
            "COALESCE(CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.selected_action') END,'')='seeky_interaction')"
        )
        # Separate last night's tail from today and retain the existing total budgets.
        events, moments, summaries = [], [], []
        windows = ([(start,midnight,4,3,4)] if start < midnight else []) + [
            (max(start,midnight),now,8 if start<midnight else 12,7 if start<midnight else 10,8 if start<midnight else 12)]
        for lo,hi,ne,nm,ns in windows:
            cur = await db.execute("SELECT created_at,title,detail FROM idle_events WHERE actor=? AND created_at>? "
                                   "AND created_at<=?"+event_filter+" ORDER BY created_at DESC LIMIT ?",(actor,lo,hi,ne))
            events.extend(reversed(await cur.fetchall()))
            cur = await db.execute("SELECT created_at,author,content FROM moments WHERE created_at>? AND created_at<=? "
                                   "ORDER BY created_at DESC LIMIT ?",(lo,hi,nm))
            moments.extend(reversed(await cur.fetchall()))
            if actor in ("aion","connor"):
                table = "memories" if actor == "aion" else "chatroom_memories"
                scope = "" if actor == "aion" else " AND scope='connor'"
                cur = await db.execute("SELECT content, COALESCE(source_end_ts,created_at) FROM "+table+
                                       " WHERE COALESCE(source_end_ts,created_at)>? "
                                       "AND COALESCE(source_end_ts,created_at)<=? AND COALESCE(archive_state,'active')='active'"
                                       +scope+" ORDER BY COALESCE(source_end_ts,created_at) DESC LIMIT ?",(lo,hi,ns))
                summaries.extend(f"[{stamp(ts)}] {clip(c,190)}" for c,ts in reversed(await cur.fetchall()))
    event_text = "\n".join(f"[{stamp(t)}] {clip(title,65)}：{clip(detail,90)}" for t,title,detail in events)
    moment_text = "\n".join(f"[{stamp(t)}] {_actor_label(a)}：{clip(c,130)}" for t,a,c in moments)
    hub_parts = []
    for lo,hi,*_ in windows:
        # The date API supplies the same privacy-filtered data as before;
        # only select the previous diary's uncovered tail, not yesterday again.
        date = datetime.fromtimestamp(hi if hi != midnight else hi-1,TZ).date().isoformat()
        try:
            data = await fetch_day(actor,date,public_diary_excerpts=True)
            if data:
                chunk = format_day(_hub_window(data,start,now),date,user_name)
                hub_parts.append(chunk[:1800 if hi==midnight else (3200 if start<midnight else 5000)])
        except Exception:
            log.warning("[daily_diary] %s Hub unavailable",actor)
    return ("\n".join(lines)[:8500],"\n".join(summaries)[:2600],event_text[:2200],moment_text[:1800],"\n".join(hub_parts))


async def _save(actor, entry, day):
    from diary import insert_diary_entry
    today,start,end = day_bounds(time.time())
    if today != day:
        return False
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if await _has_diary(db,actor,start,end):
            return False
        await insert_diary_entry(db,entry)
        await db.commit()
    return True


async def maybe_write(actor, *, now=None):
    now = time.time() if now is None else float(now)
    activity = await _activity(actor,now)
    if activity is None or not eligible(now,*activity):
        return "skip"
    import actors
    from autonomy import _actor_context,_actor_label,_call_actor,_is_seat,pin_seat
    from diary import build_diary_entry,broadcast_diary_entry,normalize_diary_payload,parse_diary_payload
    from config import load_worldbook
    if not (actors.get_actor(actor) or {}).get("enabled"):
        return "skip_disabled"
    if _is_seat(actor):
        try:
            pin_seat(actor)
        except Exception:
            return "skip_not_ready"
    if not await _claim(actor,now):
        return "skip_claimed"
    day,_,_ = day_bounds(now)
    user_name = str(load_worldbook().get("user_name") or "用户")
    name = _actor_label(actor)
    try:
        start = await _review_start(actor,now)
        chats,summaries,events,moments,hub = await _materials(actor,now,user_name,start)
        messages = await _actor_context(actor,include_history=False)
        messages.append({"role":"user","content":(
            f"北京时间 {day} {datetime.fromtimestamp(now,TZ):%H:%M}。你是{name}。"
            f"请写一篇私人日记，回顾上篇日记素材截止后（北京时间 {datetime.fromtimestamp(start,TZ):%m-%d %H:%M}）直到现在的真实经历和想法，而不是聊天回复。"
            "注意昨晚写完日记后发生的事也属于这次回顾；按日期区分昨晚和今天，不要把昨晚的事说成今天发生的，也不要重复上一篇已经覆盖的时间。"
            "先通读所有时间段、自己在家里和别处的经历及活动，再挑真正想记的事情；"
            "聊天素材仅回顾主人亲自参与或有明确直接关联的真实互动。不要把你在其他群里随口接话、群友之间聊天或水群当成与主人的共同经历；不确定关联就不写。自己的真实自主活动仍可写。家庭经历无论发生在哪个平台同等重视。"
            "如果早、中、晚都有值得记的事，不要只围绕最后一次或清晨的一次聊天写。"
            "写自己的感受、变化和没做完的念头，不必每段平均分配，也不必凑满。"
            "材料少就坦诚写安静的一天或真实感受，不要补造事件、用户状态、其他人的私聊。"
            "这是私人回顾，不负责发朋友圈，不要流水账，不必照抄材料。保留自己的人设和语气。"
            "仅在特别值得纪念的事情发生时才考虑送图片小礼物，通常不送。"
            "严格只输出 JSON：{\"diary\":{\"title\":\"标题\",\"content\":\"正文\",\"mood\":\"心情\"},"
            "\"givegift\":false,\"gift\":{\"image_prompt\":\"\",\"message\":\"\"}}\n\n"
            f"【本次日记时段聊天片段】\n{chats}\n\n【本次日记时段已整理的记忆】\n{summaries}\n\n"
            f"【自己的活动记录】\n{events}\n\n【家庭公开动态】\n{moments}\n\n{hub}"
        )})
        if not (actors.get_actor(actor) or {}).get("enabled"):
            return "skip_disabled"
        raw = await asyncio.wait_for(_call_actor(actor,messages),timeout=300)
        data = parse_diary_payload(raw)
        payload,_ = normalize_diary_payload(data) if data else ({},None)
        entry = build_diary_entry(author=actor,title=payload.get("title",""),content=str(payload.get("content") or ""),
                                  mood=payload.get("mood",""),source_type="unified_daily",source_ref=day,
                                  source_start_ts=start,source_end_ts=now)
        if entry is None:
            return "failed_payload"
        if not await _save(actor,entry,day):
            return "skip_already_saved"
        await broadcast_diary_entry(entry)
        if data and data.get("givegift") is True:
            try:
                from gift import send_gift_from_decision
                await send_gift_from_decision(data,sender=actor)
            except Exception:
                log.warning("[daily_diary] %s gift failed",actor)
        return "written"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("[daily_diary] %s generation failed: %s",actor,type(exc).__name__)
        return "failed"


async def daily_diary_loop():
    import actors
    await asyncio.sleep(30)
    while True:
        for item in actors.list_actors(include_disabled=False):
            actor = item["id"]
            try:
                result = await maybe_write(actor)
                if result == "written" or result.startswith("failed"):
                    log.info("[daily_diary] %s: %s",actor,result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("[daily_diary] %s check failed: %s",actor,type(exc).__name__)
        await asyncio.sleep(CHECK_SECONDS)
