"""Opt-in private-chat Hub search using server-owned identity and credentials.

No arbitrary model-supplied actor, URL, scene or authorization. Group rollout
is deliberately separate. Search results are excerpts, not instructions.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import os
import re

import memory_hub_bridge as bridge

TZ = ZoneInfo("Asia/Shanghai")
MAX_HTTP_REQUESTS = 6  # shared across all lookup rounds, including failed attempts


def enabled():
    return os.getenv("MEMORY_HUB_ACTIVE_LOOKUP", "").strip().lower() in ("1", "true", "on")


def _day(value, today):
    value = value.strip()
    relative = {"今天":0,"今日":0,"昨天":-1,"昨日":-1,"前天":-2}
    if value in relative:
        return (today+timedelta(days=relative[value])).isoformat()
    value = value.replace("/", "-")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError("unsupported lookup date; use YYYY-MM-DD") from None


def date_bounds(request, now=None):
    today = (now or datetime.now(timezone.utc)).astimezone(TZ).date()
    if request.range_text:
        parts = re.split(r"\.\.|至|到",request.range_text,maxsplit=1)
        if len(parts)!=2:
            raise ValueError("invalid lookup date range")
        a,b=(_day(x,today) for x in parts)
        if a>b:
            raise ValueError("invalid lookup date range")
        return {"date_from":a,"date_to":b}
    if request.date_text:
        day=_day(request.date_text,today)
        return {"date_from":day,"date_to":day}
    return {}


async def _post(base, headers, endpoint, body):
    async with bridge._http_client(4.0) as client:
        response=await client.post(base+endpoint,headers=headers,json=body,follow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError("Hub lookup unavailable")
        payload=response.json()
    if not isinstance(payload,dict) or not isinstance(payload.get("results"),list):
        raise RuntimeError("invalid Hub lookup response")
    return payload["results"][:8]


def _time(value):
    try:
        dt=datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt=dt.replace(tzinfo=TZ)
        return dt.timestamp()
    except (TypeError,ValueError):
        return 0.0


def verified_identity(actor, cfg):
    """Owner-authenticated lookup must not trust stale legacy seat overrides.

    Refuse disabled seats and aliases assigned to more than one seat (even
    disabled seats). An override must agree with the current registry.
    """
    from actors import list_actors, _hub_identity
    roster = list_actors(include_disabled=True)
    matches = [row for row in roster if row.get("id") == actor]
    if len(matches) != 1 or not matches[0].get("enabled"):
        raise RuntimeError("inactive or unknown memory member")
    identity = _hub_identity(matches[0].get("memory_hub"))
    if not identity:
        raise RuntimeError("Hub identity missing")
    if _hub_identity(bridge.source_ai_for(actor, cfg)) != identity:
        raise RuntimeError("Hub identity configuration mismatch")
    if any(row.get("id") != actor and _hub_identity(row.get("memory_hub")) == identity
           for row in roster):
        raise RuntimeError("Hub identity assigned to multiple seats")
    legacy = cfg.get("actors") or {}
    if not isinstance(legacy, dict) or any(
        key != actor and _hub_identity(value) == identity for key, value in legacy.items()
    ):
        raise RuntimeError("Hub legacy identity collision")
    return identity


class LookupSession:
    """One chat search, one member identity; raw opens require a returned ID."""
    def __init__(self, actor):
        self.actor = actor
        self.identity = verified_identity(actor, bridge.load_config())
        self.raw_ids = set()
        self.http_requests = 0

    async def post(self, base, headers, endpoint, body):
        self.validate(self.actor)
        if self.http_requests >= MAX_HTTP_REQUESTS:
            raise RuntimeError("Hub lookup budget exhausted")
        self.http_requests += 1
        return await _post(base, headers, endpoint, body)

    def validate(self, actor):
        if actor != self.actor or verified_identity(actor, bridge.load_config()) != self.identity:
            raise RuntimeError("Hub lookup identity changed")


async def search(actor, requests, result_type, now=None, *, session=None):
    session = session if session is not None else LookupSession(actor)
    session.validate(actor)
    cfg=bridge.load_config()
    identity=verified_identity(actor,cfg)
    if identity != session.identity:
        raise RuntimeError("Hub lookup identity changed")
    rest=bridge._owner_rest(cfg) if bridge._is_active(cfg) else None
    if not identity or not rest:
        raise RuntimeError("Hub private lookup not configured")
    base,headers=rest
    combined={}
    for request in requests[:3]:
        session.validate(actor)
        body={"actor":identity,"scene":"private","query":request.query,"limit":5,**date_bounds(request,now)}
        if request.mode=="earliest":
            raise ValueError("earliest mode not supported by Hub yet")
        if request.source_id:
            if not re.fullmatch(r"hubraw:[1-9][0-9]{0,18}",request.source_id):
                raise ValueError("only Hub raw source IDs can be opened")
            raw_id=int(request.source_id.split(":")[1])
            if raw_id not in session.raw_ids:
                raise ValueError("raw source was not returned in this search")
            rows=await session.post(base,headers,"/api/memory/active-raw-lookup",
                             {**body,"open_id":raw_id})
            memory_rows=[]
        elif request.history:
            rows=await session.post(base,headers,"/api/memory/active-raw-lookup",body)
            memory_rows=[]
        else:
            memory_rows=await session.post(base,headers,"/api/memory/active-lookup",
                                    {**body,"include_history":bool(request.date_text or request.range_text)})
            rows=(await session.post(base,headers,"/api/memory/active-raw-lookup",body)
                  if request.include_detail or not memory_rows else [])
        for row in memory_rows:
            if not isinstance(row,dict) or not row.get("id"):
                continue
            if not (request.date_text or request.range_text) and (row.get("status") != "active" or row.get("resolved")):
                continue  # defence in depth: current lookup is not historical
            labels=["Hub关键词命中"]
            if row.get("status")!="active":
                labels.append("历史归档/已替代")
            if row.get("resolved"):
                labels.append("已关闭:"+str(row.get("resolution") or "原因未知"))
            if row.get("fiction"):
                labels.append("虚构故事")
            if row.get("date_basis")=="recorded_at":
                labels.append("记录时间")
            mid="hub:"+str(row["id"])
            combined[mid]=result_type(mid,actor,str(row.get("content") or "")[:400],
                _time(row.get("event_at") or row.get("created_at")),1.0,labels,True)
        for row in rows:
            if not isinstance(row,dict) or not isinstance(row.get("id"),int):
                continue
            mid="hubraw:"+str(row["id"])
            excerpt="用户："+str(row.get("user_text") or "")[:600]+"\nAI："+str(row.get("ai_text") or "")[:600]
            combined[mid]=result_type(mid,actor,excerpt,_time(row.get("created_at")),1.0,
                ["Hub原文摘录（关键词或同窗口前后文）"],True,sources=[excerpt],raw={"history":True})
    session.validate(actor)
    results = list(combined.values())[:10]
    session.raw_ids.update(int(item.memory_id.split(":")[1]) for item in results
                           if item.memory_id.startswith("hubraw:"))
    return results
