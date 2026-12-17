"""TG shared-model permission foundation (not a generation endpoint).

An owner grant is an exact route allowlist entry, NOT a budget or a selected
model. Callers must authenticate the actor separately, and enforce selection,
request limits and spending authorization before any execution. No networking,
runtime discovery, fallback model resolution, or exposure of credential data.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import time
import unicodedata
from urllib.parse import urlsplit

import config

ACTORS = ("aion", "connor", "ai3")
DB = config.DATA_DIR / "tg_shared_library.db"
TICKET_SECONDS = 600
MAX_GRANTS = 4096
_SESSION = secrets.token_bytes(32)


def private_setting(actor):
    """Read the explicit owner-controlled TG private-chat gate; default off."""
    _actor(actor)
    conn = _connect()
    if conn is None:
        return {"enabled": False, "revision": ""}
    with closing(conn):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_settings'"
        ).fetchone()
        if not exists:
            return {"enabled": False, "revision": ""}
        row = conn.execute(
            "SELECT enabled,revision FROM private_settings WHERE actor=?", (actor,)
        ).fetchone()
        if not row:
            return {"enabled": False, "revision": ""}
        return {"enabled": row["enabled"] == 1, "revision": row["revision"]}


def set_private_enabled(actor, enabled, expected):
    """Owner route only. Compare-and-set a default-off, per-actor feature gate."""
    _actor(actor)
    if (type(enabled) is not bool or not isinstance(expected, str) or len(expected) > 256):
        raise Refused("私聊共享开关参数不正确")
    with closing(_connect(True)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS private_settings (
            actor TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            revision TEXT NOT NULL, changed_at INTEGER NOT NULL)""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT enabled,revision FROM private_settings WHERE actor=?", (actor,)
        ).fetchone()
        current = row["revision"] if row else ""
        if current != expected:
            raise Refused("私聊共享开关已变化，请刷新")
        revision = secrets.token_hex(16)
        conn.execute(
            "INSERT OR REPLACE INTO private_settings VALUES (?,?,?,?)",
            (actor, int(enabled), revision, int(time.time()))
        )
    return revision


GROUP_KINDS = ("small_group", "big_group")


def _group_settings(conn, actor):
    # Read both scopes together. Untouched animals inherit the previous shared switch.
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('group_settings','group_scopes')")}
    if "group_scopes" in tables:
        rows = conn.execute("SELECT kind,enabled,revision FROM group_scopes WHERE actor=?", (actor,)).fetchall()
        if rows:
            return {r["kind"]: {"enabled": r["enabled"] == 1, "revision": r["revision"]} for r in rows}
    row = None
    if "group_settings" in tables:
        row = conn.execute("SELECT enabled,revision FROM group_settings WHERE actor=?", (actor,)).fetchone()
    return {kind: {"enabled": bool(row and row["enabled"] == 1),
                   "revision": row["revision"] if row else ""} for kind in GROUP_KINDS}


def group_settings(actor):
    _actor(actor)
    conn = _connect()
    if conn is None:
        return {kind: {"enabled": False, "revision": ""} for kind in GROUP_KINDS}
    with closing(conn):
        conn.execute("BEGIN")
        return _group_settings(conn, actor)


def set_group_enabled(actor, kind, enabled, expected):
    _actor(actor)
    if (kind not in GROUP_KINDS or type(enabled) is not bool
            or not isinstance(expected, str) or len(expected) > 256):
        raise Refused("群聊共享开关参数不正确")
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS group_scopes (
            actor TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('small_group','big_group')),
            enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision TEXT NOT NULL,
            changed_at INTEGER NOT NULL, PRIMARY KEY(actor,kind))""")
        settings = _group_settings(conn, actor)
        if settings[kind]["revision"] != expected:
            raise Refused("群聊共享开关已变化，请刷新")
        revision = secrets.token_hex(16)
        settings[kind] = {"enabled": enabled, "revision": revision}
        now = int(time.time())
        for scope, item in settings.items():
            conn.execute("INSERT OR REPLACE INTO group_scopes VALUES (?,?,?,?,?)",
                         (actor, scope, int(item["enabled"]), item["revision"], now))
        # Older releases cannot represent a split. Never re-enable a disabled scope on rollback.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_settings'").fetchone():
            conn.execute("UPDATE group_settings SET enabled=?,revision=?,changed_at=? WHERE actor=?",
                         (int(all(s["enabled"] for s in settings.values())), secrets.token_hex(16), now, actor))
    return revision


class Refused(ValueError):
    """Sanitized failure; never interpolate raw credentials or config."""


def _actor(actor):
    if actor not in ACTORS:
        raise Refused("未知成员")


def _key(key):
    if (not isinstance(key, str) or not key or len(key) > 200 or key != key.strip()
            or any(unicodedata.category(c).startswith("C") for c in key)):
        raise Refused("模型标识不正确")


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _mac(secret, value):
    return hmac.new(secret, _encoded(value), hashlib.sha256).hexdigest()


def _raw_routes():
    """Normalize each entry separately so duplicate IDs/keys cannot be hidden
    by the normal settings normalization's first-wins or renamed-ID behavior.
    Explicit IDs only; do not authorize a synthetic route by position.
    """
    for setting in (config.SEAT_ROUTES_KEY, "custom_model_routes"):
        rows = config.SETTINGS.get(setting)
        if not isinstance(rows, list):
            continue
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            for route in config.normalize_custom_model_routes([raw]):
                yield setting, raw, route


def _snapshot(actor, key):
    _actor(actor)
    _key(key)
    cfg = config.model_snapshot(key)
    if not cfg or config.codex_forbidden(actor, key) or config.others_private_route(actor, key):
        raise Refused("模型不在可共享范围")
    # SDK account identity, capabilities and billing are not yet bound.
    # No generic endpoint can grant those models via this ordinary relay path.
    if cfg.get("provider") != config.CUSTOM_OPENAI_PROVIDER:
        raise Refused("此执行方式尚未接入共享授权")
    all_routes = list(_raw_routes())
    route_counts = Counter(r["id"] for _, _, r in all_routes)
    key_counts = Counter(m["key"] for _, _, r in all_routes for m in r["models"])
    route_id = cfg.get("route_id")
    if route_counts[route_id] != 1 or key_counts[key] != 1:
        raise Refused("线路或模型标识不唯一")
    for setting, raw, route in all_routes:
        if route["id"] != route_id:
            continue
        if (setting != "custom_model_routes" or not isinstance(raw.get("id"),str)
                or raw["id"] != route_id or route_id.startswith(config.SEAT_ROUTE_PREFIX)
                or key.startswith(config.SEAT_ROUTE_PREFIX)):
            break
        matches = [m for m in route["models"] if m["key"] == key]
        if len(matches) != 1:
            break
        # A duplicate key inside one raw route would otherwise be deduped.
        raw_count = sum(1 for m in raw.get("models", []) if
                        (m.strip() if isinstance(m,str) else
                         str(m.get("key") or m.get("name") or m.get("model") or m.get("model_id") or "").strip()
                         if isinstance(m,dict) else "") == key)
        if raw_count != 1:
            break
        model = matches[0]
        if not route.get("api_key") or not cfg.get("api_key"):
            break
        try:
            url = urlsplit(route["base_url"])
            if (url.scheme != "https" or not url.hostname or url.username or url.password
                    or url.query or url.fragment or url.port not in (None,443)):
                break
        except ValueError:
            break
        protocol = model.get("protocol","openai")
        expected = {
            "model": model["model"], "base_url": route["base_url"],
            "api_key": route["api_key"], "protocol": protocol,
            "vision": bool(model.get("vision", True)),
            "image_format": model.get("image_format","original"),
            "audio": model.get("audio") is True and protocol != "anthropic",
            "video": model.get("video") is True and protocol != "anthropic",
            "use_default_reasoning_effort": model.get("use_default_reasoning_effort") is not False,
            "reasoning_effort": model.get("reasoning_effort","high"),
            "cache_marker": route.get("cache_marker",True) is not False,
            "cache_ttl": route.get("cache_ttl","1h"),
        }
        defaults = {"protocol":"openai","vision":True,"image_format":"original",
                    "audio":False,"video":False,"use_default_reasoning_effort":True,
                    "reasoning_effort":"high","cache_marker":True,"cache_ttl":"1h"}
        if any(cfg.get(k,defaults.get(k)) != v for k,v in expected.items()):
            break
        return cfg
    raise Refused("线路未配置、不同步或不符合共享范围")


def _signature(secret, actor, key, cfg):
    # Include the exact runtime configuration. Credential/protocol/address
    # changes invalidate previous grants; never return the digest to clients.
    return _mac(secret, ["tg-shared-v1", actor, key, cfg])


def _connect(write=False):
    path = Path(DB)
    if not write:
        if not path.exists():
            return None
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    else:
        conn = sqlite3.connect(path, timeout=2)
        conn.execute("""CREATE TABLE IF NOT EXISTS grants (
            actor TEXT NOT NULL, model_key TEXT NOT NULL, active INTEGER NOT NULL,
            revision TEXT NOT NULL, salt TEXT NOT NULL, signature TEXT NOT NULL,
            changed_at INTEGER NOT NULL, PRIMARY KEY(actor,model_key))""")
    conn.row_factory = sqlite3.Row
    return conn


def _row(conn, actor, key):
    return conn.execute("SELECT * FROM grants WHERE actor=? AND model_key=?", (actor,key)).fetchone()


def _read(actor):
    _actor(actor)
    conn = _connect()
    if conn is None:
        return {}
    with closing(conn):
        return {r["model_key"]:dict(r) for r in conn.execute(
            "SELECT * FROM grants WHERE actor=?", (actor,))}


def _current(row, actor, key, cfg):
    if not row or not row["active"]:
        return False
    try:
        return hmac.compare_digest(row["signature"], _signature(bytes.fromhex(row["salt"]),actor,key,cfg))
    except (ValueError,TypeError,KeyError):
        return False


def _ticket(actor, key, cfg, revision, stamp):
    return _mac(_SESSION,["grant", actor,key,_signature(_SESSION,actor,key,cfg),revision,stamp])


def _verify_ticket(ticket, actor, key, cfg, revision):
    try:
        stamp, signature = ticket.split(".", 1)
        when = int(stamp)
        return (0 <= int(time.time())-when <= TICKET_SECONDS and
                hmac.compare_digest(signature,_ticket(actor,key,cfg,revision,when)))
    except (AttributeError,TypeError,ValueError):
        return False


def owner_inventory(actor):
    """Safe projection for a future owner-only UI. No external API or writes."""
    rows = _read(actor)
    result = []
    for key in list(config.MODELS):
        cfg = config.model_snapshot(key)
        if not cfg:
            continue
        if cfg.get("provider") == "codex_cli" and actor == "connor":
            row = rows.get(key)
            result.append({"model_key":key,"model":cfg.get("model"),"kind":"sdk",
                           "status":"sdk_pending","revision":row["revision"] if row else "",
                           "ticket":None})
            continue
        try:
            cfg = _snapshot(actor,key)
        except Refused:
            continue
        row = rows.get(key)
        revision = row["revision"] if row else ""
        stamp = int(time.time())
        status = ("granted" if _current(row,actor,key,cfg) else
                  "identity_changed" if row and row["active"] else "not_granted")
        result.append({"model_key":key,"model":cfg["model"],"kind":"relay",
                       "route_id":cfg["route_id"],"route_name":cfg.get("route_name",""),
                       "protocol":cfg.get("protocol","openai"),"status":status,
                       "revision":revision,"ticket":f"{stamp}.{_ticket(actor,key,cfg,revision,stamp)}"})
    listed = {r["model_key"] for r in result}
    # Removed/changed routes can still be explicitly revoked.
    result += [{"model_key":key,"kind":"unavailable","status":"unavailable",
                "revision":row["revision"],"ticket":None}
               for key,row in rows.items() if row["active"] and key not in listed]
    return result


def bot_inventory(actor):
    """Projection for a future authenticated actor-only poll; not an inference
    entitlement. Do not send owner tickets, URLs, credentials or other actors.
    """
    rows = _read(actor)
    result = []
    for key,row in rows.items():
        if not row["active"]:
            continue
        try:
            cfg = _snapshot(actor,key)
        except Refused:
            continue
        if _current(row,actor,key,cfg):
            result.append({"model_key":key,"model":cfg["model"],"kind":"relay",
                           "revision":row["revision"]})
    return result


def grant(actor, key, expected, ticket):
    """Owner-only caller; grant the exact inventory snapshot explicitly.
    No allocation of a model to a bot and no permission to spend.
    """
    cfg = _snapshot(actor,key)
    if not isinstance(expected,str) or not _verify_ticket(ticket,actor,key,cfg,expected):
        raise Refused("授权预览已变更或过期，请刷新")
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _row(conn,actor,key)
        if (row["revision"] if row else "") != expected:
            raise Refused("授权记录已变更，请刷新")
        if _snapshot(actor,key) != cfg:
            raise Refused("线路已变更，请刷新")
        if row is None and conn.execute("SELECT COUNT(*) FROM grants").fetchone()[0] >= MAX_GRANTS:
            raise Refused("共享授权数量已达上限")
        salt = secrets.token_bytes(32)
        revision = secrets.token_hex(16)
        conn.execute("INSERT OR REPLACE INTO grants VALUES (?,?,?,?,?,?,?)",
                     (actor,key,1,revision,salt.hex(),_signature(salt,actor,key,cfg),int(time.time())))
    return revision


def revoke(actor, key, expected):
    _actor(actor)
    _key(key)
    # No-op on absent record: cannot create or authorize anything.
    if not Path(DB).exists():
        if expected != "":
            raise Refused("授权记录已变更，请刷新")
        return ""
    with closing(_connect(True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _row(conn,actor,key)
        if (row["revision"] if row else "") != expected:
            raise Refused("授权记录已变更，请刷新")
        if not row:
            return ""
        revision = secrets.token_hex(16)
        conn.execute("UPDATE grants SET active=0,revision=?,salt='',signature='',changed_at=? WHERE actor=? AND model_key=?",
                     (revision,int(time.time()),actor,key))
        return revision


@dataclass(frozen=True)
class AuthorizedModel:
    actor: str
    model_key: str
    revision: str
    snapshot: dict = field(repr=False)


def resolve(actor, key):
    """Internal exact snapshot; never serialize this object to any client.
    Allowlist only. Execution is NOT implemented here.
    """
    cfg = _snapshot(actor,key)
    row = _read(actor).get(key)
    if not _current(row,actor,key,cfg):
        raise Refused("此模型未授权或线路已变更")
    return AuthorizedModel(actor,key,row["revision"],cfg)


def recheck(authorization):
    """Recheck immediately before a future call; no await between check and
    frozen-route dispatch. The caller must enforce budget/selection separately.
    """
    current = resolve(authorization.actor,authorization.model_key)
    if current != authorization:
        raise Refused("授权或线路已变更")
    return current
