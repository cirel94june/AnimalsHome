"""Fixed Unix socket backend for the isolated private TG SDK unit.

No service start/stop privileges are requested. Socket activation is owned
by the administrator. The offline unit must be explicitly installed.
Only a complete runner handshake and a stopped, empty fixed unit permit
lease release. A failed connect/handshake is conservatively uncertain.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import stat
import os

SOCKET = "/run/animalshome-tg-codex.sock"
UNIT = "animalshome-tg-codex-runner.service"
READY = b"TG_CODEX_RUNNER_V1\n"
LIMIT = 1024 * 1024 + 1
START_TIMEOUT = 8
STOP_TIMEOUT = 20  # Unconfirmed cleanup stays occupied, never auto-released.


class Refused(ValueError):
    pass


@dataclass
class Streams:
    stdin: asyncio.StreamWriter
    stdout: asyncio.StreamReader


@dataclass(frozen=True)
class UnitState:
    active: str
    main_pid: int
    group: str
    invocation: str


async def unit_state():
    # Fixed read-only query, no user-controlled arguments or privileged action.
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/systemctl", "show", UNIT,
        "--property=ActiveState,MainPID,ControlGroup,InvocationID",
        "--no-pager", stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={"PATH":"/usr/bin:/bin","LANG":"C"},
    )
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(), 3)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0 or len(raw)>8192:
        raise Refused("runner_status_unavailable")
    rows = dict(line.split("=",1) for line in raw.decode("ascii").splitlines())
    if set(rows)!={"ActiveState","MainPID","ControlGroup","InvocationID"}:
        raise Refused("runner_status_unavailable")
    return UnitState(rows["ActiveState"],int(rows["MainPID"]),
                     rows["ControlGroup"],rows["InvocationID"])


def empty_group(state):
    if state.active not in ("inactive","failed") or state.main_pid!=0:
        return False
    expected="/system.slice/"+UNIT
    if state.group and state.group!=expected:
        return False
    path=Path("/sys/fs/cgroup"+expected)/"cgroup.events"
    try:
        values=dict(line.split() for line in path.read_text().splitlines())
        return values.get("populated")=="0"
    except FileNotFoundError:
        # A non-existent group is safe only when the manager reports stopped.
        return not path.parent.exists()
    except (OSError,ValueError):
        return False


async def connect():
    # /run must be root-managed. No fallback to a caller-provided endpoint.
    info=Path(SOCKET).lstat()
    if (not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o600
            or info.st_uid!=os.geteuid()):
        raise Refused("runner_socket_invalid")
    return await asyncio.open_unix_connection(SOCKET,limit=LIMIT)


class Backend:
    """Fixed runtime transport; internal test hooks are not external inputs."""
    def __init__(self, *, _connect=connect, _state=unit_state, _empty=empty_group):
        self._connect=_connect
        self._state=_state
        self._empty=_empty
        self._writer=None
        self._attempted=False
        self._accepted=False
        self._invocation=""

    async def start(self):
        self._attempted=False
        self._accepted=False
        self._invocation=""
        self._writer=None
        async with asyncio.timeout(START_TIMEOUT):
            if not self._empty(await self._state()):
                raise Refused("runner_not_idle")
            # Once connect is attempted, even failure can be ambiguous:
            # an activation may be queued in the socket.
            self._attempted=True
            reader, writer = await self._connect()
            self._writer=writer
            if await reader.readexactly(len(READY))!=READY:
                raise Refused("runner_handshake_invalid")
            state=await self._state()
            if state.active!="active" or state.main_pid<=0 or not state.invocation:
                raise Refused("runner_identity_unconfirmed")
            self._invocation=state.invocation
            self._accepted=True
            return Streams(writer,reader)

    async def stop(self):
        try:
            if self._writer is not None:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(),3)
            if not self._attempted:
                return self._empty(await self._state())
            if not self._accepted:
                return False
            async with asyncio.timeout(STOP_TIMEOUT):
                while True:
                    state=await self._state()
                    if state.invocation and state.invocation!=self._invocation:
                        return False
                    if self._empty(state):
                        return True
                    await asyncio.sleep(.2)
        except (OSError,ValueError,TimeoutError):
            return False
        finally:
            self._writer=None
