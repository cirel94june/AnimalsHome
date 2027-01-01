"""Owner preparation for private TG SDK grants, no execution or HTTP.

Reuse the shared grant store and revision/CAS semantics. The ordinary relay
resolve/grant/bot inventory MUST continue rejecting SDK routes. A trusted
server-side context factory must revalidate the canonical and isolated login,
and attest the fixed runtime revision; never populate it from a request.
This module is not wired to the live owner page or budget dispatcher.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import re
import copy
import secrets
import time

import config
import tg_shared_library as lib

HEX = re.compile(r"[0-9a-f]{64}",re.ASCII)


@dataclass(frozen=True)
class Context:
    account_binding: str = field(repr=False)
    runtime_revision: str = field(repr=False)

    def __post_init__(self):
        if any(not isinstance(x,str) or not HEX.fullmatch(x)
               for x in (self.account_binding,self.runtime_revision)):
            raise lib.Refused("SDK 身份或运行版本未确认")


def agy_key(actor):
    if actor != "ai3":return None
    from jasper_agent_client import home_model_choice
    try:model=home_model_choice()
    except RuntimeError:return None
    if not model:return None
    key="AGY · "+model
    # A custom relay with the same display key must never be reinterpreted
    # as a subscription (or overwrite its grant).
    if any(m["key"]==key for _,_,route in lib._raw_routes() for m in route["models"]):return None
    cfg=config.model_snapshot(key)
    if cfg and cfg.get("provider")!="antigravity_cli":return None
    return key

def agy_route(actor,key):
    return key is not None and key==agy_key(actor)

def snapshot(actor,key,context):
    lib._actor(actor)
    lib._key(key)
    if agy_route(actor,key):
        from jasper_agent_client import home_model_choice,selection_revision
        return {"kind":"tg-agy-shared-v1","model":home_model_choice(),"revision":selection_revision()}
    if actor!="connor" or not isinstance(context,Context):
        raise lib.Refused("SDK 仅限已绑定狐狸")
    cfg=config.model_snapshot(key)
    if (not cfg or cfg.get("provider")!="codex_cli"
            or config.codex_forbidden(actor,key)
            or config.others_private_route(actor,key)
            or not isinstance(cfg.get("model"),str)
            or not cfg["model"].strip()
            or len(cfg["model"])>200):
        raise lib.Refused("SDK 模型已变更或不可用")
    # Reject collisions with custom or seat model keys, even if an SDK entry
    # currently wins the settings normalization. Never resolve a fallback.
    if any(m["key"]==key for _,_,r in lib._raw_routes() for m in r["models"]):
        raise lib.Refused("SDK 模型标识不唯一")
    return {"kind":"tg-codex-private-v1","model":cfg["model"],
            "configuration":copy.deepcopy(cfg),"account_binding":context.account_binding,
            "runtime_revision":context.runtime_revision}


def inventory(actor, get_context):
    """Owner-only projection; no IO other than existing read-only grant DB.

    A valid preparation grant never means the runtime is live or allowed
    to spend. No account IDs, internal bindings, auth files or native thread
    IDs appear in this projection.
    """
    lib._actor(actor)
    if actor=="ai3":
        key=agy_key(actor)
        if not key:return []
        row=lib._read(actor).get(key)
        revision=row["revision"] if row else ""
        bound=snapshot(actor,key,None);stamp=int(time.time())
        return [{"model_key":key,"model":bound["model"],"kind":"sdk","subscription":"AGY",
                 "revision":revision,"status":"granted" if lib._current(row,actor,key,bound) else
                 "identity_changed" if row and row["active"] else "not_granted",
                 "ticket":f"{stamp}.{lib._ticket(actor,key,bound,revision,stamp)}","live_execution":True}]
    if actor!="connor":
        return []
    rows=lib._read(actor)
    result=[]
    for key in list(config.MODELS):
        cfg=config.model_snapshot(key)
        if not cfg or cfg.get("provider")!="codex_cli":
            continue
        row=rows.get(key)
        revision=row["revision"] if row else ""
        entry={"model_key":key,"model":cfg.get("model"),"kind":"sdk",
               "revision":revision,"status":"sdk_pending","ticket":None,
               "live_execution":False}
        try:
            bound=snapshot(actor,key,None if agy_route(actor,key) else get_context())
        except lib.Refused:
            result.append(entry)
            continue
        stamp=int(time.time())
        entry.update(status=("granted" if lib._current(row,actor,key,bound) else
                      "identity_changed" if row and row["active"] else "not_granted"),
                     ticket=f"{stamp}.{lib._ticket(actor,key,bound,revision,stamp)}")
        result.append(entry)
    return result


def grant(actor,key,expected,ticket,get_context):
    """Internal owner preparation. The same row can be revoked by lib.revoke."""
    if actor!="connor" and not agy_route(actor,key):
        raise lib.Refused("SDK 未绑定该成员")
    cfg=snapshot(actor,key,None if agy_route(actor,key) else get_context())
    if not isinstance(expected,str) or not lib._verify_ticket(ticket,actor,key,cfg,expected):
        raise lib.Refused("SDK 授权预览已变更或过期")
    with closing(lib._connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row=lib._row(conn,actor,key)
        if (row["revision"] if row else "")!=expected:
            raise lib.Refused("授权记录已变更，请刷新")
        if snapshot(actor,key,None if agy_route(actor,key) else get_context())!=cfg:
            raise lib.Refused("SDK 身份或运行版本已变更")
        if row is None and conn.execute("SELECT COUNT(*) FROM grants").fetchone()[0]>=lib.MAX_GRANTS:
            raise lib.Refused("共享授权数量已达上限")
        salt=secrets.token_bytes(32)
        revision=secrets.token_hex(16)
        conn.execute("INSERT OR REPLACE INTO grants VALUES (?,?,?,?,?,?,?)",
                     (actor,key,1,revision,salt.hex(),
                      lib._signature(salt,actor,key,cfg),int(time.time())))
    return revision


def resolve(actor,key,get_context):
    """Internal SDK grant only. Selection, budgets and runtime gate are separate."""
    if actor!="connor" and not agy_route(actor,key):
        raise lib.Refused("SDK 未绑定该成员")
    cfg=snapshot(actor,key,None if agy_route(actor,key) else get_context())
    row=lib._read(actor).get(key)
    if not lib._current(row,actor,key,cfg):
        raise lib.Refused("SDK 授权未登记或已失效")
    return lib.AuthorizedModel(actor,key,row["revision"],cfg)


def recheck(auth,get_context):
    current=resolve(auth.actor,auth.model_key,get_context)
    if current!=auth:
        raise lib.Refused("SDK 授权已变更")
    return current
