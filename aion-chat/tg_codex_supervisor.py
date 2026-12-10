"""Private TG SDK lifecycle gate. No installed launcher or credential access.

The backend is an internal, deployment-owned isolation service, never a
client-supplied command. It must allocate an exclusive OS containment unit
before starting, support stop even after a partial start, kill/reap ALL
processes in that unit and verify it is empty. A process handle alone is
not evidence of isolation. This module does not install such a service.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import tg_codex_lease as leases


class Refused(ValueError):
    pass


class Supervisor:
    """One exclusive lease per trusted backend instance.

    Construct one singleton per isolated profile, on its owning event loop.
    All workers must use the same trusted persistent Lease. Bounded start/stop
    and containment remain backend obligations.
    No automatic retry, unlock, or replacement after uncertain cleanup.
    """

    def __init__(self, backend, lease):
        if not isinstance(lease, leases.Lease):
            raise Refused("persistent_lease_required")
        self._lease = lease
        self._backend = backend
        self._busy = False
        self._poisoned = False

    @property
    def poisoned(self):
        return self._poisoned

    @asynccontextmanager
    async def process(self, check):
        if self._poisoned:
            raise Refused("runtime_cleanup_unconfirmed")
        if self._busy:
            raise Refused("runtime_busy")
        if not callable(check) or check() is not True:
            raise Refused("runtime_admission_refused")
        # Set before the first await. Do not queue stale admissions.
        try:
            held = self._lease.acquire()
        except leases.Refused as error:
            raise Refused(str(error)) from None
        self._busy = True
        try:
            process = await self._backend.start()
            if process is None:
                raise Refused("runtime_start_failed")
            yield process
        finally:
            # A failed/partially cancelled start may still have allocated a
            # unit. Always stop it, and don't let repeated caller cancellation
            # release the lease before the trusted backend confirms teardown.
            cancelled = False
            try:
                task = asyncio.create_task(self._backend.stop())
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        cancelled = True
                if task.result() is not True:
                    raise Refused("runtime_cleanup_unconfirmed")
                held.confirm_clean()
            except (Exception, asyncio.CancelledError):
                self._poisoned = True
                raise Refused("runtime_cleanup_unconfirmed") from None
            finally:
                try:
                    held.close()
                except OSError:
                    self._poisoned = True
                    raise Refused("runtime_cleanup_unconfirmed") from None
                finally:
                    self._busy = False
            if cancelled:
                raise asyncio.CancelledError
