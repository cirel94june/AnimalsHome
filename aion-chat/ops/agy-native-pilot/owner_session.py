"""Owner-only, stateful native AGY session controller for the existing Home/TG clients.

No HTTP/model API, no credentials, no tools auto-approved.
This module is not a production route: caller must authenticate the owner before
constructing an Identity. The future local Unix socket must enforce SO_PEERCRED.
"""
import asyncio
import base64
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from pilot import ACPError, NativeAgent, MemoryRelay, valid_model_id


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


class Refused(RuntimeError):
    pass


def validate_images(images):
    if images is None:
        return []
    if not isinstance(images,list) or not 1<=len(images)<=12:
        raise Refused("invalid_native_images")
    total=0
    for img in images:
        if not isinstance(img,dict) or set(img)!={"mimeType","data"} or img["mimeType"]!="image/jpeg" or not isinstance(img["data"],str):
            raise Refused("invalid_native_images")
        total+=len(img["data"])
        if total>8*1024*1024 or len(img["data"])>2796204:
            raise Refused("invalid_native_images")
        try:
            raw=base64.b64decode(img["data"],validate=True)
        except (ValueError,TypeError):
            raise Refused("invalid_native_images") from None
        if not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9") or len(raw)>2*1024*1024:
            raise Refused("invalid_native_images")
    return images


@dataclass(frozen=True)
class Identity:
    # Constructed by a trusted Home adapter after its existing auth checks.
    actor: str
    scope: str
    origin: str
    owner_verified: bool
    room_key: str | None = None
    selected_mode: bool = False


class SessionController:
    def __init__(self, ledger_path: Path, connect, workspace: Path):
        self.db = sqlite3.connect(ledger_path, isolation_level=None)
        self.db.execute("CREATE TABLE IF NOT EXISTS claim (origin TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY(origin,id))")
        self.connect = connect
        self.workspace = workspace
        self.agent = None
        self.session_scope = None
        self.memory = None
        self.failed = False
        self.lock = asyncio.Lock()
        self.chunks = []

    def _auth(self, identity):
        if identity.actor != "jasper":
            raise Refused("owner_private_jasper_only")
        if (identity.scope in ("home_activity","home_moments","home_wake","home_visual") and identity.origin=="home" and identity.owner_verified is False
                and identity.selected_mode is True and identity.room_key is None):
            return (identity.scope,)
        if (identity.origin=="tg" and identity.scope=="tg_shared" and identity.selected_mode is True
                and type(identity.owner_verified) is bool and identity.room_key is None):
            return ("tg_shared",)
        if identity.owner_verified is not True:
            raise Refused("owner_private_jasper_only")
        if identity.selected_mode is True and identity.origin!="home":
            raise Refused("owner_private_jasper_only")
        if identity.scope == "private" and identity.origin in ("home", "tg") and identity.room_key is None:
            return ("private",)
        if (identity.scope == "home_family" and identity.origin == "home"
                and isinstance(identity.room_key, str) and re.fullmatch(r"[0-9a-f]{64}", identity.room_key)):
            return ("home_family", identity.room_key)
        raise Refused("owner_private_jasper_only")

    def _event(self, event):
        # Do not export raw events, thought chunks, tool arguments, or config.
        if event.get("sessionUpdate") == "agent_message_chunk":
            c=event.get("content", {})
            if c.get("type") == "text" and isinstance(c.get("text"), str):
                self.chunks.append(c["text"])
                if sum(map(len,self.chunks)) > 65536:
                    raise ACPError("native_reply_too_large")

    async def _close(self):
        if self.memory is not None:
            memory,self.memory=self.memory,None
            await memory.close()
        if self.agent is not None:
            agent,self.agent=self.agent,None
            self.session_scope=None
            proc=agent.proc
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def reset(self, identity):
        self._auth(identity)
        if self.lock.locked():
            raise Refused("agent_busy")
        async with self.lock:
            await self._close()
            self.failed=False

    async def model_catalog(self, identity):
        if self._auth(identity)!=("private",) or identity.origin!="home":
            raise Refused("owner_private_jasper_only")
        if self.lock.locked():
            raise Refused("agent_busy")
        async with self.lock:
            if self.agent is not None:
                # Do not close a live native conversation merely to list models.
                try:
                    return {"source":"session",**self.agent.models()}
                except ACPError:
                    raise Refused("native_models_unavailable") from None
            agent=None
            try:
                agent=await asyncio.wait_for(self.connect(lambda event:None),8)
                await asyncio.wait_for(agent.open(self.workspace),18)
                return {"source":"native",**agent.models()}
            except (ACPError,asyncio.TimeoutError):
                raise Refused("native_models_unavailable") from None
            finally:
                if agent is not None and agent.proc.returncode is None:
                    agent.proc.terminate()
                    try: await asyncio.wait_for(agent.proc.wait(),3)
                    except asyncio.TimeoutError:
                        agent.proc.kill()
                        await agent.proc.wait()

    async def turn(self, identity, request_id, text, *, contextual=False, memory_callback=None, model_choice=None, images=None):
        scope = self._auth(identity)
        images=validate_images(images)
        chat_images=(identity.owner_verified is True and identity.scope in ("private","home_family")) or (identity.scope=="tg_shared" and identity.origin=="tg" and type(identity.owner_verified) is bool)
        activity_images=identity.owner_verified is False and identity.scope in ("home_moments","home_wake","home_visual")
        if activity_images and (not images or (identity.scope in ("home_wake","home_visual") and len(images)!=1)):
            raise Refused("invalid_native_images")
        if images and (not contextual or identity.origin not in ("home","tg") or identity.selected_mode is not True or not (chat_images or activity_images)):
            raise Refused("owner_private_jasper_only")
        if model_choice is not None and ((identity.origin!="home" and identity.scope!="tg_shared") or identity.selected_mode is not True or not valid_model_id(model_choice)):
            raise Refused("invalid_request")
        if identity.selected_mode:
            scope=(*scope,"model",model_choice)
        if memory_callback is not None and (not contextual or identity.origin!="home" or identity.owner_verified is not True or not callable(memory_callback)):
            raise Refused("owner_private_jasper_only")
        scope = (*scope, "home_memory" if memory_callback is not None else "no_memory")
        if identity.scope != "private" and not contextual:
            raise Refused("owner_private_jasper_only")
        if (not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}",request_id)
                or not isinstance(text,str) or not text.strip() or len(text.encode("utf-8"))>(131072 if contextual else 16384)):
            raise Refused("invalid_turn")
        if identity.scope in ("home_activity","home_moments","home_wake","home_visual","tg_shared"):
            scope=(*scope,request_id)  # fresh native session for each independent background task
        # Explicit mode entry and consent are enforced in the authenticated
        # Home/TG adapter. No fallback, automatic wake or prefetch here.
        if self.lock.locked():
            raise Refused("agent_busy")
        async with self.lock:
            if self.failed:
                raise Refused("session_reset_required")
            try:
                self.db.execute("INSERT INTO claim(origin,id) VALUES (?,?)",(identity.origin,request_id))
            except sqlite3.IntegrityError:
                raise Refused("already_claimed") from None
            self.chunks=[]
            try:
                # One process at a time; changing visibility scope closes the
                # previous ACP process before opening a new session. Context
                # comes from the normal Home/TG prompt, never the old scope.
                if self.agent is not None and self.session_scope != scope:
                    await self._close()
                if self.agent is None:
                    self.agent=await self.connect(self._event)
                    if memory_callback is not None:
                        self.memory=MemoryRelay(self.workspace,self.agent.proc)
                        servers=await self.memory.start()
                        await self.agent.open(self.workspace,mcp_servers=servers)
                    else:
                        await self.agent.open(self.workspace)
                    self.session_scope=scope
                # Native ACP must confirm the selected model on this exact
                # session before any prompt. Unlisted/unknown is never fallback.
                if model_choice is not None:
                    try:
                        await self.agent.select_model(model_choice)
                    except ACPError:
                        raise Refused("native_model_unavailable") from None
                if images and not self.agent.supports_images:
                    raise Refused("native_image_unsupported")
                if self.memory is not None:
                    self.memory.activate(memory_callback)
                try:
                    result=await self.agent.prompt(text, **({"images":images} if images else {}))
                finally:
                    if self.memory is not None:
                        await self.memory.deactivate()
                if model_choice is not None and self.agent.models()["current"]!=model_choice:
                    raise Refused("native_model_unconfirmed")
                if result.get("stopReason")!="end_turn":
                    raise ACPError("native_turn_incomplete")
                answer="".join(self.chunks).strip()
                if not answer:
                    raise ACPError("native_reply_empty")
                response = {"text": answer, "stopReason": "end_turn"}
                usage = _validated_turn_usage(result.get("usage"))
                if usage is not None:
                    response["usage"] = usage
                return response
            except Refused as error:
                # No prompt was sent for a refused model choice. Close the
                # temporary/current session but permit the owner to choose a
                # different listed model for a NEW request.
                if str(error) not in ("native_model_unavailable","native_image_unsupported"):
                    self.failed=True
                await self._close()
                raise
            except (Exception,asyncio.CancelledError):
                self.failed=True
                await self._close()
                raise
            finally:
                self.chunks=[]

    async def close(self):
        async with self.lock:
            await self._close()
            self.db.close()


async def connect_native(event, workspace: Path):
    """Native ACP executable only; invoking process must already be OS-confined."""
    import os
    if os.geteuid()!=988 or Path.home()!=Path("/var/lib/jasper-agy"):
        raise Refused("wrong_agent_identity")
    workspace=workspace.resolve(strict=True)
    if workspace!=Path("/var/lib/jasper-agy/workspace"):
        raise Refused("wrong_agent_workspace")
    proc=await asyncio.create_subprocess_exec("/opt/jasper-agy/bin/agy","acp","--sandbox","--process-per-session",
        cwd=workspace,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,limit=2*1024*1024)
    return NativeAgent(proc,event,timeout=180)

