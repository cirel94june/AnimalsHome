"""Owner-only API for isolated Rednote acceptance; never changes legacy login."""
import json
from typing import Literal
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
import xhs_pilot_client

router=APIRouter(prefix="/owner-pilot")
HEADERS={"Cache-Control":"no-store, private","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer"}

@router.post("/{operation}")
async def owner_pilot(operation: Literal["status","start","frame","candidate","confirm","cancel","list","read"], request: Request):
    if not await xhs_pilot_client.owner_allowed(request):
        return JSONResponse({"ok":False,"error":"owner_required"},status_code=403,headers=HEADERS)
    try:
        if request.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
            raise ValueError()
        raw=bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw)>1024:
                raise ValueError()
        def unique(pairs):
            obj={}
            for key,val in pairs:
                if key in obj:raise ValueError()
                obj[key]=val
            return obj
        body=json.loads(raw,object_pairs_hook=unique)
        if not isinstance(body,dict):
            raise ValueError()
    except (ValueError,TypeError):
        return JSONResponse({"ok":False,"error":"invalid_request"},status_code=400,headers=HEADERS)
    try:
        return JSONResponse(await xhs_pilot_client.call(operation,body),headers=HEADERS)
    except RuntimeError:
        return JSONResponse({"ok":False,"error":"pilot_unavailable"},status_code=503,headers=HEADERS)
