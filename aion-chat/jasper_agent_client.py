"""Local native Agent client for Home. No fallback or automatic retries."""
import asyncio
import json

SOCKET="/run/jasper-agy-agent.sock"
ALLOWED={"status","enable","disable","reset","turn","chat"}
MAX_REPLY=512*1024

class NativeUnavailable(RuntimeError):
    pass

async def request(op, *, origin="home", request_id=None, text=None):
    if op not in ALLOWED or origin not in ("home","tg"):
        raise ValueError("invalid native operation")
    data={"op":op}
    if op!="status":
        data.update(actor="jasper",scope="private",origin=origin,owner_verified=True)
    if op in ("turn","chat"):
        data.update(request_id=request_id,text=text)
    writer=None
    async def once():
        nonlocal writer
        reader,writer=await asyncio.open_unix_connection(SOCKET,limit=MAX_REPLY)
        writer.write((json.dumps(data,ensure_ascii=False)+"\n").encode())
        await writer.drain()
        raw=await reader.readline()
        if not raw.endswith(b"\n") or len(raw)>MAX_REPLY:
            raise ValueError()
        result=json.loads(raw)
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

