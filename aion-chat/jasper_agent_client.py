"""Local native Agent client for Home. No fallback or automatic retries."""
import asyncio
import json

SOCKET="/run/jasper-agy-agent.sock"
ALLOWED={"status","enable","disable","reset","turn","chat"}
MAX_REPLY=512*1024

class NativeUnavailable(RuntimeError):
    pass

async def request(op, *, origin="home", request_id=None, text=None, family_room=None, lookup=None):
    if op not in ALLOWED or origin not in ("home","tg"):
        raise ValueError("invalid native operation")
    data={"op":op}
    if op!="status":
        data.update(actor="jasper",scope="private",origin=origin,owner_verified=True)
    if family_room is not None:
        import hashlib
        if op != "chat" or origin != "home" or not valid_family_room(family_room):
            raise ValueError("invalid_native_family_scope")
        data.update(scope="home_family", room_key=hashlib.sha256(family_room.encode("utf-8")).hexdigest())
    if op in ("turn","chat"):
        data.update(request_id=request_id,text=text)
    if lookup is not None:
        if op != "chat" or origin != "home" or not callable(lookup):
            raise ValueError("invalid_memory_callback")
        data["memory_tools"] = True
    writer=None
    async def once():
        nonlocal writer
        reader,writer=await asyncio.open_unix_connection(SOCKET,limit=MAX_REPLY)
        writer.write((json.dumps(data,ensure_ascii=False)+"\n").encode())
        await writer.drain()
        searches = 0
        while True:
            raw=await reader.readline()
            if not raw.endswith(b"\n") or len(raw)>MAX_REPLY:
                raise ValueError()
            result=json.loads(raw)
            if not isinstance(result,dict) or result.get("type") != "memory_search":
                break
            query = result.get("query")
            rid = result.get("id")
            if (lookup is None or set(result) != {"type","id","query"}
                    or type(rid) is not int or rid != searches+1 or searches >= 2
                    or not valid_memory_query(query)):
                raise ValueError("invalid_memory_callback")
            searches += 1
            try:
                found = await asyncio.wait_for(lookup(query.strip()), 15)
                if not isinstance(found,str) or len(found)>8000:
                    raise ValueError()
            except Exception:
                found = "记忆查询暂不可用，不能据此认定没有这段经历。"
            writer.write((json.dumps({"type":"memory_result","id":rid,"text":found},ensure_ascii=False)+"\n").encode())
            await writer.drain()
        if not isinstance(result,dict) or type(result.get("ok")) is not bool:
            raise ValueError()
        # Do not expose private runtime metadata to either surface.
        if result["ok"]:
            if op in ("turn","chat"):
                if not isinstance(result.get("text"),str) or not result["text"].strip() or result.get("stopReason")!="end_turn":
                    raise ValueError()
                return {"ok":True,"text":result["text"],"stopReason":"end_turn"}
            if result.get("state") not in ("enabled","disabled"):
                raise ValueError()
            return {"ok":True,"state":result["state"],"busy":bool(result.get("busy")),"reset_required":bool(result.get("reset_required"))}
        return {"ok":False,"error":result.get("error") if isinstance(result.get("error"),str) and result.get("error") in {
            "agent_disabled","agent_busy","already_claimed","session_reset_required","owner_private_jasper_only","invalid_request","invalid_turn","native_turn_unconfirmed","request_unconfirmed"
        } else "native_turn_unconfirmed"}
    try:
        return await asyncio.wait_for(once(),185 if op in ("turn","chat") else 8)
    except FileNotFoundError:
        if op=="status": return {"ok":True,"state":"offline","busy":False,"reset_required":False}
        raise NativeUnavailable("native_service_offline") from None
    except (OSError,ValueError,asyncio.TimeoutError):
        raise NativeUnavailable("native_request_unconfirmed") from None
    finally:
        if writer is not None:
            writer.close()
            try: await asyncio.wait_for(writer.wait_closed(),1)
            except (OSError,asyncio.TimeoutError): pass


# Foreground private chat routing is an owner choice, independent of the
# original seat model.  Ordinary settings updates cannot set this field.
HOME_ROUTE_KEY = "jasper_native_home_private"

def home_selected():
    from config import SETTINGS
    return SETTINGS.get(HOME_ROUTE_KEY) is True

def set_home_selected(enabled):
    from config import SETTINGS, save_settings
    if type(enabled) is not bool:
        raise ValueError("invalid_route")
    previous = SETTINGS.get(HOME_ROUTE_KEY)
    SETTINGS[HOME_ROUTE_KEY] = enabled
    try:
        save_settings(SETTINGS)
    except Exception:
        if previous is None:
            SETTINGS.pop(HOME_ROUTE_KEY, None)
        else:
            SETTINGS[HOME_ROUTE_KEY] = previous
        raise

def valid_family_room(room_id):
    return isinstance(room_id, str) and 0 < len(room_id) <= 200 and not room_id.startswith("billiards_")

async def authorize_home(request, actor, *, attachments=None, family_room=None):
    """Only an independently authenticated owner may spend the native allowance."""
    if actor != "ai3" or not home_selected():
        return False
    if family_room is not None and not valid_family_room(family_room):
        return False
    from fastapi import HTTPException
    from routes.tg_shared_owner import _owner
    if request is None:
        raise HTTPException(403, "请从主人登录的家庭网页发起原生聊天")
    await _owner(request, write=True)
    if attachments and family_room is None:
        raise HTTPException(400, "原生 AGY 私聊目前仅支持文字；图片请明确切回原口粮")
    return True

def home_prompt(messages, *, family_room=None):
    """Render actual text context once, preserving role, no silent truncation."""
    lines, receipts = [], []
    for m in messages:
        kind = m.get("_context")
        # Native pilot does not execute Home actions or paid follow-up turns.
        if kind == "abilities" or (m.get("role") == "assistant" and lines and lines[-1] == "[能力暂不接入]"):
            if kind == "abilities": lines.append("[能力暂不接入]")
            continue
        content = m.get("content")
        if not isinstance(content, str) or m.get("attachments"):
            raise NativeUnavailable("原生 AGY 目前仅支持文字上下文，未自动换粮")
        role = m.get("role")
        if role not in ("user", "assistant", "system"):
            raise NativeUnavailable("原生 AGY 上下文角色不明")
        lines.append(f"[{role}]\n{content}")
        for receipt in getattr(content, "_memory_hub_receipts", ()):
            expected = receipt.get("expected_text")
            if isinstance(expected, str) and expected and expected in content:
                receipts.append(receipt)
    prompt = "以下是家庭系统提供的狗蛋身份和真实对话背景。按角色自然接最后一轮，仅返回狗蛋的文字回复，不输出工具/动作指令。\n\n" + "\n\n".join(lines)
    if family_room is not None:
        if not valid_family_room(family_room):
            raise NativeUnavailable("native_scope_denied")
        prompt = "[当前场景：Home 家庭群] 只接当前群的话，不替小猫公开敏感私事，不逐字转述私聊，不使用 @ 指令触发新回复。\n\n" + prompt
    if not lines or len(prompt.encode("utf-8")) > 131072:
        raise NativeUnavailable("原生 AGY 上下文太长，未截断或自动换粮")
    return prompt, receipts

def valid_memory_query(query):
    return isinstance(query, str) and 0 < len(query.strip()) <= 80 and len(query) <= 80 and all(ord(ch)>=32 for ch in query)


async def home_memory_lookup(query, *, room_id, group, question):
    """Reuse Home's current Hub visibility and capability checks; no legacy fallback."""
    if not home_selected() or not valid_family_room(room_id) or not valid_memory_query(query):
        return "当前记忆查询范围未确认。"
    from capabilities import is_capability_enabled
    if not is_capability_enabled("memory_search"):
        return "当前记忆检索能力已关闭。"
    from active_memory_search import MemorySearchRequest
    from hub_active_search import hub_search_context, KEEPSAKE_HELP, MANAGE_HELP
    result = await hub_search_context("ai3", [MemorySearchRequest(query=query.strip())],
        str(question or "")[:500], scene="private_group" if group else "private", chat_id=room_id)
    if not isinstance(result,str):
        return "跨端记忆暂未连接，不能据此认定没有这段经历。"
    result = "\n".join(line for line in result.splitlines()
        if line not in (KEEPSAKE_HELP,MANAGE_HELP) and not (line.startswith("mem:") and " 可整理版本=" in line))
    return result[:8000]


async def home_chat(messages, request_id, *, family_room=None, room_id=None, question=""):
    if not home_selected():
        raise NativeUnavailable("口粮选择刚刚改变，请重新发送")
    prompt, receipts = home_prompt(messages, family_room=family_room)
    lookup = None
    if room_id is not None:
        if not valid_family_room(room_id) or (family_room is not None and family_room != room_id):
            raise NativeUnavailable("native_scope_denied")
        async def lookup(query):
            return await home_memory_lookup(query, room_id=room_id, group=family_room is not None, question=question)
    result = await request("chat", origin="home", request_id=request_id, text=prompt, family_room=family_room, lookup=lookup)
    if not result.get("ok"):
        raise NativeUnavailable(result.get("error", "native_turn_unconfirmed"))
    return result["text"], receipts
