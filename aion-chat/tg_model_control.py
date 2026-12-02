"""Owner-selected TG models. Only preconfigured bot slots; never credentials."""
import json
import sqlite3
import time
import unicodedata
from contextlib import closing
from fastapi import HTTPException

ACTORS = ("aion", "connor", "ai3")
SLOTS = ("primary", "backup")
MAX_REVISION = 2**31 - 1


def model_id(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 200
            or value != value.strip()
            or any(unicodedata.category(c).startswith("C") for c in value)):
        raise HTTPException(400, "模型名称不正确")
    return value


def inventory(value):
    if not isinstance(value, dict) or set(value) - set(SLOTS):
        raise HTTPException(400, "线路列表不正确")
    result = {}
    for slot, models in value.items():
        if not isinstance(models, list) or not 1 <= len(models) <= 32:
            raise HTTPException(400, "模型列表不正确")
        result[slot] = list(dict.fromkeys(model_id(m) for m in models))
    return result


def _connect():
    # Reuse the existing database, without changing existing message tables.
    from tg_group import _connect as connect
    conn = connect()
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_model_selection (
        actor TEXT PRIMARY KEY, route TEXT NOT NULL DEFAULT 'default',
        model TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0,
        inventory TEXT NOT NULL DEFAULT '{}', seen_at REAL NOT NULL DEFAULT 0,
        applied_revision INTEGER NOT NULL DEFAULT -1)""")
    return conn


def _row(row, actor):
    if row is None:
        return dict(actor=actor, route="default", model="", revision=0,
                    inventory={}, seen_at=0, applied_revision=-1)
    return {**dict(row), "inventory": json.loads(row["inventory"])}


def list_bots():
    with closing(_connect()) as conn:
        rows = {r["actor"]: r for r in conn.execute("SELECT * FROM bot_model_selection")}
        return [_row(rows.get(a), a) for a in ACTORS]


def poll(actor, available, applied_revision):
    if actor not in ACTORS:
        raise HTTPException(403, "成员尚未接入")
    available = inventory(available)
    if type(applied_revision) is not int or not -1 <= applied_revision <= MAX_REVISION:
        raise HTTPException(400, "版本不正确")
    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR IGNORE INTO bot_model_selection(actor) VALUES(?)", (actor,))
        row = conn.execute("SELECT * FROM bot_model_selection WHERE actor=?", (actor,)).fetchone()
        valid = row["route"] == "default" or row["model"] in available.get(row["route"], [])
        ack = applied_revision if valid and applied_revision == row["revision"] else -1
        conn.execute("UPDATE bot_model_selection SET inventory=?,seen_at=?,applied_revision=? WHERE actor=?",
                     (json.dumps(available, ensure_ascii=False), time.time(), ack, actor))
        return {k: row[k] for k in ("route", "model", "revision")}


def select(actor, route, model, revision):
    if actor not in ACTORS or route not in ("default", *SLOTS):
        raise HTTPException(400, "成员或线路不正确")
    if type(revision) is not int or not 0 <= revision < MAX_REVISION:
        raise HTTPException(400, "版本不正确")
    model = "" if route == "default" else model_id(model)
    with closing(_connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM bot_model_selection WHERE actor=?", (actor,)).fetchone()
        if row is None or not row["seen_at"]:
            raise HTTPException(409, "BOT 尚未接入")
        if row["revision"] != revision:
            raise HTTPException(409, "设置已变更，请刷新")
        if route != "default" and model not in json.loads(row["inventory"]).get(route, []):
            raise HTTPException(400, "该模型不在 BOT 已配置线路内")
        if (route, model) != (row["route"], row["model"]):
            conn.execute("""UPDATE bot_model_selection SET route=?,model=?,revision=revision+1,
                            applied_revision=-1 WHERE actor=?""", (route, model, actor))
        return _row(conn.execute("SELECT * FROM bot_model_selection WHERE actor=?", (actor,)).fetchone(), actor)
