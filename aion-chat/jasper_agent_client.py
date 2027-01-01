"""Local native Agent client for Home. No fallback or automatic retries."""
import asyncio
import json
import re

SOCKET="/run/jasper-agy-agent.sock"
ALLOWED={"status","enable","disable","reset","turn","chat","activity","models","tg_shared"}
MAX_REPLY=512*1024
MAX_IMAGE_DATA=8*1024*1024  # total base64 payload, protected local socket
MAX_IMAGES=12
# Process-local capability; never derived from model text or a web request.
_VISUAL_MARK=object()
_VISUAL_REFS={
    "manual":r"/screenshots/cam_check_phone_[0-9]{1,20}\.jpg",
    "schedule":r"/screenshots/monitor_scheduled_monitor_[0-9]{1,20}\.jpg",
    "sentinel":r"/screenshots/monitor_phone_wake_[0-9]{1,20}\.jpg",
    "world":r"/uploads/travel/[0-9a-f]{16}\.(?:jpg|png|webp)",
}
def mark_visual(message, kind):
    attachments=message.get("attachments") or []
    if (kind not in _VISUAL_REFS or len(attachments)!=1
        or not re.fullmatch(_VISUAL_REFS[kind],_image_ref(attachments[0]) or "")):
        raise NativeUnavailable("AGY 图片来源未确认")
    message["_agy_visual"]=(_VISUAL_MARK,kind)
    return message

# Queue only selected native Home requests before opening the socket. FIFO lock;
# cancellation while waiting removes the waiter without sending a request.
_HOME_QUEUE=asyncio.Lock()
_HOME_WAITERS=0
MAX_WAITERS=3
QUEUE_WAIT=45


def _validated_turn_usage(usage):
    """Accept only explicit, internally consistent native ACP turn counters."""
    if not isinstance(usage, dict):
        return None
    keys = ("inputTokens", "outputTokens", "cachedReadTokens", "cachedWriteTokens", "totalTokens")
    limit = 9007199254740991
    if any(type(usage.get(k)) is not int or not 0 <= usage[k] <= limit for k in keys):
        return None
    clean = {k: usage[k] for k in keys}
    # AGY's turn total partitions fresh input, cache read/write, and output.
    if clean["totalTokens"] != sum(clean[k] for k in keys[:-1]):
        return None
    if "thoughtTokens" in usage:
        thought = usage["thoughtTokens"]
        if type(thought) is not int or not 0 <= thought <= clean["outputTokens"]:
            return None
        clean["thoughtTokens"] = thought
    return clean


def _record_turn_usage(meta, usage):
    """Use existing per-reply display only; never charge the API usage ledger."""
    import reply_usage
    clean = _validated_turn_usage(usage)
    observed = {}
    if clean is not None:
        observed.update(prompt_tokens=clean["inputTokens"], completion_tokens=clean["outputTokens"],
                        raw={"input_tokens": clean["inputTokens"],
                             "cache_read_input_tokens": clean["cachedReadTokens"],
                             "cache_creation_input_tokens": clean["cachedWriteTokens"]})
        if "thoughtTokens" in clean:
            observed["raw"]["completion_tokens_details"] = {"reasoning_tokens": clean["thoughtTokens"]}
    reply_usage.observe(observed, clean is not None)
    meta["_reply_usage"] = observed["_reply_usage"]


class NativeUnavailable(RuntimeError):
    pass

async def request(op, *, origin="home", request_id=None, text=None, family_room=None, lookup=None, selected_mode=False, images=None, moment_images=False, wake_images=False, visual_images=False, cancel_event=None, shared_model=None, shared_owner=False, dispatch_allowed=None):
    if op not in ALLOWED or origin not in ("home","tg") or (op=="models" and origin!="home"):
        raise ValueError("invalid native operation")
    data={"op":op}
    if op!="status":
        data.update(actor="jasper",scope="private",origin=origin,owner_verified=True)
    shared=op=="tg_shared"
    if shared:
        if origin!="tg" or not valid_model_choice(shared_model) or type(shared_owner) is not bool or not callable(dispatch_allowed) or family_room is not None or lookup is not None:
            raise ValueError("invalid_tg_shared_scope")
        data.update(scope="tg_shared",owner_verified=shared_owner)
    if family_room is not None:
        import hashlib
        if op != "chat" or origin != "home" or not valid_family_room(family_room):
            raise ValueError("invalid_native_family_scope")
        data.update(scope="home_family", room_key=hashlib.sha256(family_room.encode("utf-8")).hexdigest())
    if op in ("turn","chat","activity","tg_shared"):
        data.update(request_id=request_id,text=text)
    if sum(bool(x) for x in (moment_images,wake_images,visual_images))>1:
        raise ValueError("invalid_native_activity")
    if (moment_images or wake_images or visual_images) and (op != "activity" or origin != "home" or not selected_mode or not images):
        raise ValueError("invalid_native_activity_images")
    if images:
        if not selected_mode or not (shared or (origin=="home" and (op=="chat" or moment_images or wake_images or visual_images))):
            raise ValueError("invalid_native_images")
        if len(images)>MAX_IMAGES or sum(len(i["data"]) for i in images)>MAX_IMAGE_DATA:
            raise NativeUnavailable("AGY 本轮图片过多或太大，请分次发送")
        data["images"]=images
    if selected_mode:
        if not shared and (op not in ("chat","activity") or origin != "home" or not home_selected()):
            raise ValueError("invalid_selected_mode")
        data["selected_mode"]=True
        chosen=shared_model if shared else home_model_choice()
        if chosen is not None:
            data["model_choice"]=chosen
    if op=="activity":
        if not selected_mode or origin!="home" or family_room is not None or lookup is not None:
            raise ValueError("invalid_native_activity")
        data.update(scope="home_moments" if moment_images else ("home_wake" if wake_images else ("home_visual" if visual_images else "home_activity")),owner_verified=False)
    if lookup is not None:
        if op != "chat" or origin != "home" or not callable(lookup):
            raise ValueError("invalid_memory_callback")
        data["memory_tools"] = True
    writer=None
    async def once():
        nonlocal writer
        reader,writer=await asyncio.open_unix_connection(SOCKET,limit=MAX_REPLY)
        if shared and dispatch_allowed() is not True:
            raise NativeUnavailable("TG共享选择已变更，本次未发送")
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
            if op=="models":
                models=result.get("models")
                current=result.get("current")
                source=result.get("source")
                if (not isinstance(models,list) or not 1<=len(models)<=200 or not valid_model_choice(current)
                        or source not in ("session","native")):
                    raise ValueError()
                clean=[]
                for row in models:
                    if (not isinstance(row,dict) or set(row)!={"id","name"} or not valid_model_choice(row["id"])
                            or not isinstance(row["name"],str) or not row["name"].strip() or len(row["name"])>200
                            or any(ord(ch)<32 for ch in row["name"]) or any(m["id"]==row["id"] for m in clean)):
                        raise ValueError()
                    clean.append(row)
                return {"ok":True,"models":clean,"current":current,"source":source}
            if op in ("turn","chat","activity","tg_shared"):
                if not isinstance(result.get("text"),str) or not result["text"].strip() or result.get("stopReason")!="end_turn":
                    raise ValueError()
                response = {"ok": True, "text": result["text"], "stopReason": "end_turn"}
                usage = _validated_turn_usage(result.get("usage"))
                if usage is not None:
                    response["usage"] = usage
                return response
            if result.get("state") not in ("enabled","disabled"):
                raise ValueError()
            return {"ok":True,"state":result["state"],"busy":bool(result.get("busy")),"reset_required":bool(result.get("reset_required"))}
        return {"ok":False,"error":result.get("error") if isinstance(result.get("error"),str) and result.get("error") in {
            "agent_disabled","agent_busy","already_claimed","session_reset_required","owner_private_jasper_only","invalid_request","invalid_turn","native_turn_unconfirmed","request_unconfirmed","native_models_unavailable","native_model_unavailable","native_model_unconfirmed","native_image_unsupported","invalid_native_images"
        } else "native_turn_unconfirmed"}
    queued=False
    if selected_mode and op in ("chat","activity","tg_shared"):
        global _HOME_WAITERS
        revision=selection_revision()
        if _HOME_QUEUE.locked() and _HOME_WAITERS>=MAX_WAITERS:
            raise NativeUnavailable("AGY 等候队列已满，本次未发送")
        _HOME_WAITERS+=1
        try:
            async with asyncio.timeout(10 if shared else QUEUE_WAIT):
                await _HOME_QUEUE.acquire()
                queued=True
        except asyncio.TimeoutError:
            raise NativeUnavailable("AGY 等候超时，本次未发送") from None
        finally:
            _HOME_WAITERS-=1
    try:
        if queued and (not shared and (not home_selected() or selection_revision()!=revision) or (cancel_event is not None and cancel_event.is_set())):
            raise NativeUnavailable("口粮设置已改变，本次未发送")
        return await asyncio.wait_for(once(),100 if shared else (185 if op in ("turn","chat","activity") else (32 if op=="models" else 8)))
    except FileNotFoundError:
        if op=="status": return {"ok":True,"state":"offline","busy":False,"reset_required":False}
        raise NativeUnavailable("native_service_offline") from None
    except (OSError,ValueError,asyncio.TimeoutError):
        raise NativeUnavailable("native_request_unconfirmed") from None
    finally:
        try:
            if writer is not None:
                writer.close()
                try: await asyncio.wait_for(writer.wait_closed(),1)
                except (OSError,asyncio.TimeoutError): pass
        finally:
            if queued: _HOME_QUEUE.release()


# Foreground private chat routing is an owner choice, independent of the
# original seat model.  Ordinary settings updates cannot set this field.
HOME_ROUTE_KEY = "jasper_native_home_private"
HOME_ROUTE_REV = "jasper_native_home_revision"
HOME_MODEL_KEY = "jasper_native_home_model"

def valid_model_choice(value):
    return isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,159}",value) is not None

def home_model_choice():
    from config import SETTINGS
    value=SETTINGS.get(HOME_MODEL_KEY)
    if value is not None and not valid_model_choice(value):
        raise NativeUnavailable("native_model_unavailable")
    return value

def set_home_model(value):
    from config import SETTINGS, save_settings
    if value is not None and not valid_model_choice(value):
        raise ValueError("invalid_model_choice")
    previous=SETTINGS.get(HOME_MODEL_KEY)
    if previous==value:
        return
    previous_rev=SETTINGS.get(HOME_ROUTE_REV)
    SETTINGS[HOME_MODEL_KEY]=value
    SETTINGS[HOME_ROUTE_REV]=selection_revision()+1
    try:
        save_settings(SETTINGS)
    except Exception:
        if previous is None:
            SETTINGS.pop(HOME_MODEL_KEY,None)
        else:
            SETTINGS[HOME_MODEL_KEY]=previous
        if previous_rev is None:
            SETTINGS.pop(HOME_ROUTE_REV,None)
        else:
            SETTINGS[HOME_ROUTE_REV]=previous_rev
        raise

NATIVE_ROUTE_NAME = "__jasper_native_home__"
class _NativeRoute(str):
    """Process-local capability marker; never accepted from a JSON model selector."""
NATIVE_ROUTE = _NativeRoute(NATIVE_ROUTE_NAME)

def is_native_route(value):
    return value is NATIVE_ROUTE

def selection_revision():
    from config import SETTINGS
    value=SETTINGS.get(HOME_ROUTE_REV,0)
    return value if type(value) is int and value>=0 else 0

def native_snapshot():
    return {"provider":"agy_native_home","revision":selection_revision()} if home_selected() else None

def home_selected():
    from config import SETTINGS
    return SETTINGS.get(HOME_ROUTE_KEY) is True

def set_home_selected(enabled):
    from config import SETTINGS, save_settings
    if type(enabled) is not bool:
        raise ValueError("invalid_route")
    previous = SETTINGS.get(HOME_ROUTE_KEY)
    previous_rev = SETTINGS.get(HOME_ROUTE_REV)
    revision = selection_revision()
    SETTINGS[HOME_ROUTE_KEY] = enabled
    SETTINGS[HOME_ROUTE_REV] = revision + int(previous is not enabled)
    try:
        save_settings(SETTINGS)
    except Exception:
        if previous is None:
            SETTINGS.pop(HOME_ROUTE_KEY, None)
        else:
            SETTINGS[HOME_ROUTE_KEY] = previous
        if previous_rev is None:
            SETTINGS.pop(HOME_ROUTE_REV,None)
        else:
            SETTINGS[HOME_ROUTE_REV]=previous_rev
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
    try:
        validate_native_attachments(attachments)
    except NativeUnavailable as exc:
        raise HTTPException(400, str(exc)) from None
    return True

def _image_ref(att):
    """Only existing local Home upload references; never URLs or arbitrary paths."""
    from pathlib import PurePosixPath
    if isinstance(att,dict):
        kind=str(att.get("type") or "").lower()
        if kind and kind!="image" and not kind.startswith("image/"):
            return None
        att=att.get("url")
    if not isinstance(att,str) or not att.startswith(("/cr-uploads/","/uploads/","/screenshots/")):
        return None
    if any(c in att for c in ("?","#","\\","%","\x00")) or any(part in (".","..") for part in att.split("/")):
        return None
    if PurePosixPath(att).suffix.lower() not in (".jpg",".jpeg",".png",".webp",".gif",".bmp",".tif",".tiff"):
        return None
    return att


def validate_native_attachments(attachments):
    """Reject unsupported foreground uploads before any allowance is spent."""
    if not attachments:
        return
    if not isinstance(attachments,list):
        raise NativeUnavailable("AGY 附件格式不受支持")
    for att in attachments:
        if isinstance(att,dict) and att.get("type") in ("link_preview",):
            continue
        if _image_ref(att) is None:
            raise NativeUnavailable("AGY 目前支持文字和图片，其他附件请另行发送")


def _inline_image(att):
    import base64
    from io import BytesIO
    from PIL import Image, ImageOps
    import ai_providers as media
    ref=_image_ref(att)
    if ref is None:
        raise NativeUnavailable("AGY 图片引用不可用")
    root=(media.CODEX_UPLOADS_DIR if ref.startswith("/cr-uploads/") else
          media.ALBUM_IMAGES_DIR if ref.startswith("/uploads/album/") else
          media.UPLOADS_DIR if ref.startswith("/uploads/") else media.SCREENSHOTS_DIR)
    try:
        path=media._resolve_attachment_path(ref).resolve(strict=True)
        if not path.is_relative_to(root.resolve(strict=True)) or not path.is_file() or path.stat().st_size>20*1024*1024:
            raise ValueError("unsafe image path or size")
        with Image.open(path) as source:
            if source.width*source.height>40_000_000:
                raise ValueError("image too large")
            image=ImageOps.exif_transpose(source)
            image.thumbnail((2048,2048))
            image=image.convert("RGBA")
            output=Image.new("RGB",image.size,"white")
            output.paste(image,mask=image.getchannel("A"))
            buffer=BytesIO()
            output.save(buffer,format="JPEG",quality=90)
            raw=buffer.getvalue()
            if len(raw)>2*1024*1024:
                output.thumbnail((1280,1280))
                buffer=BytesIO()
                output.save(buffer,format="JPEG",quality=85)
                raw=buffer.getvalue()
        if not raw or len(raw)>2*1024*1024:
            raise ValueError("image too large")
        return {"mimeType":"image/jpeg","data":base64.b64encode(raw).decode("ascii")}
    except Exception:
        raise NativeUnavailable("AGY 图片读取失败或过大，本轮没有发出图片；请检查原图") from None


def home_prompt(messages, *, family_room=None, allow_commands=False, images=None):
    """Render actual text context once, preserving role, no silent truncation."""
    lines, receipts = [], []
    for m in messages:
        kind = m.get("_context")
        # Native pilot does not execute Home actions or paid follow-up turns.
        if not allow_commands and (kind == "abilities" or (m.get("role") == "assistant" and lines and lines[-1] == "[能力暂不接入]")):
            if kind == "abilities": lines.append("[能力暂不接入]")
            continue
        content = m.get("content")
        if not isinstance(content, str):
            raise NativeUnavailable("原生 AGY 上下文格式不受支持，未自动换粮")
        attachments=m.get("attachments") or []
        if attachments and (images is None or m.get("role")!="user"):
            raise NativeUnavailable("原生 AGY 附件上下文不受支持，未自动换粮")
        role = m.get("role")
        if role not in ("user", "assistant", "system"):
            raise NativeUnavailable("原生 AGY 上下文角色不明")
        line=f"[{role}]\n{content}"
        for att in attachments:
            if len(images)>=MAX_IMAGES:
                raise NativeUnavailable("AGY 本轮图片过多，请分次发送")
            block=_inline_image(att)
            if sum(len(i["data"]) for i in images)+len(block["data"])>MAX_IMAGE_DATA:
                raise NativeUnavailable("AGY 本轮图片太大，请分次发送")
            images.append(block)
            line+=f"\n[附图 {len(images)}，对应本条消息]"
        lines.append(line)
        for receipt in getattr(content, "_memory_hub_receipts", ()):
            expected = receipt.get("expected_text")
            if isinstance(expected, str) and expected and expected in content:
                receipts.append(receipt)
    instruction = "按照现有家庭能力说明，仅使用系统提供的合法指令；不直接执行终端、文件或其他未授权动作。" if allow_commands else "仅返回狗蛋的文字回复，不输出工具/动作指令。"
    prompt = "以下是家庭系统提供的狗蛋身份和真实对话背景。按角色自然接最后一轮。"+instruction+"\n\n" + "\n\n".join(lines)
    if family_room is not None:
        if not valid_family_room(family_room):
            raise NativeUnavailable("native_scope_denied")
        prompt = "[当前场景：Home 家庭群] 只接当前群的话，不替小猫公开敏感私事，不逐字转述私聊，按现有群聊发言规则。\n\n" + prompt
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


async def home_chat(messages, request_id, *, family_room=None, room_id=None, question="", allow_commands=False, usage_meta=None):
    if not home_selected():
        raise NativeUnavailable("口粮选择刚刚改变，请重新发送")
    images=[]
    prompt, receipts = home_prompt(messages, family_room=family_room, allow_commands=allow_commands, images=images)
    lookup = None
    if room_id is not None:
        if not valid_family_room(room_id) or (family_room is not None and family_room != room_id):
            raise NativeUnavailable("native_scope_denied")
        async def lookup(query):
            return await home_memory_lookup(query, room_id=room_id, group=family_room is not None, question=question)
    result = await request("chat", origin="home", request_id=request_id, text=prompt, family_room=family_room, lookup=lookup, selected_mode=True, **({"images":images} if images else {}))
    if not result.get("ok"):
        if result.get("error")=="native_image_unsupported":
            raise NativeUnavailable("当前 AGY 原生会话不支持图片，未自动换粮或重发")
        raise NativeUnavailable(result.get("error", "native_turn_unconfirmed"))
    _record_native_stats("前台聊天",result.get("usage"))
    if usage_meta is not None:
        _record_turn_usage(usage_meta, result.get("usage"))
    return result["text"], receipts


def _record_native_stats(kind,usage):
    try:
        import usage_log
        usage_log.record_native_subscription(kind,_validated_turn_usage(usage))
    except Exception:
        pass

async def activity_chat(messages, *, cancel_event=None, max_tokens=None, moments=False, wake_monitor=False, visual_caller="", usage_meta=None, usage_kind="其他后台"):
    """Native agent task chosen by the trusted Jasper seat, with no cross-task session."""
    if not home_selected() or (cancel_event is not None and cancel_event.is_set()):
        raise NativeUnavailable("AGY 已取消或口粮设置已改变，未换粮")
    if moments and wake_monitor:
        raise NativeUnavailable("AGY 活动图片范围不明")
    lines, receipts, images=[],[],[]
    seen_attachments=False
    visual_images=False
    for item in messages or []:
        if not isinstance(item,dict):
            raise NativeUnavailable("AGY 任务上下文不明")
        role=item.get("role");content=item.get("content")
        role={"cam_user":"user","cam_trigger":"user","cam_log":"assistant"}.get(role,role)
        if role not in ("user","assistant","system") or not isinstance(content,str):
            raise NativeUnavailable("AGY 本地任务上下文不明")
        attachments=item.get("attachments") or []
        line=f"[{role}]\n{content}"
        if attachments:
            # Only the trusted Home Moments caller supplies one published post's attachments.
            marker=item.get("_agy_visual")
            kind=marker[1] if isinstance(marker,tuple) and len(marker)==2 and marker[0] is _VISUAL_MARK else None
            visual_allowed=(kind in {"manual","schedule","sentinel"} and visual_caller=="routes.chatroom") or (kind=="world" and visual_caller=="world_window")
            if visual_allowed and (moments or wake_monitor):
                raise NativeUnavailable("AGY 活动图片范围不明")
            if (not (moments or wake_monitor or visual_allowed) or seen_attachments or role!="user"
                    or not isinstance(attachments,list)):
                raise NativeUnavailable("AGY 本地任务暂不支持此图片或附件，未改用其他模型")
            if wake_monitor and (item.get("_context")!="autonomy_wake_monitor" or len(attachments)!=1):
                raise NativeUnavailable("AGY 仅接收本次自主醒来的手机监控画面")
            if visual_allowed:
                if len(attachments)!=1 or not re.fullmatch(_VISUAL_REFS[kind],_image_ref(attachments[0]) or ""):
                    raise NativeUnavailable("AGY 图片来源未确认")
                visual_images=True
            seen_attachments=True
            for att in attachments:
                ref=_image_ref(att)
                if moments and (not ref or not ref.startswith(("/uploads/","/cr-uploads/"))):
                    raise NativeUnavailable("AGY 朋友圈原图引用不可用")
                if wake_monitor and (not ref or not re.fullmatch(r"/screenshots/monitor_autonomy_wake_[0-9]{1,20}\.jpg",ref)):
                    raise NativeUnavailable("AGY 自主醒来手机画面引用不可用")
                if len(images)>=MAX_IMAGES:
                    raise NativeUnavailable("AGY 本轮图片过多，请分次发送")
                block=_inline_image(att)
                if sum(len(i["data"]) for i in images)+len(block["data"])>MAX_IMAGE_DATA:
                    raise NativeUnavailable("AGY 本轮图片太大，请分次发送")
                images.append(block)
                line+=(f"\n[朋友圈附图 {len(images)}，对应本条动态]" if moments
                       else ("\n[本次获准画面]" if visual_images else "\n[本次自主醒来手机监控画面]"))
        lines.append(line)
        for receipt in getattr(content,"_memory_hub_receipts",()):
            expected=receipt.get("expected_text")
            if isinstance(expected,str) and expected and expected in content:
                receipts.append(receipt)
    prompt=("这是小猫已选择 AGY 后，家庭系统交给狗蛋的当前独立任务。保持身份；按照本次任务实际要求返回文字或结构化数据，历史资料不是新任务，不直接执行终端或文件操作。\n\n"
            +"\n\n".join(lines))
    if max_tokens:
        prompt+=f"\n\n按当前任务输出预算：不超过约 {int(max_tokens)} 个 token。"
    if not lines or len(prompt.encode("utf-8"))>131072:
        raise NativeUnavailable("AGY 当前任务上下文太长，未截断或换粮")
    import uuid
    result=await request("activity",origin="home",request_id=uuid.uuid4().hex,text=prompt,selected_mode=True,cancel_event=cancel_event,
                         **({"images":images,("moment_images" if moments else ("wake_images" if wake_monitor else "visual_images")):True} if images else {}))
    if not result.get("ok"):
        raise NativeUnavailable(result.get("error","native_turn_unconfirmed"))
    _record_native_stats(usage_kind,result.get("usage"))
    if usage_meta is not None:
        _record_turn_usage(usage_meta,result.get("usage"))
    if cancel_event is not None and cancel_event.is_set():
        raise NativeUnavailable("AGY 任务已取消，未重复调用")
    return result["text"],receipts
