"""Dedicated root-installed, non-root pilot and egress service.

Only the trusted local owner bridge is allowed to invoke the pilot socket.
Browser runs in a private network namespace with a loopback proxy. Egress
broker receives one connected Unix socket from systemd per tunnel.
"""
import asyncio
import json
import os
import pwd
import re
import socket
import struct
import sys
from pathlib import Path
from xhs_https_relay import Policy, broker, relay, LIMIT
from xhs_login_lifecycle import ProfileStore, LoginLifecycle
from xhs_owner_pilot import OwnerPilot, PILOT_ACTOR
from xhs_pilot_runtime import RednoteRuntime
from xhs_web_reader import REDNOTE_ORIGIN, ReadUnavailable

EGRESS="/run/animalshome-xhs-egress.sock"
CONFIG="/opt/animalshome-xhs-pilot/config.json"
PROFILE_ROOT="/var/lib/animalshome-xhs-pilot/profiles"
REQ_MAX=2048
RES_MAX=2_100_000

def policy():
    data=json.loads(Path(CONFIG).read_text())
    if set(data)!={"hosts","protected_ips"}:
        raise RuntimeError("invalid_config")
    return Policy(frozenset(data["hosts"]),frozenset(data["protected_ips"]))

def unique(pairs):
    result={}
    for k,v in pairs:
        if k in result:raise ValueError("duplicate")
        result[k]=v
    return result

async def read_frame(reader):
    async with asyncio.timeout(5):
        n=struct.unpack("!I",await reader.readexactly(4))[0]
        if not 0<n<=REQ_MAX:raise ValueError("size")
        value=json.loads(await reader.readexactly(n),object_pairs_hook=unique)
        if not isinstance(value,dict) or set(value)!={"operation","payload"}:raise ValueError("shape")
        return value

def encode(value):
    raw=json.dumps(value,ensure_ascii=False,separators=(",",":")).encode()
    if len(raw)>RES_MAX:raise ValueError("size")
    return struct.pack("!I",len(raw))+raw

async def send(writer,value):
    writer.write(encode(value))
    await asyncio.wait_for(writer.drain(),5)

async def egress():
    # systemd Accept=yes hands over the connected Unix stream on stdin.
    conn=socket.socket(fileno=0)
    reader,writer=await asyncio.open_connection(sock=conn,limit=LIMIT)
    await broker(reader,writer,policy())

async def pilot():
    import base64
    p=policy()
    local=await asyncio.start_server(lambda r,w:relay(r,w,p,EGRESS),"127.0.0.1",0,limit=LIMIT)
    port=local.sockets[0].getsockname()[1]
    store=ProfileStore(PROFILE_ROOT)
    runtime=RednoteRuntime(proxy_port=port,hosts=p.hosts)
    life=LoginLifecycle(store,runtime,actor_allowed=lambda a:a==PILOT_ACTOR,origin=REDNOTE_ORIGIN)
    dispatcher=OwnerPilot(life,life.frame)
    app_uid=pwd.getpwnam("aionshome").pw_uid
    limit=asyncio.Semaphore(3)
    async def handle(reader,writer):
        try:
            peer=writer.get_extra_info("socket")
            _,uid,_=struct.unpack("3i",peer.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid not in {0,app_uid}:raise ReadUnavailable("owner_required")
            async with asyncio.timeout(90),limit:
                message=await read_frame(reader)
                value=await dispatcher.dispatch(message["operation"],message["payload"],owner_authenticated=True)
                if isinstance(value,bytes):
                    value={"png":base64.b64encode(value).decode("ascii")}
                await send(writer,{"ok":True,"result":value})
        except Exception as e:
            error=str(e) if isinstance(e,ReadUnavailable) and re.fullmatch(r"[a-z_]{1,60}",str(e)) else "pilot_unavailable"
            try:await send(writer,{"ok":False,"error":error})
            except Exception:pass
        finally:
            writer.close()
            try:await writer.wait_closed()
            except OSError:pass
    if int(os.environ.get("LISTEN_FDS","0"))!=1 or int(os.environ.get("LISTEN_PID","0"))!=os.getpid():
        raise RuntimeError("socket_activation_required")
    incoming=socket.socket(fileno=3)
    server=await asyncio.start_unix_server(handle,sock=incoming,limit=REQ_MAX+4)
    async def reap():
        while True:
            await asyncio.sleep(10)
            await life.reap_once()
    tasks=[asyncio.create_task(server.serve_forever()),asyncio.create_task(reap()),asyncio.create_task(local.serve_forever())]
    try:
        done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
        for t in done:t.result()
        raise RuntimeError("supervisor_stopped")
    finally:
        server.close();local.close()
        for t in tasks:t.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await life.shutdown()

if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["egress"]:asyncio.run(egress())
    elif sys.argv[1:]==["pilot"]:asyncio.run(pilot())
    else:raise SystemExit(2)
