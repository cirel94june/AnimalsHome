"""Owner-only bridge to the dedicated Rednote pilot; no actor tools."""
import asyncio
import base64
import json
import struct
from pathlib import Path
import cf_access

SOCKET="/run/animalshome-xhs-pilot.sock"
OPS={"status","start","frame","candidate","confirm","cancel","list","read"}

async def owner_allowed(request):
    cfg=cf_access.settings()
    if not cfg:
        return False
    headers={k.lower():v for k,v in request.headers.items()}
    if headers.get("origin")!="https://"+cfg["host"] or headers.get("host","").lower()!=cfg["host"]:
        return False
    if headers.get("x-requested-with")!="AnimalsHome" or headers.get("sec-fetch-site") not in {"same-origin",None}:
        return False
    token=cf_access._token_from(headers)
    claims=await cf_access.verify_claims(token,cfg) if token else None
    return bool(claims and claims.get("email") and not cf_access.is_service_token(claims))

async def call(operation,payload):
    if operation not in OPS or not isinstance(payload,dict):
        raise RuntimeError("invalid_request")
    if operation=="status" and not Path(SOCKET).is_socket():
        return {"ok":False,"error":"pilot_not_installed"}
    raw=json.dumps({"operation":operation,"payload":payload},separators=(",",":")).encode()
    if len(raw)>2048:raise RuntimeError("invalid_request")
    try:
        async with asyncio.timeout(90):
            r,w=await asyncio.open_unix_connection(SOCKET)
            try:
                w.write(struct.pack("!I",len(raw))+raw)
                await w.drain()
                n=struct.unpack("!I",await r.readexactly(4))[0]
                if not 0<n<=2_100_000:raise ValueError()
                value=json.loads(await r.readexactly(n))
                if not isinstance(value,dict) or type(value.get("ok")) is not bool:raise ValueError()
                return value
            finally:
                w.close()
                await w.wait_closed()
    except Exception:
        raise RuntimeError("pilot_unavailable") from None
