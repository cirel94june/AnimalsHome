"""Fixed owner-only pilot operations, behind a trusted local authenticated service.

No HTTP listener, public access, autonomous scheduler or network permissions.
The deployment must authenticate the human owner before dispatch. The pilot
does not accept URLs, actor identities, commands, browser script or cookies.
"""
import asyncio
import re
from xhs_web_reader import ReadUnavailable

PILOT_ACTOR = "owner-pilot"
HANDLE = re.compile(r"[A-Za-z0-9_-]{20,80}")
NOTE = re.compile(r"[0-9a-f]{24}")
ACCOUNT = re.compile(r"[A-Za-z0-9_-]{1,128}")


class OwnerPilot:
    def __init__(self, lifecycle, frame):
        self.lifecycle = lifecycle
        self.frame = frame
        self.lock = asyncio.Lock()

    async def dispatch(self, operation, payload, *, owner_authenticated):
        if owner_authenticated is not True:
            raise ReadUnavailable("owner_required")
        if not isinstance(operation, str) or not isinstance(payload, dict):
            raise ReadUnavailable("invalid_request")
        async with self.lock:
            if operation in {"status", "start", "candidate", "cancel", "frame", "list"}:
                if payload:
                    raise ReadUnavailable("invalid_request")
            if operation == "status":
                return await self.lifecycle.status()
            if operation == "start":
                return await self.lifecycle.start()
            if operation == "candidate":
                return await self.lifecycle.candidate()
            if operation == "cancel":
                return await self.lifecycle.cancel()
            if operation == "confirm":
                if set(payload) != {"account_id", "confirmation"} or not self._matches(ACCOUNT,payload["account_id"]) or not self._matches(HANDLE,payload["confirmation"]):
                    raise ReadUnavailable("invalid_request")
                return await self.lifecycle.confirm(payload["account_id"],payload["confirmation"])
            if operation == "frame":
                # The runtime may only capture the current pending login modal.
                status = await self.lifecycle.status()
                if not status["pending"] or status["expires_in"] <= 0:
                    raise ReadUnavailable("login_not_started")
                data = await self.frame()
                if not isinstance(data,bytes) or not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data)>1_500_000:
                    raise ReadUnavailable("invalid_frame")
                return data
            if operation == "list":
                return await self.lifecycle.list_notes(PILOT_ACTOR)
            if operation == "read":
                if set(payload) != {"handle","note_id"} or not self._matches(HANDLE,payload["handle"]) or not self._matches(NOTE,payload["note_id"]):
                    raise ReadUnavailable("invalid_request")
                return await self.lifecycle.read_note(PILOT_ACTOR,payload["handle"],payload["note_id"])
            raise ReadUnavailable("unsupported_operation")

    @staticmethod
    def _matches(pattern, value):
        return isinstance(value,str) and pattern.fullmatch(value) is not None
