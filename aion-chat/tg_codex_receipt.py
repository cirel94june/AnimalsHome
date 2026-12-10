"""Measure SDK-reported per-turn usage without guessing billing or delivery.

An absent or regressed required counter yields unknown, never zero. Native
thread totals are cumulative across resume. Only safe numeric projections
leave this module; neither the text nor native thread identifiers do.
The caller still has to persist the receipt and separately confirm delivery.
"""
from __future__ import annotations

import tg_codex_session as sessions
import tg_codex_transport as transport


def _safe(value):
    if not isinstance(value,dict):
        return None
    out={}
    for key in transport.USAGE_KEYS:
        if key in value:
            n=value[key]
            if type(n) is not int or not 0<=n<=10**9:
                return None
            out[key]=n
    return out if {"inputTokens","outputTokens"}<=set(out) else None


def usage(plan,result):
    if not isinstance(plan,sessions.Plan) or not isinstance(result,transport.Result):
        return None
    after=_safe(result.thread_total)
    if after is None:
        return None
    if not plan.resume_thread_id:
        return after if plan.turns==1 and plan.previous_usage is None else None
    if result.thread_id!=plan.resume_thread_id or plan.turns<2:
        return None
    before=_safe(plan.previous_usage)
    if before is None:
        return None
    delta={}
    for key,n in after.items():
        if key not in before:
            continue
        if n<before[key]:
            return None
        delta[key]=n-before[key]
    return delta if {"inputTokens","outputTokens"}<=set(delta) else None
