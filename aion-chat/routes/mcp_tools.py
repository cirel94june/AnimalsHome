"""MCP 工具页：小猫自己接 MCP，所有 AI 都能去逛。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

import mcp_outings
import mcp_policy
import mcp_service_catalog as service_catalog
from config import BASE_DIR

router = APIRouter()
log = logging.getLogger("mcp_tools")
_running: set[tuple[str, str]] = set()
_out_now: set[str] = set()  # 正在外面的 AI：页面、聊天、自主活动共用
_tasks: set[asyncio.Task] = set()
_active_places: dict[str, str] = {}


def _actors_info() -> list[dict]:
    import actors
    return [{"id": a["id"], "name": a["name"], "tool_model": mcp_outings.tool_model_for(a["id"])}
            for a in actors.list_actors(include_disabled=False)]


@router.get("/mcp-tools")
async def mcp_tools_page():
    return FileResponse(BASE_DIR / "static" / "mcp-tools.html", headers={"Cache-Control": "no-cache"})


@router.get("/api/mcp-tools")
async def api_list():
    return {"tools": mcp_outings.list_tools(), "actors": _actors_info()}


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(400, "格式不正确")
    if not isinstance(data, dict):
        raise HTTPException(400, "格式不正确")
    return data


@router.post("/api/mcp-tools")
async def api_add(request: Request):
    try:
        return mcp_outings.save_tool(await _body(request))
    except ValueError as error:
        raise HTTPException(400, str(error))


@router.put("/api/mcp-tools/{name}")
async def api_update(name: str, request: Request):
    try:
        return mcp_outings.save_tool(await _body(request), original_name=name)
    except ValueError as error:
        raise HTTPException(400, str(error))


@router.delete("/api/mcp-tools/{name}")
async def api_delete(name: str):
    from mcp_client import mcp_manager
    if mcp_manager.is_connected(name):  # 娱乐室里连着的话先断开
        await mcp_manager.disconnect(name)
    if not mcp_outings.delete_tool(name):
        raise HTTPException(404, "没有这个工具")
    return {"ok": True}


@router.post("/api/mcp-tools/{name}/test")
async def api_test(name: str):
    try:
        return await mcp_outings.test_tool(name)
    except ValueError as error:
        raise HTTPException(404, str(error))
    except Exception as error:  # 连不上：把原因告诉页面（test_tool 已遮过钥匙，这里再过一遍）
        return {"ok": False, "error": mcp_outings.redact_everything(str(error))[:300] or type(error).__name__}


@router.get("/api/account-opening")
async def api_account_overview():
    import account_opening
    return account_opening.overview()


@router.post("/api/account-opening/{site}")
async def api_open_account(site: str, request: Request):
    """小猫点「开户」。手动读请求体：校验失败时密码不会被框架原样回传。"""
    import account_opening
    opener = account_opening.SITES.get(site)
    if not opener:
        raise HTTPException(404, "这个地方还不能开户")
    data = await _body(request)
    try:
        return {"ok": True, **await opener(str(data.get("actor") or ""), data.get("username"), data.get("password"))}
    except account_opening.OpeningError as error:
        raise HTTPException(400, str(error))


async def go_out(actor: str, name: str, purpose: str = "", source: str = "auto", reply_room: str = "",
                 wake: str = "") -> dict:
    """出门逛一趟：见闻发到 TA 的私聊（群里叫去的回那个群），并记一条自主活动日志。
    页面、聊天、自主活动都走这里：同一位 AI 同时只能出门一趟，锁放在这一层。"""
    import aisay_accounts
    if aisay_accounts.is_managing(actor):
        return {"ok": False, "error": "TA 正在办理账号"}
    if actor in _out_now:
        return {"ok": False, "error": "TA 已经在外面了"}
    _out_now.add(actor)
    _active_places[actor] = name
    trip = mcp_outings.trip_started(actor, name, source)
    try:
        extra = {"wake": wake} if wake else {}  # 平常出门的调用形状不变
        result = await _go_out(actor, name, purpose, reply_room, **extra)
        mcp_outings.trip_finished(trip, "ok" if result.get("ok") else "failed", result.get("counts"))
        return result
    except BaseException:
        mcp_outings.trip_finished(trip, "cancelled")
        raise
    finally:
        _out_now.discard(actor)
        _active_places.pop(actor, None)


async def _say_it(actor: str, text: str, reply_room: str) -> dict | None:
    """群里叫去的回群里说（11-06 小猫）。群没了或发不出去，退回私聊，话不能丢。"""
    import autonomy
    if reply_room:
        try:
            from routes.chatroom import _save_msg
            return await _save_msg(reply_room, actor, text, auto_tts=False)
        except Exception as error:
            log.warning("[MCP] %s 回群里没发出去，改发私聊：%s", actor, type(error).__name__)
    return await autonomy._save_private_message(actor, text, force_private=True)


async def _go_out(actor: str, name: str, purpose: str, reply_room: str = "", *, wake: str = "") -> dict:
    import autonomy
    label = autonomy._actor_label(actor)
    try:
        result = await mcp_outings.run_outing(actor, name, purpose=purpose, **({"wake": wake} if wake else {}))
    except Exception as error:
        reason = mcp_outings.redact_everything(str(error))[:300] or type(error).__name__  # 先遮后截
        log.warning("[MCP] %s 去 %s 没成功：%s", actor, name, reason)
        event = await autonomy.append_idle_event(
            actor, "mcp_outing", f"{label}想去「{name}」，但没去成", reason,
            target_type="mcp", target_id=name,
        )
        return {"ok": False, "error": reason, "event": event}
    message = await _say_it(actor, result["summary"], reply_room)
    event = await autonomy.append_idle_event(
        actor, "mcp_outing", f"{label}去「{name}」逛了一趟", result["summary"][:300],
        target_type="mcp", target_id=name,
        result_type="message" if message else "", result_id=(message or {}).get("id", ""),
        metadata={"actions": result["actions"][:12], "model": result["model"], "counts": result.get("counts")},
    )
    return {"ok": True, "message": message, "event": event, "counts": result.get("counts")}


def start_outing(actor: str, name: str, purpose: str, source: str, reply_room: str = "") -> bool:
    """放到后台去，不占着聊天。TA 已经在外面就返回 False。"""
    import aisay_accounts
    if aisay_accounts.is_managing(actor) or actor in _out_now or any(key[0] == actor for key in _running):
        return False
    key = (actor, name)
    _running.add(key)

    async def run():
        try:
            result = await go_out(actor, name, purpose, source=source, reply_room=reply_room)
            if source in ("chat", "page") and not result.get("ok"):
                await _tell_she_did_not_make_it(actor, name, result.get("error") or "", reply_room)
        finally:
            _running.discard(key)

    task = asyncio.create_task(run())
    _tasks.add(task)  # 保留引用，避免后台任务被回收
    task.add_done_callback(_tasks.discard)
    return True


async def _tell_she_did_not_make_it(actor: str, name: str, reason: str, reply_room: str = "") -> None:
    """聊天里说了要去，没去成要说一声：原来只写自主活动记录，她看不到。"""
    try:
        await _say_it(actor, f"（我想去「{name}」，但没去成：{reason[:120]}）", reply_room)
    except Exception as error:
        log.warning("[MCP] %s 没去成的提示没发出去：%s", actor, type(error).__name__)


async def process_outing_commands(text: str, actor: str, *, allowed: bool = True, notify=None, reply_room: str = "") -> str:
    """从正式回复里取出 [出门:地方:想做什么]，从正文去掉，开始出门。一条回复最多一个。
    allowed=False（系统叫醒、环境音、AI 之间接话）只清除不执行。"""
    if not text or "出门" not in text:
        return text
    match = mcp_policy.OUTING_CMD_PATTERN.search(text)
    if not match:
        return text
    clean = mcp_policy.OUTING_CMD_PATTERN.sub("", text).strip()
    from capabilities import is_capability_enabled
    if not allowed or not is_capability_enabled("mcp_chat"):
        return clean
    message = _begin_outing(actor, match.group(1), match.group(2) or "", reply_room)
    if notify and message:
        try:
            await notify(message)
        except Exception as error:
            log.warning("[MCP] 出门提示没发出去：%s", type(error).__name__)
    return clean


def _begin_outing(actor: str, wanted: str, purpose: str, reply_room: str = "") -> str:
    import autonomy
    label = autonomy._actor_label(actor)
    server, state = mcp_outings.resolve_service(actor, wanted)
    if not server:
        if state == "ambiguous":
            return f"{label}想去「{wanted[:40]}」，但有多个可用账号，需要先在工具管理中确认"
        if state == "disabled":
            return f"{label}想去「{wanted[:40]}」，但自己的可用账号未启用"
        return f"{label}想出门，但不认识「{wanted[:40]}」这个地方"
    place = server["name"]
    display = service_catalog.service_name(server)
    if not mcp_outings.tool_model_for(actor):
        return f"{label}想去「{place}」，但还没有能出门的模型"
    if not start_outing(actor, place, purpose[:200], "chat", reply_room):
        return f"{label}已经在外面了，这次没去「{place}」"
    return f"🚪 {label}去「{display}」了，回来会在{'这里' if reply_room else '私聊里'}讲"


@router.post("/api/mcp-tools/{name}/outing")
async def api_outing(name: str, request: Request):
    data = await _body(request)
    actor = str(data.get("actor") or "")
    if actor not in {a["id"] for a in _actors_info()}:
        raise HTTPException(400, "没有这位 AI")
    if not any(p["name"] == name for p in mcp_outings.places_for(actor, autonomy_only=False)):
        raise HTTPException(400, "这位 AI 不能去这个地方（工具未启用或没勾选 TA）")
    if not mcp_outings.tool_model_for(actor):
        raise HTTPException(400, "这位 AI 还没有能出门的模型（相遇卡里选一条线路）")
    if not start_outing(actor, name, str(data.get("purpose") or "")[:200], "page"):
        raise HTTPException(409, "TA 已经在外面了")
    return {"started": True}


@router.get("/api/mcp-services")
async def api_services():
    """Owner-facing service directory; never returns URLs, credentials or other account secrets."""
    import aisay_accounts
    actors = _actors_info()
    servers = mcp_outings._cfg()["servers"]
    services = []
    for label, rows in service_catalog.groups(servers).values():
        members = []
        for actor in actors:
            aid = actor["id"]
            server, state = service_catalog.select(rows, aid)
            if state == "ready" and not actor["tool_model"]:
                state = "no_model"
            busy = aid in _out_now or any(k[0] == aid for k in _running)
            identity = aisay_accounts.cached_status(aid) if label=="AISay" else None
            members.append({"id": aid, "name": actor["name"], "state": state,
                            "account_status": identity,
                            "scope": ("personal" if set(server.get("actors") or []) == {aid} else "shared") if server else None,
                            "busy": busy,
                            "playing_here": any(r["name"] == _active_places.get(aid) for r in rows) or any(k[0] == aid and any(r["name"] == k[1] for r in rows) for k in _running)})
        services.append({"name": label, "members": members})
    return {"services": services,
            "recent": mcp_outings.recent_service_trips(servers, {a["id"] for a in actors})}


@router.post("/api/mcp-services/{service}/outing")
async def api_service_outing(service: str, request: Request):
    data = await _body(request)
    actor = str(data.get("actor") or "")
    if actor not in {a["id"] for a in _actors_info()}:
        raise HTTPException(400, "没有这位 AI")
    server, state = mcp_outings.resolve_service(actor, service, legacy=False)
    if not server:
        raise HTTPException(400, {"missing":"没有可用账号","disabled":"账号未启用","ambiguous":"多个账号，需要先确认"}.get(state,"服务不可用"))
    if not mcp_outings.tool_model_for(actor):
        raise HTTPException(400, "这位 AI 还没有能出门的模型")
    if not start_outing(actor, server["name"], str(data.get("purpose") or "")[:200], "page"):
        raise HTTPException(409, "TA 已经在外面了")
    return {"started": True}


def _account_request(request: Request):
    # Require explicit same-origin browser action; no chat/agent or borrowed-tool route.
    if request.headers.get("x-animalshome-account") != "owner-action":
        raise HTTPException(403,"请从娱乐室账号页面操作")
    origin=request.headers.get("origin","")
    if origin and origin not in ("https://"+request.headers.get("host",""),"http://"+request.headers.get("host","")):
        raise HTTPException(403,"请求来源不正确")
    if request.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,"请求来源不正确")


async def _account_owner(request: Request):
    # Actual credential changes require the verified owner-only Cloudflare
    # application, not merely a localhost call or a device tracking cookie.
    import cf_access
    cfg=cf_access.settings()
    headers=dict(request.headers)
    if not cfg or headers.get("origin")!="https://"+cfg["host"] or headers.get("host","").split(":")[0].lower()!=cfg["host"]:
        raise HTTPException(403,"请从已登录的家庭公网入口办理账号")
    token=cf_access._token_from(headers)
    claims=await cf_access.verify_claims(token,cfg) if token else None
    if not claims or not claims.get("email") or cf_access.is_service_token(claims):
        raise HTTPException(403,"请先登录家庭主人入口")


@router.post("/api/mcp-accounts/aisay/{actor}/check")
async def api_aisay_check(actor: str, request: Request):
    import aisay_accounts
    _account_request(request)
    try:
        result=await aisay_accounts.check(actor)
        return JSONResponse(result,headers={"Cache-Control":"no-store"})
    except aisay_accounts.AccountError as error:
        raise HTTPException(400,str(error))


@router.post("/api/mcp-accounts/aisay/{actor}/{action}")
async def api_aisay_authorize(actor: str, action: str, request: Request):
    import aisay_accounts
    _account_request(request)
    await _account_owner(request)
    if actor in _out_now or any(k[0]==actor for k in _running):
        raise HTTPException(409,"TA 正在外面，回来后再办理账号")
    data=await _body(request)
    try:
        result=await aisay_accounts.authorize(actor,action,data)
        return JSONResponse(result,headers={"Cache-Control":"no-store"})
    except aisay_accounts.AccountError as error:
        raise HTTPException(400,str(error))
