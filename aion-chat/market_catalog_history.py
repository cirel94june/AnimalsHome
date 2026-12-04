"""Bounded local history of public catalogue observations, not availability proofs.

No account, route, credential or inference data is stored. A successful observed
directory can be partial; an absent row means only absent from that observation.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from config import DATA_DIR

DB = DATA_DIR / "market_catalog_history.db"
MAX_ROWS = 20000
MAX_EVENTS_PER_SOURCE = 500
DISPLAY_LIMIT = 500
RETENTION_SECONDS = 30 * 86400


def _snapshot(result, provider, now, max_age):
    stamp = result.get("fetched_at")
    rows = result.get("rows")
    source = provider.get("pricing_api")
    if (not source or result.get("status") != "ok" or type(stamp) is not int
            or not 0 <= now-stamp <= max_age or not isinstance(rows,list)
            or not 0 < len(rows) <= MAX_ROWS):
        return None
    ids = set()
    for row in rows:
        if not isinstance(row,dict) or row.get("pricing_available") is not True:
            return None
        name, group = row.get("model_name"), row.get("group")
        if (not isinstance(name,str) or not name or len(name)>200
                or not isinstance(group,str) or not group or len(group)>120
                or (name,group) in ids):
            return None
        ids.add((name,group))
    return stamp, source, ids


def update_and_read(providers, results, now, max_age):
    """Update only new successful snapshots. Preserve last baseline on failure."""
    snapshots = []
    by_id = {p["id"]:p for p in providers}
    for result in results:
        provider = by_id.get(result.get("provider_id"))
        if provider:
            snapshot = _snapshot(result,provider,now,max_age)
            if snapshot:
                snapshots.append((provider["id"],snapshot))
    if not snapshots and not Path(DB).exists():
        return {"status":"ok","events":[],"limit":DISPLAY_LIMIT}
    try:
        with closing(sqlite3.connect(DB,timeout=2)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("""CREATE TABLE IF NOT EXISTS public_snapshots (
                provider_id TEXT PRIMARY KEY, source TEXT NOT NULL, observed_at INTEGER NOT NULL,
                catalogue TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS public_changes (
                id INTEGER PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL,
                group_name TEXT NOT NULL, kind TEXT NOT NULL, previous_at INTEGER NOT NULL,
                observed_at INTEGER NOT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS public_changes_provider ON public_changes(provider_id,observed_at,id)")
            conn.execute("BEGIN IMMEDIATE")
            for pid,(stamp,source,ids) in snapshots:
                previous = conn.execute("SELECT * FROM public_snapshots WHERE provider_id=?",(pid,)).fetchone()
                if previous is not None and stamp<=previous["observed_at"]:
                    continue
                if previous is not None and previous["source"]==source:
                    before = {tuple(pair) for pair in json.loads(previous["catalogue"])}
                    changes = [(pid,name,group,kind,previous["observed_at"],stamp)
                               for kind,diff in (("listed",ids-before),("absent",before-ids))
                               for name,group in sorted(diff)]
                    if changes:
                        conn.executemany("INSERT INTO public_changes(provider_id,model_name,group_name,kind,previous_at,observed_at) VALUES (?,?,?,?,?,?)",changes)
                conn.execute("INSERT OR REPLACE INTO public_snapshots VALUES (?,?,?,?)",
                             (pid,source,stamp,json.dumps(sorted(ids),ensure_ascii=False,separators=(",",":"))))
                conn.execute("""DELETE FROM public_changes WHERE provider_id=? AND id NOT IN
                    (SELECT id FROM public_changes WHERE provider_id=? ORDER BY observed_at DESC,id DESC LIMIT ?)""",
                    (pid,pid,MAX_EVENTS_PER_SOURCE))
            conn.execute("DELETE FROM public_changes WHERE observed_at<?",(now-RETENTION_SECONDS,))
            # No credentials or raw response body; return only normalized public IDs.
            events = [dict(r) for r in conn.execute(
                "SELECT provider_id,model_name,group_name,kind,previous_at,observed_at FROM public_changes ORDER BY observed_at DESC,id DESC LIMIT ?",
                (DISPLAY_LIMIT,)) if r["provider_id"] in by_id]
            return {"status":"ok","events":events,"limit":DISPLAY_LIMIT}
    except (sqlite3.Error,OSError,ValueError,TypeError):
        return {"status":"unavailable","events":[],"limit":DISPLAY_LIMIT}
