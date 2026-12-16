"""Internal identity binding for the future private TG Codex runtime.

This is not authentication of a Telegram request. The caller must first verify
the Bot-specific credential and the owner pairing from trusted server state.
Never accept account documents, pairing IDs, binding keys or a native thread
ID from an external generation payload. No I/O or credential copying here.
"""
from __future__ import annotations

import hashlib
import hmac
import json

import codex_auth

class Refused(ValueError):
    pass


def _mac(secret, namespace, values):
    if type(secret) is not bytes or len(secret)<32:
        raise Refused("binding_key_missing")
    data=json.dumps([namespace,*values],ensure_ascii=True,separators=(",",":")).encode()
    return hmac.new(secret,data,hashlib.sha256).hexdigest()


def private_scope(secret, *, actor, chat_kind, paired_owner_id, sender_id, chat_id):
    """IDs must come from verified private TG update and server-side pairing."""
    if actor!="connor" or chat_kind!="private":
        raise Refused("scope_not_supported")
    if any(type(x) is not int or not 0<x<2**63 for x in
           (paired_owner_id,sender_id,chat_id)):
        raise Refused("owner_pairing_required")
    if not paired_owner_id==sender_id==chat_id:
        raise Refused("owner_pairing_required")
    return _mac(secret,"tg-codex-private-v1",[actor,paired_owner_id,chat_id])


def group_scope(secret, *, actor, chat_kind, paired_owner_id, sender_id, chat_id):
    """Only from an authenticated configured-group update and owner gate."""
    if actor!="connor" or chat_kind not in ("small_group","big_group"):
        raise Refused("scope_not_supported")
    if (any(type(x) is not int or not 0<x<2**63 for x in (paired_owner_id,sender_id))
            or type(chat_id) is not int or not -2**63<chat_id<0):
        raise Refused("group_scope_required")
    return _mac(secret,"tg-codex-group-v1",[actor,paired_owner_id,chat_kind,chat_id])


def _account(document):
    if not isinstance(document,dict) or document.get("auth_mode")!="chatgpt":
        raise Refused("subscription_login_required")
    if document.get("OPENAI_API_KEY") or not isinstance(document.get("tokens"),dict):
        raise Refused("subscription_login_required")
    identity=codex_auth._identity(document)
    if (not identity or identity[0]!="chatgpt" or
            identity[1]!=identity[1].strip() or len(identity[1])>256):
        raise Refused("subscription_login_required")
    return identity[1]


def account_binding(secret, canonical, isolated):
    """Only the same canonical subscription account may run in TG profile.

    Token refresh does not change account binding. An API-key login, absent
    canonical identity, or mismatched isolated account always refuses.
    This checks local credential metadata, not upstream token validity.
    """
    primary=_account(canonical)
    peer=_account(isolated)
    if not hmac.compare_digest(primary.encode("utf-8"),peer.encode("utf-8")):
        raise Refused("account_mismatch")
    return _mac(secret,"tg-codex-subscription-v1",[primary])
