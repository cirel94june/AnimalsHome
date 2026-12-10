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

def enqueue(*, actor, source_ai, permitted_scope, body, cfg=None):
    """Return only a transport acceptance result; no Hub save claim."""
    cfg = cfg or bridge.load_config()
    if not bridge._is_active(cfg) or not cfg.get("capture_enabled", True):
        return {"status":"unavailable"}
    if (actor not in _ACTORS or source_ai not in _ACTORS[actor]
            or _canonical(bridge.source_ai_for(actor,cfg)) != _canonical(source_ai)
            or permitted_scope not in _SCOPES):
        return {"status":"scope_refused"}
    if not isinstance(body,dict) or set(body)!=_FIELDS or any(type(v) is not str for v in body.values()):
        return {"status":"invalid"}
    chat, event = body["chat_id"], body["message_id"]
    if (not _CHAT.fullmatch(chat) or not _ID.fullmatch(event)
            or not _ID.fullmatch(body["sender_id"])
            or body["sender_type"] not in ("user","agent")
            or any(body[f] and not _ID.fullmatch(body[f]) for f in ("thread_id","reply_to_id"))
            or (chat.startswith("-") != (permitted_scope!="private"))
            or (permitted_scope=="private" and (chat!=body["sender_id"] or body["sender_type"]!="user"))
            or not (body["user_message"].strip() or body["ai_response"].strip())):
        return {"status":"invalid"}
    full = {**body,"ai_id":source_ai,"platform":"telegram","chat_type":permitted_scope,
            "event_id":event}
    digest, size = _digest(full)
    if size > MAX_TURN_BYTES:
        return {"status":"too_large"}
    hub = bridge.hub_id(cfg)
    if not hub:
        return {"status":"unavailable"}
    with closing(bridge._outbox()) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS tg_raw_receipts ("
                     "hub TEXT NOT NULL, source_ai TEXT NOT NULL, chat_id TEXT NOT NULL,"
                     "event_id TEXT NOT NULL, scope TEXT NOT NULL, actor TEXT NOT NULL,"
                     "digest TEXT NOT NULL, row_id INTEGER NOT NULL, created_at REAL NOT NULL,"
                     "PRIMARY KEY(hub,source_ai,chat_id,event_id))")
        conn.execute("BEGIN IMMEDIATE")
        key=(hub,source_ai,chat,event)
        # Reconfiguration is not permission to replay an already accepted
        # event under a different Hub or raw identity alias.
        other=conn.execute("SELECT 1 FROM tg_raw_receipts WHERE actor=? AND chat_id=? "
                           "AND event_id=? AND (hub!=? OR source_ai!=?)",
                           (actor,chat,event,hub,source_ai)).fetchone()
        if other:
            return {"status":"conflict"}
        old=conn.execute("SELECT scope,actor,digest,row_id FROM tg_raw_receipts "
                         "WHERE hub=? AND source_ai=? AND chat_id=? AND event_id=?",key).fetchone()
        if old:
            if tuple(old[:3])!=(permitted_scope,actor,digest):
                return {"status":"conflict"}
            queued=conn.execute("SELECT state FROM outbox WHERE id=? AND kind='tg_raw'",(old[3],)).fetchone()
            if queued:
                return {"status":"held" if queued[0]=="uncertain" else "queued","event_id":event}
            proof=conn.execute("SELECT raw_event_id FROM capture_receipts WHERE hub=? AND source_ai=? "
                               "AND platform='telegram' AND chat_type=? AND chat_id=? AND event_id=? "
                               "AND actor=?",(hub,source_ai,permitted_scope,chat,event,actor)).fetchone()
            return ({"status":"delivered","event_id":event,"raw_event_id":proof[0]} if proof
                    else {"status":"unavailable"})
        count,total=conn.execute("SELECT COUNT(*),COALESCE(SUM(length(CAST(user_message AS BLOB))+"
                                 "length(CAST(ai_response AS BLOB))+length(CAST(payload AS BLOB))),0) "
                                 "FROM outbox WHERE kind='tg_raw'").fetchone()
        ledger=conn.execute("SELECT COUNT(*) FROM tg_raw_receipts").fetchone()[0]
        all_pending=conn.execute("SELECT COUNT(*) FROM outbox WHERE state IN ('pending','sending')").fetchone()[0]
        if count>=MAX_TURNS or total+size>MAX_BYTES or ledger>=MAX_LEDGER or all_pending>=bridge.OUTBOX_MAX:
            return {"status":"full"}
        oversized=max(len(body["user_message"]),len(body["ai_response"]))>4000
        metadata={k:v for k,v in full.items() if k not in ("user_message","ai_response")}
        cursor=conn.execute("INSERT INTO outbox(actor,user_message,ai_response,chat_type,created_at,next_at,"
                            "event_id,source_ai,platform,hub,chat_id,sender_type,kind,payload,state,last_error) "
                            "VALUES(?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?)",
                            (actor,body["user_message"],body["ai_response"],permitted_scope,time.time(),event,
                             source_ai,"telegram",hub,chat,body["sender_type"],"tg_raw",
                             json.dumps(metadata,ensure_ascii=False),"uncertain" if oversized else "pending",
                             "恢复保护：TG 原文超出 Hub 单轮上限，完整待处理" if oversized else ""))
        conn.execute("INSERT INTO tg_raw_receipts VALUES(?,?,?,?,?,?,?,?,?)",
                     (*key,permitted_scope,actor,digest,cursor.lastrowid,time.time()))
    return {"status":"held" if oversized else "queued","event_id":event}

async def send(cfg,row,receipt):
    """Use the same exact raw event for normal and raw-only Hub, never MCP."""
    if row["kind"]!="tg_raw" or row["hub"]!=bridge.hub_id(cfg):
        return "not_sent","TG 原文目标未确认"
    try:
        body=json.loads(row["payload"])
    except (ValueError,TypeError):
        return "rejected","恢复保护：TG 原文元数据损坏"
    expected={"ai_id":row["source_ai"],"platform":"telegram","chat_id":row["chat_id"],
              "chat_type":row["chat_type"],"event_id":row["event_id"],"message_id":row["event_id"],
              "sender_type":row["sender_type"]}
    if not isinstance(body,dict) or any(body.get(k)!=v for k,v in expected.items()):
        return "rejected","恢复保护：TG 原文身份或范围不匹配"
    body.update(user_message=row["user_message"],ai_response=row["ai_response"])
    if max(len(body["user_message"]),len(body["ai_response"]))>4000:
        return "rejected","恢复保护：TG 原文超出 Hub 单轮上限，完整待处理"
    digest,_=_digest(body)
    with closing(bridge._outbox()) as conn:
        original=conn.execute("SELECT digest FROM tg_raw_receipts WHERE hub=? AND source_ai=? "
                              "AND chat_id=? AND event_id=? AND row_id=? AND actor=? AND scope=?",
                              (row["hub"],row["source_ai"],row["chat_id"],row["event_id"],
                               row["id"],row["actor"],row["chat_type"])).fetchone()
    if not original or original[0]!=digest:
        return "rejected","恢复保护：TG 原文与入队指纹不一致"
    proof={}
    outcome=await bridge._post_capture_rest(cfg,bridge._rest_base(cfg),bridge._headers(cfg),body,receipt=proof)
    if outcome is None:
        return "not_sent","TG 原文接口鉴权未确认"
    status,error=outcome
    if status=="ok":
        if proof.get("event_id")!=row["event_id"] or proof.get("complete") is not True:
            return "uncertain","TG 原文完整回执未确认"
        if receipt is not None:
            receipt.update(proof)
    elif status=="rejected":
        error="恢复保护：TG 原文拒收，完整待处理"
    return status,error
