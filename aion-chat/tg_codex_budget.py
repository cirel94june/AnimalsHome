"""Shared admission ledger for the private SDK adapter, internal only.

SDK uses the same actor policy and stable-ID calls as relay. A zero stored
output_tokens value means NOT SUPPORTED, never a zero-token/free call.
The SDK handle namespace deliberately prevents relay's worker-death recovery
from releasing a possibly still-running SDK unit. No online route is wired.
"""
from contextlib import closing
import json
import sqlite3
import time

import tg_shared_budget as b
import tg_shared_library as lib
import tg_codex_grants as grants
import tg_codex_receipt as receipt


def _authorize(get_context):
    def authorize(actor,key,revision):
        try:
            auth=grants.resolve(actor,key,get_context)
        except lib.Refused:
            raise b.Refused("grant_missing_or_changed") from None
        if auth.revision!=revision:
            raise b.Refused("grant_missing_or_changed")
        return auth
    return authorize


def set_policy(actor,key,grant_revision,expected,*,hourly,daily,input_bytes,get_context):
    return b._set_policy(actor,key,grant_revision,expected,hourly=hourly,daily=daily,
                         input_bytes=input_bytes,output_tokens=0,
                         authorize=_authorize(get_context),sdk=True)


def claim(actor,request_id,key,grant_revision,policy_revision,*,input_bytes,lease,get_context):
    return b._claim(actor,request_id,key,grant_revision,policy_revision,input_bytes=input_bytes,
                    output_tokens=0,lease=lease,authorize=_authorize(get_context),sdk=True)


def _verify(admission,lease):
    b._verify_lease(lease,admission.actor)
    if admission.output_tokens!=0 or not admission.handle.startswith("sdk-v1:"+lease.prefix):
        raise b.Refused("execution_kind_mismatch")


def check(admission,lease,get_context,*,transition=False):
    _verify(admission,lease)
    return b._check_admission(admission,recheck=lambda auth:grants.recheck(auth,get_context),
                              transition=transition)


def finish(admission,lease,outcome,*,plan=None,result=None,agy_usage=None):
    """Only call after verified local cleanup. Commit outcome/usage atomically.

    A running but uncertain call is NOT retryable. If local cleanup is not
    confirmed, leave the original admission occupied, including across restart.
    """
    _verify(admission,lease)
    if outcome not in ("completed","uncertain","not_sent"):
        raise b.Refused("invalid_outcome")
    if outcome=="completed":
        if admission.authorization.snapshot.get("kind")=="tg-agy-shared-v1":
            from jasper_agent_client import _validated_turn_usage
            if plan is not None or result is not None:raise b.Refused("invalid_receipt")
            measured=_validated_turn_usage(agy_usage)
        else:
            import tg_codex_session as sessions
            import tg_codex_transport as transport
            if not isinstance(plan,sessions.Plan) or not isinstance(result,transport.Result) or agy_usage is not None:
                raise b.Refused("invalid_receipt")
            if plan.model!=admission.authorization.snapshot["model"]:
                raise b.Refused("invalid_receipt")
            measured=receipt.usage(plan,result)
    else:
        if plan is not None or result is not None:
            raise b.Refused("invalid_receipt")
        measured=None
    with closing(b._connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row=b._call(conn,admission)
        if row["status"] not in ("reserved","running"):
            return False
        if (row["status"]=="reserved") != (outcome=="not_sent"):
            raise b.Refused("invalid_outcome")
        auth=admission.authorization
        if (row["model_key"],row["grant_revision"],row["policy_revision"],row["input_bytes"],row["output_tokens"])!=(
                auth.model_key,auth.revision,admission.policy_revision,admission.input_bytes,0):
            raise b.Refused("invalid_admission")
        conn.execute("""CREATE TABLE IF NOT EXISTS sdk_usage (
            actor TEXT NOT NULL,request_id TEXT NOT NULL,reported_usage TEXT,
            PRIMARY KEY(actor,request_id))""")
        conn.execute("INSERT INTO sdk_usage VALUES (?,?,?)",
                     (admission.actor,admission.request_id,
                      json.dumps(measured,separators=(",",":")) if measured is not None else None))
        conn.execute("UPDATE calls SET status=?,finished_at=? WHERE actor=? AND request_id=?",
                     (outcome,int(time.time()),admission.actor,admission.request_id))
        return True


def recent(actor,limit=30):
    """Owner projection, SDK only. Missing measurement remains null."""
    b._actor(actor)
    limit=b._int(limit,1,100)
    conn=b._connect()
    if conn is None:
        return []
    with closing(conn):
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sdk_usage'").fetchone()
        join="LEFT JOIN sdk_usage u ON c.actor=u.actor AND c.request_id=u.request_id" if exists else ""
        usage="u.reported_usage" if exists else "NULL"
        rows=conn.execute(f"""SELECT c.request_id,c.model_key,c.admitted_at,c.input_bytes,
            c.status,c.finished_at,{usage} AS reported_usage
            FROM calls c {join} WHERE c.actor=? AND c.output_tokens=0
            AND substr(c.handle,1,7)='sdk-v1:' ORDER BY c.admitted_at DESC,c.rowid DESC LIMIT ?""",(actor,limit))
        result=[]
        for row in rows:
            item=dict(row)
            raw=item["reported_usage"]
            try:
                if item["model_key"].startswith("AGY · "):
                    from jasper_agent_client import _validated_turn_usage
                    item["reported_usage"]=_validated_turn_usage(json.loads(raw)) if raw is not None else None
                else:item["reported_usage"]=receipt._safe(json.loads(raw)) if raw is not None else None
            except (TypeError,ValueError):item["reported_usage"]=None
            item["kind"]="sdk"
            item["output_token_cap"]=None
            result.append(item)
        return result
