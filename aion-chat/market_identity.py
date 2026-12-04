"""Owner-declared catalog group associations, never a proof of upstream access.

Independent local DB. Only a salted credential-bound digest is stored; the
digest, salt, and credential never appear in catalog responses. No networking.
"""
from __future__ import annotations

import hashlib
from contextlib import closing
import hmac
import json
import secrets
import sqlite3
import time
from pathlib import Path

from config import DATA_DIR

DB = DATA_DIR / "market_identity.db"
_SESSION = secrets.token_bytes(32)
_MAX = 4000


def _identity(route: dict, model: dict) -> bytes:
    return json.dumps([
        route["id"], route["base_url"], route.get("api_key", ""),
        model["key"], model["model"], model.get("protocol", "openai"),
    ], ensure_ascii=False, separators=(",", ":")).encode()


def _digest(secret: bytes, route: dict, model: dict) -> str:
    return hmac.new(secret, _identity(route, model), hashlib.sha256).hexdigest()


TICKET_TTL_SECONDS = 600


def _ticket_mac(route: dict, model: dict, provider_id: str, group: str,
                revision: str, issued_at: int) -> str:
    payload = json.dumps([_digest(_SESSION, route, model), provider_id, group,
                          revision, issued_at],
                         ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.new(_SESSION, payload, hashlib.sha256).hexdigest()


def ticket(route: dict, model: dict, provider_id: str, group: str, revision: str) -> str:
    # The browser receives a signed, expiring receipt. No key or identity
    # digest is returned; the signature cannot authorize an upstream call.
    issued_at = int(time.time())
    return f"{issued_at:x}.{_ticket_mac(route, model, provider_id, group, revision, issued_at)}"


def verify_ticket(route: dict, model: dict, provider_id: str, group: str,
                  revision: str, supplied: str) -> bool:
    # Even if the service stays up for months, a copied receipt expires.
    try:
        stamp, signature = supplied.split(".", 1)
        if not (1 <= len(stamp) <= 16 and len(signature) == 64):
            return False
        if any(c not in "0123456789abcdef" for c in stamp + signature):
            return False
        issued_at = int(stamp, 16)
        age = int(time.time()) - issued_at
        if age < -30 or age > TICKET_TTL_SECONDS:
            return False
        return hmac.compare_digest(
            signature, _ticket_mac(route, model, provider_id, group, revision, issued_at)
        )
    except (AttributeError, TypeError, ValueError):
        return False


def read_all() -> dict[tuple[str, str], dict]:
    path = Path(DB)
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bindings'").fetchone():
            return {}
        rows = conn.execute("SELECT * FROM bindings").fetchall()
    return {(r["route_id"], r["model_key"]): dict(r) for r in rows}


def revision(row: dict | None) -> str:
    return row["revision"] if row else ""


def describe(row: dict | None, route: dict, model: dict, provider_id: str, group: str) -> dict:
    if not row or not row["group_name"]:
        return {"status": "unassigned"}
    try:
        same = hmac.compare_digest(row["signature"], _digest(bytes.fromhex(row["salt"]), route, model))
    except (ValueError, KeyError, TypeError):
        same = False
    if not same or row["provider_id"] != provider_id:
        return {"status": "identity_changed"}
    if row["group_name"] != group:
        return {"status": "declared_elsewhere", "group": row["group_name"]}
    return {"status": "owner_declared", "group": group, "declared_at": row["declared_at"]}


class Conflict(ValueError):
    pass


def set_binding(route: dict, model: dict, provider_id: str, group: str, expected: str,
                *, clear: bool = False) -> None:
    """Atomic compare-and-set. Caller validates current config and fresh catalog."""
    path = Path(DB)
    if clear and not path.exists():
        if expected:
            raise Conflict("记录已改变，请刷新")
        return
    with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS bindings (
          route_id TEXT NOT NULL, model_key TEXT NOT NULL, provider_id TEXT NOT NULL,
          group_name TEXT NOT NULL, salt TEXT NOT NULL, signature TEXT NOT NULL,
          declared_at INTEGER NOT NULL, revision TEXT NOT NULL,
          PRIMARY KEY(route_id, model_key))""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM bindings WHERE route_id=? AND model_key=?",
                           (route["id"], model["key"])).fetchone()
        if (row["revision"] if row else "") != expected:
            raise Conflict("记录已改变，请刷新")
        if clear:
            # Keep a revision tombstone so a ticket issued before the first
            # declaration cannot be replayed after revocation.
            conn.execute("UPDATE bindings SET group_name='', revision=?, declared_at=? "
                         "WHERE route_id=? AND model_key=?",
                         (secrets.token_hex(16), int(time.time()), route["id"], model["key"]))
            return
        if row is None and conn.execute("SELECT COUNT(*) FROM bindings").fetchone()[0] >= _MAX:
            raise Conflict("分组关联数量达到上限")
        salt = secrets.token_bytes(32)
        conn.execute("INSERT OR REPLACE INTO bindings VALUES (?,?,?,?,?,?,?,?)", (
            route["id"], model["key"], provider_id, group, salt.hex(),
            _digest(salt, route, model), int(time.time()), secrets.token_hex(16)))

def directory_identity(route: dict) -> str:
    """Process-local credential-bound identity; never sent to the browser or disk."""
    payload = json.dumps([route["id"],route["base_url"],route.get("api_key","")],
                         ensure_ascii=False,separators=(",",":")).encode()
    return hmac.new(_SESSION,b"market-directory-v1\0"+payload,hashlib.sha256).hexdigest()


def directory_ticket(route: dict, model: dict, provider_id: str) -> str:
    # Separate provider namespace: a group-declaration ticket cannot authorize this.
    return ticket(route,model,"directory:"+provider_id,"","")


def verify_directory_ticket(route: dict, model: dict, provider_id: str, supplied: str) -> bool:
    return verify_ticket(route,model,"directory:"+provider_id,"","",supplied)

# Separate route-level records. Legacy per-model declarations remain intact.
_ROUTE_MARKER = {"key": "route-group-v1", "model": "route-group-v1"}

def read_routes() -> dict[str, dict]:
    path = Path(DB)
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='route_bindings'").fetchone():
            return {}
        return {r["route_id"]: dict(r) for r in conn.execute("SELECT * FROM route_bindings")}


def route_description(saved, route, provider_id, group):
    if saved is None:
        return None
    if not saved["group_name"]:
        return {"status": "unassigned", "scope": "route"}
    result = describe(saved, route, _ROUTE_MARKER, provider_id, group)
    return {**result, "scope": "route"}


def _route_receipt_marker(route, legacy):
    # Bind the confirmation to current model inventory and legacy revisions.
    # The durable declaration itself survives newly added models.
    inventory = sorted((m["key"], m["model"], m.get("protocol","openai"),
                        revision(legacy.get((route["id"],m["key"])))) for m in route["models"])
    return {"key":"route-group-v1", "model": hashlib.sha256(
        json.dumps(inventory,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()}


def route_ticket(route, provider_id, group, saved, legacy):
    return ticket(route, _route_receipt_marker(route,legacy), "route-group:"+provider_id, group, revision(saved))


def verify_route_ticket(route, provider_id, group, saved, legacy, supplied):
    return verify_ticket(route, _route_receipt_marker(route,legacy), "route-group:"+provider_id, group, revision(saved), supplied)


def set_route_binding(route, provider_id, group, expected, *, clear=False):
    """One explicit route-wide declaration; tombstone suppresses legacy fallback."""
    with closing(sqlite3.connect(DB, timeout=2)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS route_bindings (
            route_id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, group_name TEXT NOT NULL,
            salt TEXT NOT NULL, signature TEXT NOT NULL, declared_at INTEGER NOT NULL,
            revision TEXT NOT NULL)""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM route_bindings WHERE route_id=?", (route["id"],)).fetchone()
        if (row["revision"] if row else "") != expected:
            raise Conflict("记录已改变，请刷新")
        if row is None and conn.execute("SELECT COUNT(*) FROM route_bindings").fetchone()[0] >= _MAX:
            raise Conflict("线路分组档案数量达到上限")
        salt = secrets.token_hex(16)
        conn.execute("INSERT OR REPLACE INTO route_bindings VALUES (?,?,?,?,?,?,?)", (
            route["id"], provider_id, "" if clear else group, salt,
            _digest(bytes.fromhex(salt), route, _ROUTE_MARKER), int(time.time()), secrets.token_hex(16)))

def endpoint_bucket(base_url: str) -> str:
    """Opaque process-local bucket for equal saved endpoints; never expose URL."""
    return hmac.new(_SESSION,b"inventory-endpoint-v1\0"+base_url.encode(),hashlib.sha256).hexdigest()


def inventory_clear_ticket(route, provider_id, group, saved, legacy):
    return ticket(route, _route_receipt_marker(route,legacy), "inventory-clear:"+provider_id, group, revision(saved))


def verify_inventory_clear_ticket(route, provider_id, group, saved, legacy, supplied):
    return verify_ticket(route, _route_receipt_marker(route,legacy), "inventory-clear:"+provider_id, group, revision(saved), supplied)
