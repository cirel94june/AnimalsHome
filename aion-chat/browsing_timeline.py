"""Read-only projections for existing browsing-room and Xiaohongshu receipts.

Do not initialize tables, regenerate material, or infer that a failed/draft
action succeeded. All URLs exposed here point to existing owner-family pages.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
import heapq
import json
import math
from pathlib import Path
import re

ANIMALS = ("aion", "connor", "ai3", "ai4", "ai5", "ai6")
READ_KIND = "browser_read"
FAVORITE_KIND = "browser_saved"
SHELF_KIND = "browser_shared"
GROUP_KIND = "browser_sent"
XHS_KIND = "xhs_read"


def _text(value, limit=600):
    return value.strip()[:limit] if isinstance(value, str) else ""


def _stamp(value):
    try:
        ts = float(value)
        return ts if math.isfinite(ts) and ts > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _actor_ok(actor, who):
    return actor in ANIMALS and (not who or who == "ai" or actor == who)


def _actor_where(column, who):
    marks = ",".join("?" for _ in ANIMALS)
    if who and who != "ai":
        return f" AND {column} IN ({marks}) AND {column}=?", (*ANIMALS, who)
    return f" AND {column} IN ({marks})", ANIMALS


def _key(item):
    return item["timestamp"], item["kind"], item["source_id"]


def _after(kind, cursor, ts, ident):
    if cursor is None:
        return "", ()
    ct, ck, ci = cursor
    if kind < ck:
        return f" AND {ts} <= ?", (ct,)
    if kind > ck:
        return f" AND {ts} < ?", (ct,)
    return f" AND ({ts} < ? OR ({ts} = ? AND {ident} < ?))", (ct, ct, ci)


def _source(mid):
    if isinstance(mid, str) and re.fullmatch(r"[0-9a-f]{32}", mid):
        return [{"title": "在浏览室打开这份材料", "url": "/browsing-room?material=" + mid}]
    return []


def _item(row, kind, phrase, *, note="", sources=None):
    ts = _stamp(row.get("created_at"))
    if ts is None:
        return None
    title = _text(row.get("title"), 160) or "未命名材料"
    detail = "材料：" + title
    if note:
        detail += "\n" + note
    return {"timestamp":ts, "kind":kind, "actor_id":row["actor"],
            "source_id":str(row["id"]), "title_tail":phrase + "《" + title + "》",
            "detail":detail, "sources":sources if sources is not None else _source(row.get("material_id"))}


async def _tables(db):
    return {row[0] for row in await (await db.execute("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}


async def _query(db, select, kind, ts, ident, actor_col, cutoff, limit, who, cursor):
    after, ap = _after(kind, cursor, ts, ident)
    actors, wp = _actor_where(actor_col, who)
    cur = await db.execute(
        select + f" AND {ts} >= ?" + after + actors
        + f" ORDER BY {ts} DESC, {ident} DESC LIMIT ?",
        (cutoff, *ap, *wp, limit),
    )
    return [dict(row) for row in await cur.fetchall()]


async def browsing_items(db, *, cutoff, limit, who="", cursor=None, share_history=None):
    """Select only successful, named read/save/share receipts with stable global cursors."""
    if who and who != "ai" and who not in ANIMALS:
        return [], set()
    tables = await _tables(db)
    if "browsing_materials" not in tables:
        return [], tables
    out = []
    if "browsing_events" in tables:
        rows = await _query(db, """SELECT CAST(e.id AS TEXT) AS id,e.actor,e.created_at,
            m.id AS material_id,m.title FROM browsing_events e JOIN browsing_materials m
            ON m.id=CASE WHEN json_valid(e.detail) THEN json_extract(e.detail,'$.material_id') END
            WHERE e.kind='read' AND e.status IN ('success','cached') AND m.status='success'""",
            READ_KIND, "e.created_at", "CAST(e.id AS TEXT)", "e.actor", cutoff, limit, who, cursor)
        out.extend(_item(row, READ_KIND, "在浏览室读了") for row in rows)
    if "browsing_favorites" in tables:
        rows = await _query(db, """SELECT f.actor||':'||f.material_id AS id,f.actor,
            f.saved_at AS created_at,f.material_id,m.title,f.reflection
            FROM browsing_favorites f JOIN browsing_materials m ON m.id=f.material_id
            WHERE m.status='success'""", FAVORITE_KIND, "f.saved_at", "f.actor||':'||f.material_id",
            "f.actor", cutoff, limit, who, cursor)
        # Favorites can also be saved to a member's shelf by the owner. Their
        # existing schema doesn't distinguish that, so don't claim who clicked.
        out.extend(_item(row, FAVORITE_KIND, "的浏览室收藏柜里有", note=(
            "收藏感想：" + _text(row.get("reflection"), 2000) if _text(row.get("reflection")) else "")) for row in rows)
    if "browsing_shares" in tables:
        rows = await _query(db, """SELECT s.id,s.actor,s.created_at,s.material_id,m.title,s.note
            FROM browsing_shares s JOIN browsing_materials m ON m.id=s.material_id
            WHERE m.status='success'""", SHELF_KIND, "s.created_at", "CAST(s.id AS TEXT)",
            "s.actor", cutoff, limit, who, cursor)
        out.extend(_item(row, SHELF_KIND, "放入了共读书架", note=(
            "共读留言：" + _text(row.get("note"), 2000) if _text(row.get("note")) else "")) for row in rows)
    if share_history is not None and {"browsing_shares","chatroom_messages","chatroom_rooms"} <= tables:
        # The archive helper only returns actual persisted deterministic group
        # deliveries. This avoids searching arbitrary conversation messages.
        before = None
        if cursor:
            ct, ck, ci = cursor
            before = (ct, "\uffff" if GROUP_KIND < ck else "" if GROUP_KIND > ck else ci)
        offset = 0
        added = 0
        while added < limit:
            payload = await share_history(since=cutoff, limit=min(300, limit-added), offset=offset,
                                          actor=who if who and who != "ai" else None,
                                          before=before, source="group")
            for row in payload["items"]:
                if row.get("source") != "group" or not _actor_ok(row.get("actor"), who):
                    continue
                item = _item(row, GROUP_KIND, "在家庭群分享了", note=(
                    "分享感言：" + _text(row.get("note"), 2000) if _text(row.get("note")) else ""))
                if item is not None and (cursor is None or _key(item) < cursor):
                    out.append(item)
                    added += 1
            next_offset = payload.get("next_offset")
            if next_offset is None or next_offset <= offset:
                break
            offset = next_offset
    return [item for item in out if item is not None], tables


def read_xhs_items(path, *, cutoff, limit, who="", cursor=None):
    """Actual completed read receipts only; don't project failed/drafted visits.

    Scan the existing append-only log, retaining only the relevant page and a
    compact actor/time/note index for de-duplicating legacy wake summaries.
    """
    if who and who != "ai" and who not in ANIMALS:
        return [], {}
    index = defaultdict(list)
    def rows():
        try:
            f = Path(path).open("r", encoding="utf-8", errors="replace")
        except OSError:
            return
        with f:
            for pos, line in enumerate(f, 1):
                try:
                    entry = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(entry, dict) or entry.get("status") != "browsed":
                    continue
                actor = entry.get("actor")
                ts = _stamp(entry.get("created_at"))
                note = entry.get("note")
                if (not _actor_ok(actor, who) or ts is None or ts < cutoff - 60
                        or not isinstance(note, dict)):
                    continue
                note_id = _text(note.get("note_id"), 128)
                title = _text(note.get("title"), 160)
                if not note_id or not title:
                    continue
                index[actor].append((ts, note_id, entry.get("manual") is not False))
                if ts < cutoff:
                    continue
                item = _item({"id":str(pos), "created_at":ts, "actor":actor, "title":title},
                    XHS_KIND, "在小红书阅读了", note=(
                        "感想：" + _text(entry.get("thoughts")) if _text(entry.get("thoughts")) else ""),
                    sources=[{"title":"查看小红书浏览记录","url":"/xhs-lite-logs"}])
                if item is not None and (cursor is None or _key(item) < cursor):
                    yield item
    return heapq.nlargest(limit, rows(), key=_key), dict(index)


async def xhs_items(path, **kwargs):
    return await asyncio.to_thread(read_xhs_items, path, **kwargs)


async def covered_idle_event(db, row, metadata, tables, xhs_index):
    """Hide a generic successful roam summary only when precise receipts cover it.

    A failed, skipped, no-read or unrelated wake is not a duplicate.
    """
    action = str(row["action"] or "")
    actor = str(row["actor"] or "")
    ts = _stamp(row["created_at"])
    if ts is None or actor not in ANIMALS:
        return False
    kind = metadata.get("selected_action") if action == "wake_summary" else action
    if kind == "web_roam" and action == "wake_summary":
        if metadata.get("outcome") in {"failed", "interrupted", "tool_failed", "no_direction"}:
            return False
        if not {"browsing_sessions","browsing_events","browsing_materials"} <= tables:
            return False
        # Browsing session finishes immediately before the outer wake closeout.
        # Actor lock prevents parallel manual visits. Require a real read.
        cur = await db.execute("""SELECT 1 FROM browsing_sessions s
            JOIN browsing_events e ON e.session_id=s.id AND e.actor=s.actor
            JOIN browsing_materials m ON m.id=CASE WHEN json_valid(e.detail) THEN json_extract(e.detail,'$.material_id') END
            WHERE s.actor=? AND s.ended_at BETWEEN ? AND ? AND e.kind='read'
            AND e.status IN ('success','cached') AND m.status='success' LIMIT 1""",
            (actor, ts-30, ts))
        return await cur.fetchone() is not None
    if kind != "xhs_roam" or action not in {"xhs_roam","wake_summary"}:
        return False
    matches = [(read_at,note_id) for read_at,note_id,manual in xhs_index.get(actor, ())
               if not manual and 0 <= ts-read_at <= 60]
    if action == "xhs_roam":
        return metadata.get("status") == "browsed" and any(note_id == str(row["target_id"] or "") for _,note_id in matches)
    if metadata.get("outcome") in {"failed", "interrupted"}:
        return False
    # Require the exact underlying xhs_view event from the same automatic run,
    # rather than suppressing a nearby failed or manual activity on time alone.
    for read_at,note_id in matches:
        cur = await db.execute("""SELECT 1 FROM idle_events WHERE actor=? AND action='xhs_roam'
            AND target_type='xhs_note' AND target_id=? AND result_type='xhs_view'
            AND created_at BETWEEN ? AND ? LIMIT 1""", (actor,note_id,read_at,ts))
        if await cur.fetchone() is not None:
            return True
    return False
