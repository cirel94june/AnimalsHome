"""Internal transport-only Telegram capture spool.

Not an HTTP endpoint. The future adapter must authenticate the bot, derive
the exact raw source identity and permitted scene independently, and pass
them here. Never accept those authority fields from a message body.
Uses the existing Home outbox, not a second long-term memory database.
"""
import hashlib
import json
import re
import time
import uuid
from contextlib import closing
import memory_hub_bridge as bridge

MAX_TURNS = 500
MAX_BYTES = 8 * 1024 * 1024
MAX_TURN_BYTES = 128 * 1024
MAX_LEDGER = 20000
_ID = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_CHAT = re.compile(r"-?[1-9][0-9]{0,18}", re.ASCII)
_ACTORS = {"aion": {"claude", "cloudy"}, "connor": {"lucien"}, "ai3": {"jasper"}}
_SCOPES = {"private", "private_group", "public_group"}
_FIELDS = {"chat_id", "message_id", "sender_id", "sender_type", "thread_id",
           "reply_to_id", "user_message", "ai_response"}

def _canonical(value):
    return "claude" if value == "cloudy" else value

def _digest(body):
    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest(), len(encoded)

def _open():
    conn=bridge._outbox()
    conn.execute("CREATE TABLE IF NOT EXISTS tg_raw_transport ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,"
                 "hub TEXT NOT NULL, source_ai TEXT NOT NULL, chat_id TEXT NOT NULL,"
                 "event_id TEXT NOT NULL, scope TEXT NOT NULL, digest TEXT NOT NULL,"
                 "payload TEXT, state TEXT NOT NULL, raw_event_id INTEGER,"
                 "created_at REAL NOT NULL, next_at REAL NOT NULL DEFAULT 0,"
                 "attempts INTEGER NOT NULL DEFAULT 0, lease TEXT NOT NULL DEFAULT '',"
                 "lease_until REAL NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',"
                 "UNIQUE(actor,chat_id,event_id))")
    conn.commit()
    return conn

def enqueue(*, actor, source_ai, permitted_scope, body, cfg=None):
    """Return only transport acceptance. The authenticated adapter is separate."""
    cfg = cfg or bridge.load_config()
    if not bridge._is_active(cfg) or not cfg.get("capture_enabled", True):
        return {"status":"unavailable"}
    if (actor not in _ACTORS or source_ai not in _ACTORS[actor]
            or _canonical(bridge.source_ai_for(actor,cfg)) != _canonical(source_ai)
            or permitted_scope not in _SCOPES):
        return {"status":"scope_refused"}
    if not isinstance(body,dict) or set(body)!=_FIELDS or any(type(v) is not str for v in body.values()):
        return {"status":"invalid"}
    chat,event=body["chat_id"],body["message_id"]
    if (not _CHAT.fullmatch(chat) or not _ID.fullmatch(event)
            or not _ID.fullmatch(body["sender_id"])
            or body["sender_type"] not in ("user","agent")
            or any(body[f] and not _ID.fullmatch(body[f]) for f in ("thread_id","reply_to_id"))
            or (chat.startswith("-") != (permitted_scope!="private"))
            or (permitted_scope=="private" and (chat!=body["sender_id"] or body["sender_type"]!="user"))
            or not (body["user_message"].strip() or body["ai_response"].strip())):
        return {"status":"invalid"}
    full={**body,"ai_id":source_ai,"platform":"telegram","chat_type":permitted_scope,"event_id":event}
    digest,size=_digest(full)
    if size>MAX_TURN_BYTES:
        return {"status":"too_large"}
    hub=bridge.hub_id(cfg)
    if not hub:
        return {"status":"unavailable"}
    payload=json.dumps(full,ensure_ascii=False,sort_keys=True,separators=(",",":"))
    with closing(_open()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        old=conn.execute("SELECT hub,source_ai,scope,digest,state,raw_event_id "
                         "FROM tg_raw_transport WHERE actor=? AND chat_id=? AND event_id=?",
                         (actor,chat,event)).fetchone()
        if old:
            if tuple(old[:4])!=(hub,source_ai,permitted_scope,digest):
                return {"status":"conflict"}
            result={"status":old[4],"event_id":event}
            if old[4]=="delivered":
                result["raw_event_id"]=old[5]
            return result
        count,total=conn.execute("SELECT COUNT(*),COALESCE(SUM(length(CAST(payload AS BLOB))),0) "
                                 "FROM tg_raw_transport WHERE state!='delivered'").fetchone()
        ledger=conn.execute("SELECT COUNT(*) FROM tg_raw_transport").fetchone()[0]
        if count>=MAX_TURNS or total+size>MAX_BYTES or ledger>=MAX_LEDGER:
            return {"status":"full"}
        oversized=max(len(body["user_message"]),len(body["ai_response"]))>4000
        state="held" if oversized else "queued"
        conn.execute("INSERT INTO tg_raw_transport(actor,hub,source_ai,chat_id,event_id,scope,digest,"
                     "payload,state,created_at,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (actor,hub,source_ai,chat,event,permitted_scope,digest,payload,state,time.time(),
                      "over_limit" if oversized else ""))
    return {"status":state,"event_id":event}

def _claim(cfg,now):
    import sqlite3
    with closing(_open()) as conn,conn:
        conn.row_factory=sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        # Only an actor's oldest queued turn can be in flight. Held turns
        # are explicitly quarantined and do not block ordinary captures.
        row=conn.execute("SELECT * FROM tg_raw_transport t WHERE state='queued' AND hub=? "
                         "AND next_at<=? AND lease_until<=? AND id=(SELECT MIN(id) FROM tg_raw_transport "
                         "WHERE state='queued' AND actor=t.actor AND hub=t.hub) ORDER BY id LIMIT 1",
                         (bridge.hub_id(cfg),now,now)).fetchone()
        if not row:return None
        token=uuid.uuid4().hex
        conn.execute("UPDATE tg_raw_transport SET lease=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                     (token,now+90,row["id"]))
        return {**dict(row),"lease":token}

def _finish(row,state,reason="",raw_id=None):
    with closing(_open()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        if state=="delivered":
            # Delete the only staging copy in the same transaction that
            # records the confirmed raw event ID.
            return conn.execute("UPDATE tg_raw_transport SET state=?,reason='',payload=NULL,"
                                "raw_event_id=?,lease='',lease_until=0 WHERE id=? AND lease=? AND state='queued'",
                                (state,raw_id,row["id"],row["lease"])).rowcount==1
        delay=min(30*2**min(row["attempts"],6),1800)
        return conn.execute("UPDATE tg_raw_transport SET state=?,reason=?,next_at=?,lease='',lease_until=0 "
                            "WHERE id=? AND lease=? AND state='queued'",
                            (state,reason,time.time()+delay,row["id"],row["lease"])).rowcount==1

async def _send(cfg,row):
    try:
        body=json.loads(row["payload"])
        digest,_=_digest(body)
        expected={"ai_id":row["source_ai"],"platform":"telegram","chat_id":row["chat_id"],
                  "chat_type":row["scope"],"event_id":row["event_id"],"message_id":row["event_id"]}
        if (not isinstance(body,dict) or any(body.get(k)!=v for k,v in expected.items())
                or digest!=row["digest"] or max(len(body["user_message"]),len(body["ai_response"]))>4000):
            return "held","payload_invalid",None
    except (ValueError,TypeError,KeyError):
        return "held","payload_invalid",None
    proof={}
    outcome=await bridge._post_capture_rest(cfg,bridge._rest_base(cfg),bridge._headers(cfg),body,receipt=proof)
    if outcome is None:
        return "queued","auth_unconfirmed",None
    status,_=outcome
    if status=="ok":
        raw_id=proof.get("raw_event_id")
        if (proof.get("event_id")==row["event_id"] and proof.get("complete") is True
                and type(raw_id) is int and raw_id>0):
            return "delivered","",raw_id
        return "queued","receipt_unconfirmed",None
    return ("held","hub_rejected",None) if status=="rejected" else ("queued","transport_unconfirmed",None)

async def drain(limit=10):
    """Bounded worker, no new network requests when the queue is empty.
    A crash leaves the lease to expire; idempotent Hub replay uses the same
    event. Legacy Home code has no access to this table or its raw payload.
    """
    cfg=bridge.load_config()
    if not bridge.OUTBOX_PATH.exists() or not bridge._is_active(cfg) or not cfg.get("capture_enabled",True):
        return 0
    # A disabled/unprovisioned installation need not create transport tables.
    import sqlite3
    with closing(sqlite3.connect(bridge.OUTBOX_PATH,timeout=5)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tg_raw_transport'").fetchone():
            return 0
    cfg={**cfg,"capture_timeout_seconds":min(float(cfg.get("capture_timeout_seconds") or 20),30)}
    sent=0
    for _ in range(max(0,min(limit,10))):
        if bridge.hub_id(bridge.load_config())!=bridge.hub_id(cfg):
            break
        row=_claim(cfg,time.time())
        if not row:break
        if bridge.hub_id(bridge.load_config())!=row["hub"]:
            _finish(row,"queued","destination_changed")
            break
        state,reason,raw_id=await _send(cfg,row)
        changed=_finish(row,state,reason,raw_id)
        if changed and state=="delivered":sent+=1
        if state=="queued" or not changed:break
    return sent
