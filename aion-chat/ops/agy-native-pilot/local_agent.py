"""Local, socket-activated owner native agent; no HTTP or generic model API."""
import asyncio
import json
import os
import socket
import struct
from pathlib import Path

from owner_session import Identity, Refused, SessionController, connect_native

SOCKET = "/run/jasper-agy-agent.sock"
HOME_UID = 999
WORKSPACE = Path("/var/lib/jasper-agy/workspace")
MAX_LINE = 9 * 1024 * 1024  # trusted Home peer, bounded inline photos
PROTECTED = (
    "/srv", "/var/lib/hub-fixed-release", "/opt/aionshome", "/opt/memory-hub",
    "/var/lib/aionshome", "/var/lib/animalshome", "/var/lib/memory-hub",
    "/var/backups", "/etc/aionshome.env", "/etc/animalshome",
    "/etc/animalshome-runtime.env", "/etc/sentinelx", "/var/lib/sentinelx",
    "/opt/sentinelx-cloud-core", "/var/lib/xhs-browser", "/run",
)


class LocalAgent:
    def __init__(self, controller, peer_uid=HOME_UID):
        self.controller = controller
        self.peer_uid = peer_uid
        self.active = False

    async def dispatch(self, data, *, memory_callback=None):
        if not isinstance(data, dict):
            raise Refused("invalid_request")
        op = data.get("op")
        if op == "status" and set(data) == {"op"}:
            return {"state": "enabled" if self.active else "disabled",
                    "busy": self.controller.lock.locked(),
                    "reset_required": self.controller.failed,
                    "run_device": os.stat("/run").st_dev}
        fields = {"op", "actor", "scope", "origin", "owner_verified"}
        if op in ("turn", "chat", "activity","tg_shared"):
            fields |= {"request_id", "text"}
        if data.get("scope") == "home_family":
            if op != "chat":
                raise Refused("invalid_request")
            fields.add("room_key")
        selected = data.get("selected_mode") is True
        if selected:
            if not ((op in ("chat","activity") and data.get("origin")=="home") or (op=="tg_shared" and data.get("origin")=="tg" and data.get("scope")=="tg_shared")):
                raise Refused("invalid_request")
            fields.add("selected_mode")
        if (op=="tg_shared" or data.get("scope")=="tg_shared") and not (op=="tg_shared" and selected and data.get("origin")=="tg" and data.get("scope")=="tg_shared" and "model_choice" in data):
            raise Refused("invalid_request")
        if op=="activity" and (not selected or data.get("scope") not in ("home_activity","home_moments","home_wake","home_visual")):
            raise Refused("invalid_request")
        if data.get("scope") in ("home_activity","home_moments","home_wake","home_visual") and op!="activity":
            raise Refused("invalid_request")
        wants_memory = data.get("memory_tools") is True
        if wants_memory:
            if op != "chat" or data.get("origin")!="home" or memory_callback is None or data.get("owner_verified") is not True:
                raise Refused("invalid_request")
            fields.add("memory_tools")
        model_choice=data.get("model_choice")
        if "model_choice" in data:
            from pilot import valid_model_id
            if not selected or op not in ("chat","activity","tg_shared") or not valid_model_id(model_choice):
                raise Refused("invalid_request")
            fields.add("model_choice")
        if data.get("scope") in ("home_moments","home_wake","home_visual") and (data.get("owner_verified") is not False or "images" not in data):
            raise Refused("invalid_native_images")
        if "images" in data:
            chat_images = op=="chat" and data.get("owner_verified") is True and data.get("scope") in ("private","home_family")
            activity_images = op=="activity" and data.get("owner_verified") is False and data.get("scope") in ("home_moments","home_wake","home_visual")
            shared_images=op=="tg_shared" and data.get("scope")=="tg_shared" and data.get("origin")=="tg" and type(data.get("owner_verified")) is bool
            if not selected or not ((data.get("origin")=="home" and (chat_images or activity_images)) or shared_images):
                raise Refused("invalid_native_images")
            fields.add("images")
        if set(data) != fields:
            raise Refused("invalid_request")
        identity = Identity(data["actor"], data["scope"], data["origin"], data["owner_verified"], data.get("room_key"), selected)
        self.controller._auth(identity)
        # This assertion is trusted only after kernel peer UID verification.
        # Home must independently authenticate the actual owner for all commands.
        if op=="models":
            if identity.origin!="home" or identity.scope!="private" or identity.owner_verified is not True:
                raise Refused("owner_private_jasper_only")
            return await self.controller.model_catalog(identity)
        if op == "enable":
            if self.controller.lock.locked():
                raise Refused("agent_busy")
            self.active = True
            return {"state": "enabled"}
        if op == "disable":
            if self.controller.lock.locked():
                raise Refused("agent_busy")
            self.active = False
            return {"state": "disabled"}
        if op == "reset":
            if not self.active:
                raise Refused("agent_disabled")
            await self.controller.reset(identity)
            return {"state": "enabled", "reset": True}
        if op in ("turn", "chat", "activity","tg_shared"):
            if not self.active and selected:
                # Owner persisted a Home choice; socket service restart is not a switch back.
                self.active=True
            if not self.active:
                raise Refused("agent_disabled")
            turn=self.controller.turn(identity, data["request_id"], data["text"], contextual=op in ("chat","activity","tg_shared"),
                **({"memory_callback":memory_callback} if wants_memory else {}),
                **({"model_choice":model_choice} if model_choice is not None else {}),
                **({"images":data["images"]} if "images" in data else {}))
            # TG has a short HTTP deadline; cancel native work with enough
            # time for SessionController to close the child and return.
            return await asyncio.wait_for(turn,85) if op=="tg_shared" else await turn
        raise Refused("invalid_request")

    async def handle(self, reader, writer):
        try:
            peer = writer.get_extra_info("socket")
            uid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
            if uid != self.peer_uid:
                raise Refused("peer_denied")
            line = await asyncio.wait_for(reader.readline(), 5)
            if not line.endswith(b"\n") or len(line)>MAX_LINE:
                raise Refused("invalid_request")
            try:
                req = json.loads(line)
            except (ValueError, UnicodeError):
                raise Refused("invalid_request") from None
            # Only the verified Home peer on this exact request may answer
            # callbacks. No identity, room or mutation parameters leave broker.
            queries=0
            async def lookup(query):
                nonlocal queries
                from pilot import valid_query
                if queries>=2 or not valid_query(query):
                    raise Refused("invalid_memory_callback")
                queries+=1
                writer.write((json.dumps({"type":"memory_search","id":queries,"query":query},ensure_ascii=False)+"\n").encode())
                await asyncio.wait_for(writer.drain(),3)
                line=await asyncio.wait_for(reader.readline(),17)
                if not line.endswith(b"\n") or len(line)>64*1024:
                    raise Refused("invalid_memory_result")
                reply=json.loads(line)
                if (not isinstance(reply,dict) or set(reply)!={"type","id","text"}
                        or reply["type"]!="memory_result" or type(reply["id"]) is not int or reply["id"]!=queries
                        or not isinstance(reply["text"],str) or len(reply["text"])>8000):
                    raise Refused("invalid_memory_result")
                return reply["text"]
            result = {"ok": True, **await self.dispatch(req,memory_callback=lookup)}
        except Refused as e:
            result = {"ok": False, "error": str(e)}
        except (ValueError, asyncio.TimeoutError):
            result = {"ok": False, "error": "request_unconfirmed"}
        except Exception:
            # Do not return raw agent errors, tokens, or stack traces.
            result = {"ok": False, "error": "native_turn_unconfirmed"}
        try:
            writer.write((json.dumps(result,ensure_ascii=False)+"\n").encode())
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def verify_sandbox():
    if os.geteuid()!=988 or os.getegid()!=980 or not set(os.getgroups()).issubset({980}):
        raise RuntimeError("wrong_identity")
    if Path.home()!=Path("/var/lib/jasper-agy") or WORKSPACE.resolve(strict=True)!=WORKSPACE:
        raise RuntimeError("wrong_workspace")
    for path in PROTECTED:
        if os.access(path,os.R_OK) or os.access(path,os.W_OK):
            raise RuntimeError("protected_path_accessible")
    run=os.stat("/run")
    if (run.st_uid,run.st_gid,run.st_mode & 0o777)!=(0,0,0o700):
        raise RuntimeError("private_run_missing")
    if os.access("/opt/jasper-agy/bin/agy",os.W_OK):
        raise RuntimeError("writable_binary")
    with open("/proc/self/status",encoding="ascii") as f:
        state=dict(line.split(":",1) for line in f if ":" in line)
    if int(state["CapEff"].strip(),16) or state["NoNewPrivs"].strip()!="1":
        raise RuntimeError("missing_process_restrictions")


async def serve():
    verify_sandbox()
    if os.environ.get("LISTEN_PID")!=str(os.getpid()) or os.environ.get("LISTEN_FDS")!="1":
        raise RuntimeError("systemd_socket_required")
    sock=socket.socket(fileno=3)
    if sock.family!=socket.AF_UNIX or sock.type!=socket.SOCK_STREAM or sock.getsockname()!=SOCKET:
        raise RuntimeError("wrong_socket")
    os.set_inheritable(sock.fileno(),False)
    async def connect(event):
        return await connect_native(event,WORKSPACE)
    ctl=SessionController(Path.home()/"native-claims.sqlite",connect,WORKSPACE)
    api=LocalAgent(ctl)
    server=await asyncio.start_unix_server(api.handle,sock=sock,limit=MAX_LINE)
    try:
        async with server:
            await server.serve_forever()
    finally:
        await ctl.close()


def main():
    asyncio.run(serve())

if __name__=="__main__":
    main()

