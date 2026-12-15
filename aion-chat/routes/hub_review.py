"""家里的记忆 · 待确认：小猫审批 Memory Hub 先记下或等她点头的记忆（Hub #150，接口说明第 8 节）。

- 审批只认主人钥匙（MEMORY_HUB_OWNER_SECRET），只在服务器这边带上，网页拿不到。共用钥匙 Hub 会回 403。
- 数字和小红点用 /api/proposals/summary，共用钥匙就能读。
- 返回码按接口说明分开处理：409 要她刷新、200 带 error 也是失败、503 再点一次。
- 这些接口给小猫的页面用，不进任何 AI 的能力里。
"""

from __future__ import annotations

import os
import re
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import memory_hub_bridge

router = APIRouter(prefix="/api/hub-review", tags=["hub-review"])

_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
_ITEM_FIELDS = ("id", "content", "proposed_room", "proposer_ai_id", "owner_ai", "category", "triage_reason",
                "evidence_excerpt", "verified_quote", "event_date", "created_at", "status", "applied_memory_id")
_TARGET_FIELDS = ("id", "content", "room", "status", "updated_at", "same_scope")
_GOV_COUNTS = ("saved_optional", "saved_conflict_evidence", "saved_needs_check",
               "pending_existing_auto_route", "pending_evidence", "held_evidence",
               "promotion_failed", "legacy_or_unknown_protocol")
_GUIDANCE_ACTIONS = {"approve", "reject", "approve_edit", "approve_retire_selected",
                     "seen", "seen_edit", "seen_retire", "seen_retire_selected",
                     "defer", "resume"}


def _count(value):
    return type(value) is int and value >= 0


def _governance(raw):
    if not isinstance(raw, dict) or raw.get("version") != 1:
        return None
    counts = raw.get("counts")
    keys = ("total", "optional_evidence", "operational_checks", "unclassified_pending",
            "routine_owner_required")
    if (not isinstance(counts, dict) or any(not _count(counts.get(k)) for k in _GOV_COUNTS)
            or any(not _count(raw.get(k)) for k in keys)):
        return None
    if raw["total"] != sum(counts[k] for k in _GOV_COUNTS):
        return None
    out = {"version": 1, "counts": {k: counts[k] for k in _GOV_COUNTS},
           **{k: raw[k] for k in keys}}
    # Optional, aggregate-only maintenance diagnostic. Never relay error
    # text, proposal IDs or arbitrary keys from the upstream service.
    failure_keys = ("target_drifted", "snapshot_invalid", "missing_snapshot",
                    "unsupported_action", "database_busy", "transport_error", "unknown")
    failures = raw.get("failure_reasons")
    if (isinstance(failures, dict) and all(_count(failures.get(k)) for k in failure_keys)
            and sum(failures[k] for k in failure_keys) == counts["promotion_failed"]):
        out["failure_reasons"] = {k: failures[k] for k in failure_keys}
    return out


def _guidance(raw):
    if not isinstance(raw, dict) or raw.get("version") != 1:
        return None
    if not isinstance(raw.get("actions"), list):
        return None
    out = _pick(raw, ("version", "request_state", "verified_quote", "saved_state",
                      "reason", "question", "if_deferred", "edit_limitation"))
    out["actions"] = [_pick(a, ("id", "label", "effect")) for a in raw["actions"]
                      if isinstance(a, dict) and a.get("id") in _GUIDANCE_ACTIONS]
    pref = raw.get("decision_preference")
    if (isinstance(pref, dict) and isinstance(pref.get("revision"), str)
            and re.fullmatch(r"[0-9a-f]{64}", pref["revision"])
            and type(pref.get("deferred")) is bool
            and pref.get("action") == ("resume" if pref["deferred"] else "defer")):
        out["decision_preference"] = _pick(pref, ("revision", "deferred", "scope", "action",
                                                  "label", "effect"))
    return out


def _hub(owner: bool) -> tuple[str, dict[str, str]]:
    cfg = memory_hub_bridge.load_config()
    if not memory_hub_bridge._is_active(cfg):
        raise HTTPException(503, "还没接上 Memory Hub")
    base = str(cfg["url"]).rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    if owner:
        key = os.environ.get("MEMORY_HUB_OWNER_SECRET", "").strip()
        if not key:
            raise HTTPException(503, "服务器上还没配主人钥匙，审批用不了")
        cfg = {**cfg, "token": key, "headers": {k: v for k, v in (cfg.get("headers") or {}).items()
                                                if str(k).lower() != "authorization"}}
    return base, memory_hub_bridge._headers(cfg)


async def _send(method: str, path: str, *, owner: bool, **kwargs) -> tuple[int, Any]:
    base, headers = _hub(owner)
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.request(method, base + path, headers=headers, **kwargs)
    except httpx.HTTPError as error:
        raise HTTPException(502, f"连不上 Memory Hub（{type(error).__name__}）")
    try:
        data = response.json()
    except ValueError:
        data = None
    if (response.status_code == 503 and isinstance(data, dict)
            and data.get("mode") == "raw_capture_only"):
        raise HTTPException(503, "记忆库处于紧急保护模式：查询和修改暂时暂停，已有记忆未被此操作删除。恢复后再试。")
    return response.status_code, data


def _detail(data: Any) -> str:
    detail = data.get("detail") if isinstance(data, dict) else ""
    return str(detail)[:200] if isinstance(detail, str) else ""


def _hub_names() -> dict[str, str]:
    try:
        import actors
        return {str(a.get("memory_hub") or "").lower(): a.get("name") or a["id"]
                for a in actors.list_actors(include_disabled=True) if a.get("memory_hub")}
    except Exception:
        return {}


def _pick(item: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: item.get(key) for key in fields if key in item} if isinstance(item, dict) else {}


@router.get("/summary")
async def summary():
    status, data = await _send("GET", "/api/proposals/summary", owner=False)
    if (status != 200 or not isinstance(data, dict) or data.get("error")
            or not _count(data.get("waiting")) or not _count(data.get("review_after"))):
        raise HTTPException(502, "读不到待确认的数量")
    result = {key: data.get(key) for key in ("waiting", "review_after", "oldest_at")}
    governance = _governance(data.get("governance"))
    if governance is not None:
        result["governance"] = governance
    return result


@router.get("/list")
async def list_items(status: Literal["pending", "review_after", "promotion_failed"] = "pending", page: int = 1):
    code, data = await _send("GET", "/api/proposals", owner=True,
                             params={"status": status, "page": max(1, int(page)), "per_page": 50})
    if code == 403:
        raise HTTPException(502, "Hub 不认这把主人钥匙，要在服务器上检查")
    if code != 200 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise HTTPException(502, "读不到待确认的记忆")
    if (data.get("error") or data.get("owner_only") or not _count(data.get("total"))
            or data.get("page") != max(1, page) or (not data["items"] and data["total"] > (max(1,page)-1)*50)
            or any(not isinstance(row,dict) or not row.get("id") or not row.get("content") for row in data["items"])):
        raise HTTPException(502, "记录不完整，请稍后刷新")
    names = _hub_names()
    items = []
    for raw in data["items"]:
        item = _pick(raw, _ITEM_FIELDS)
        hub_id = str(item.get("proposer_ai_id") or item.get("owner_ai") or "")
        item["who"] = names.get(hub_id.lower(), hub_id)  # 页面上显示名字，不显示 Hub 编号
        targets = raw.get("conflict_targets") if isinstance(raw, dict) else None
        item["conflict_targets"] = [_pick(t, _TARGET_FIELDS) for t in targets or [] if isinstance(t, dict)]
        guidance = _guidance(raw.get("review_guidance")) if isinstance(raw, dict) else None
        if guidance is not None:
            item["review_guidance"] = guidance
        items.append(item)
    return {"total": data.get("total"), "page": data.get("page"), "items": items}


class RetireTarget(BaseModel):
    id: str = Field(max_length=120)
    updated_at: str = Field(max_length=80)


class Review(BaseModel):
    action: Literal["approve", "reject", "seen"]
    content: str = Field(default="", max_length=2000)
    reject_reason: str = Field(default="", max_length=300)
    retire: bool = False
    retire_ids: list[RetireTarget] = Field(default_factory=list, max_length=20)


@router.post("/{proposal_id}")
async def review(proposal_id: str, body: Review):
    if not _ID.match(proposal_id or ""):
        raise HTTPException(400, "编号不对")
    payload: dict[str, Any] = {"action": body.action}
    if body.content.strip():
        payload["content"] = body.content.strip()
    if body.action == "reject":
        payload["reject_reason"] = body.reject_reason.strip()
    if body.retire:
        payload["retire"] = True
    if body.retire_ids:
        payload["retire_ids"] = [{"id": t.id, "updated_at": t.updated_at} for t in body.retire_ids]  # 原样带页面上的版本
    code, data = await _send("POST", f"/api/proposals/{quote(proposal_id, safe='')}/review", owner=True, json=payload)
    if code == 200:
        if not isinstance(data, dict):
            raise HTTPException(502, "Hub 的回应看不懂，这次不算保存")
        error = data.get("error")
        if error:  # 200 里带 error 也是失败
            if error == "legacy_operator_only":
                raise HTTPException(422, "这条要在服务器上处理")
            raise HTTPException(422, f"没保存：{str(error)[:120]}")
        expected = {"approve":"approved", "reject":"rejected",
                    "seen":"retired" if body.retire else "seen"}[body.action]
        actual = data.get("proposal_status") or data.get("status")
        # A fresh rejection returns only status. All other receipts identify the proposal.
        if (actual != expected or data.get("ok") is False or data.get("conflict")
                or data.get("proposal_id", proposal_id) != proposal_id
                or (body.action != "reject" and data.get("proposal_id") != proposal_id)
                or (body.action != "reject" and not data.get("id"))):
            raise HTTPException(502, "未收到匹配的处理结果，请先刷新核对")
        return {"ok": True, "already": data.get("already") is True, "status": actual}
    if code == 409:
        raise HTTPException(409, "这条刚被改过或正在处理，刷新一下再看")
    if code == 503:
        raise HTTPException(503, "这次没保存，再点一次")
    if code == 404:
        raise HTTPException(404, "Hub 里没有这条了，刷新一下")
    if code == 400:
        raise HTTPException(400, _detail(data) or "请求不对")
    if code == 403:
        raise HTTPException(502, "Hub 不认这把主人钥匙，要在服务器上检查")
    raise HTTPException(502, f"Memory Hub 返回错误（{code}），这次不算保存")

_LIBRARY_FIELDS = ("id","content","room","layer","owner_ai","source_ai","member","status",
                   "created_at","updated_at","event_date","event_at","info_type","task_kind",
                   "resolution","resolved","provenance_type","subject_id","version","editable",
                   "can_reopen","available","memory_id","note","source_status","saved_at","edited_at")


def _library_item(raw, names):
    item = _pick(raw, _LIBRARY_FIELDS)
    if not item:
        return None
    item["who"] = names.get(str(item.get("member") or "").lower(), item.get("member") or "")
    return item


@router.get("/keepsake/{member}/{kid}")
async def keepsake_detail(member: str, kid: str):
    # Same owner-only proxy as the library. No model-supplied URL or credentials.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,72}",member) or not re.fullmatch(r"[A-Za-z0-9_-]{1,72}",kid):
        raise HTTPException(400,"珍藏编号无效")
    code, data = await _send("POST","/api/memory/member-keepsakes",owner=True,
                             json={"actor":member,"scene":"private","action":"list"})
    if code != 200 or not isinstance(data,dict) or not isinstance(data.get("items"),list):
        raise HTTPException(502,"暂时读不到珍藏")
    row = next((r for r in data["items"] if isinstance(r,dict) and r.get("id")==kid),None)
    if row is None:
        raise HTTPException(404,"这件珍藏已取消或不存在")
    item = {"id":kid,"member":member,"available":row.get("available") is True}
    if item["available"]:
        item.update(_pick(row,("content","note","saved_at","edited_at","source_status")))
    return {"item":_library_item(item,_hub_names())}


@router.get("/library")
async def library(view: Literal["todos","keepsakes","about"], actor: str = "all",
                  status: Literal["open","closed","current","history","all"] = "open",
                  page: int = 1, query: str = ""):
    if not _ID.fullmatch(actor or "") or not 1 <= page <= 10000 or len(query) > 120:
        raise HTTPException(400, "查询条件不对")
    code, data = await _send("GET", "/api/memory/owner-library", owner=True,
                            params={"view":view,"actor":actor,"status":status,"page":page,
                                    "per_page":20,"query":query})
    if code == 404:
        raise HTTPException(503, "当前 Hub 尚未支持新版记忆管理")
    if (code != 200 or not isinstance(data, dict) or data.get("version") != 1
            or data.get("view") != view or not isinstance(data.get("items"), list)
            or not isinstance(data.get("members"), list) or not _count(data.get("total"))
            or data.get("page") != page or data.get("per_page") != 20):
        raise HTTPException(502, "暂时读不到记忆管理记录")
    if (data.get("error") or not data["members"] or type(data["version"]) is not int
            or any(not isinstance(m, str) or not _ID.fullmatch(m) for m in data["members"])
            or (not data["items"] and data["total"] > (page-1)*20)
            or any(not isinstance(i,dict) or not i.get("id")
                   or not (i.get("content") or (view == "keepsakes" and i.get("available") is False))
                   for i in data["items"])):
        raise HTTPException(502, "记忆管理记录不完整")
    names = _hub_names()
    members = [{"id":m,"name":names.get(m.lower(),m)} for m in data["members"]
               if isinstance(m,str) and _ID.fullmatch(m)]
    items = [_library_item(row,names) for row in data["items"] if isinstance(row,dict)]
    out = {"version":1,"view":view,"page":page,"per_page":20,"total":data["total"],
           "members":members,"items":[item for item in items if item]}
    if view == "about" and data.get("coverage") == "explicit_subject_only":
        out["coverage"] = "explicit_subject_only"
    if view == "keepsakes":
        quotas = data.get("quotas")
        if not isinstance(quotas,list):
            raise HTTPException(502, "读不到珍藏容量")
        out["quotas"] = [_pick(q,("member","used","limit","remaining")) for q in quotas
                         if isinstance(q,dict) and all(_count(q.get(k)) for k in ("used","limit","remaining"))]
        if not quotas or len(out["quotas"]) != len(quotas) or any(not q.get("member") for q in out["quotas"]):
            raise HTTPException(502, "珍藏容量信息不完整")
        for q in out["quotas"]:
            q["who"] = names.get(str(q.get("member") or "").lower(),q.get("member") or "")
    return out


class TodoChange(BaseModel):
    action: Literal["complete","reopen","pause","cancel","edit"]
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    content: str | None = Field(default=None,max_length=4000)
    event_date: str | None = Field(default=None,max_length=10)


@router.post("/todo/{memory_id}")
async def todo_change(memory_id: str, body: TodoChange):
    if not _ID.fullmatch(memory_id or ""):
        raise HTTPException(400, "编号不对")
    if body.action != "edit" and (body.content is not None or body.event_date is not None):
        raise HTTPException(400, "只有修改操作可以改变细节")
    code, data = await _send("POST",f"/api/memory/owner-todos/{quote(memory_id,safe='')}",
                            owner=True,json=body.model_dump(exclude_none=True))
    item = data.get("item") if isinstance(data,dict) else None
    expected = {"complete":"done","pause":"paused","cancel":"dropped","reopen":""}
    if (code == 200 and isinstance(data,dict) and data.get("status") == "saved"
            and not data.get("error") and isinstance(item,dict) and item.get("id") == memory_id
            and isinstance(item.get("version"),str) and re.fullmatch(r"[0-9a-f]{64}",item["version"])
            and ((body.action == "edit" and (body.content is None or item.get("content") == body.content.strip())
                  and (body.event_date is None or item.get("event_date") == body.event_date))
                 or (body.action != "edit" and item.get("resolution") == expected[body.action]
                 and item.get("resolved") is (body.action != "reopen")))):
        return {"ok":True,"item":_library_item(item,_hub_names())}
    if code == 409:
        raise HTTPException(409,"待办已经变化或受保护，请刷新")
    if code in (404,503):
        raise HTTPException(503,"当前 Hub 尚不支持此操作，或索引暂不可用")
    raise HTTPException(502,"没有确认修改成功")


class DecisionPreference(BaseModel):
    action: Literal["defer", "resume"]
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/{proposal_id}/decision-preference")
async def decision_preference(proposal_id: str, body: DecisionPreference):
    if not _ID.fullmatch(proposal_id or ""):
        raise HTTPException(400, "编号不对")
    code, data = await _send(
        "POST", f"/api/proposals/{quote(proposal_id, safe='')}/decision-preference",
        owner=True, json=body.model_dump())
    if (code == 200 and isinstance(data, dict) and not data.get("error")
            and data.get("status") in ("saved", "unchanged")
            and data.get("deferred") is (body.action == "defer")):
        return {"ok": True, "deferred": data["deferred"]}
    if code == 409:
        raise HTTPException(409, "问题或旧版本已经变化，请刷新")
    if code == 404:
        raise HTTPException(503, "当前 Hub 尚不支持暂缓，或记录已变化；请刷新")
    raise HTTPException(502, "暂缓偏好没有确认保存")
