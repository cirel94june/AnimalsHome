"""Dedicated browser login lifecycle. No cookie export, model access or public routes.

A single trusted service owns this store and runtime. Runtime methods open a
private profile, close it, and verify an account using the normal site UI.
Only the owner-facing authenticated route may call start/candidate/confirm/
cancel. Actor-facing routes may call list_notes/read_note only.
"""
import asyncio
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass, asdict
from pathlib import Path

from xhs_reader_sessions import Account, ReaderSessions
from xhs_web_reader import ReadUnavailable, ORIGIN

PROFILE = re.compile(r"profile-[0-9a-f]{32}")
ACCOUNT = re.compile(r"[A-Za-z0-9_-]{1,128}")
BLOCKING = {"login_required", "verification_required", "unexpected_navigation",
            "invalid_page", "confirmation_required", "account_mismatch", "account_unverified"}


@dataclass(frozen=True)
class Confirmed:
    account_id: str
    generation: int
    profile: str
    paused: bool = False


def _private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ReadUnavailable("unsafe_profile_directory")


class ProfileStore:
    """Private, crash-safe pointer to the last explicitly confirmed profile.

    Pending profiles are never selected by recovery. Old confirmed profiles
    are retained for manual recovery; creation is bounded instead of deleting
    any accepted data automatically. The process lock prevents two services
    from operating the same profile store.
    """
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private_directory(self.root)
        self.path = self.root / "confirmed.json"
        self._pending_profiles = set()
        self.fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.load()
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _require_open(self):
        if self.fd is None:
            raise ReadUnavailable("store_closed")

    def profile_path(self, name):
        self._require_open()
        if not isinstance(name, str) or not PROFILE.fullmatch(name):
            raise ReadUnavailable("invalid_profile")
        path = self.root / name
        _private_directory(path)
        return path

    def load(self):
        self._require_open()
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ReadUnavailable("invalid_login_state")
            with os.fdopen(fd, "rb") as stream:
                fd = None
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ReadUnavailable("invalid_login_state")
            data = json.loads(raw)
            record = Confirmed(**data)
            if (not isinstance(record.account_id, str) or not ACCOUNT.fullmatch(record.account_id)
                    or type(record.generation) is not int or record.generation < 1
                    or type(record.paused) is not bool):
                raise ReadUnavailable("invalid_login_state")
            self.profile_path(record.profile)
            return record
        except (ValueError, TypeError, OSError):
            raise ReadUnavailable("invalid_login_state") from None
        finally:
            if fd is not None:
                os.close(fd)

    def new_profile(self):
        self._require_open()
        if sum(1 for path in self.root.iterdir() if PROFILE.fullmatch(path.name)) >= 8:
            raise ReadUnavailable("profile_storage_full")
        name = "profile-" + uuid.uuid4().hex
        (self.root / name).mkdir(mode=0o700)
        self._pending_profiles.add(name)
        return name

    def discard_pending(self, name):
        self._require_open()
        current = self.load()
        if name not in self._pending_profiles or (current and current.profile == name):
            raise ReadUnavailable("confirmed_profile_protected")
        shutil.rmtree(self.profile_path(name))
        self._pending_profiles.discard(name)

    def _write(self, record):
        self._require_open()
        self.profile_path(record.profile)
        fd, name = tempfile.mkstemp(prefix=".confirmed-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(asdict(record), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            dirfd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def confirm(self, profile, account_id):
        if not isinstance(account_id, str) or not ACCOUNT.fullmatch(account_id):
            raise ReadUnavailable("account_unverified")
        self.profile_path(profile)
        old = self.load()
        if profile not in self._pending_profiles or (old and old.profile == profile):
            raise ReadUnavailable("fresh_profile_required")
        record = Confirmed(account_id, 1 if old is None else old.generation + 1, profile)
        self._write(record)
        self._pending_profiles.discard(profile)
        return record

    def pause(self):
        old = self.load()
        if old and not old.paused:
            self._write(Confirmed(old.account_id, old.generation, old.profile, True))


class LoginLifecycle:
    """Coordinates owner confirmation, persistent profile, and reader sessions.

    Runtime is injected: open(profile_path), close(), verify(page). Verification
    must use a trustworthy account identity from the real site in the same
    isolated profile and must not navigate the reading page. No browser secrets
    may be returned. This class intentionally does not implement that verifier.
    """
    def __init__(self, store, runtime, *, actor_allowed, clock=time.monotonic, origin=ORIGIN):
        self.store, self.runtime, self.clock = store, runtime, clock
        self.pending = None
        self.confirmation = None
        self.deadline = 0
        self.last_used = 0
        self.page = None
        self.active_profile = None
        self._lock = asyncio.Lock()
        self.sessions = ReaderSessions(account=self._identity, actor_allowed=actor_allowed,
                                       page=self._page_for_account, clock=clock, origin=origin)

    def _identity(self):
        record = self.store.load()
        if self.pending or record is None or record.paused:
            return None
        return Account(record.account_id, record.generation)

    async def _close(self):
        self.sessions.invalidate()
        await self.runtime.close()
        self.page = self.active_profile = None

    async def _open(self, name):
        if self.page is None or self.active_profile != name:
            await self._close()
            self.page = await self.runtime.open(self.store.profile_path(name))
            self.active_profile = name
        self.last_used = self.clock()
        return self.page

    async def _page_for_account(self, identity):
        record = self.store.load()
        if not record or self._identity() != identity:
            raise ReadUnavailable("session_changed")
        # Opening after ReaderSessions captured its epoch would invalidate the
        # operation; callers must have opened the confirmed profile first.
        if self.page is None or self.active_profile != record.profile:
            raise ReadUnavailable("session_unavailable")
        return self.page

    async def _cancel(self):
        if self.pending:
            name = self.pending
            await self._close()
            self.store.discard_pending(name)
            self.pending = self.confirmation = None
            self.deadline = 0

    async def _require_pending(self):
        if not self.pending:
            raise ReadUnavailable("login_not_started")
        if self.clock() >= self.deadline:
            await self._cancel()
            raise ReadUnavailable("login_expired")

    async def start(self):
        async with self._lock:
            await self._cancel()
            await self._close()
            self.pending = self.store.new_profile()
            self.deadline = self.clock() + 300
            try:
                page = await self._open(self.pending)
                prepare = getattr(self.runtime, 'prepare_login', None)
                prepared = await prepare(page) if prepare is not None else {}
            except BaseException:
                await self._cancel()
                raise
            return {"status": "pending", "expires_in": 300,
                    "qr_selected": bool(isinstance(prepared, dict) and prepared.get("qr_selected"))}

    async def frame(self):
        async with self._lock:
            await self._require_pending()
            data = await self.runtime.login_frame(self.page)
            await self._require_pending()
            return data

    async def candidate(self):
        async with self._lock:
            await self._require_pending()
            account = await self.runtime.verify(self.page)
            await self._require_pending()
            if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
                raise ReadUnavailable("account_unverified")
            self.confirmation = (account, secrets.token_urlsafe(24))
            return {"account_id": account, "confirmation": self.confirmation[1]}

    async def confirm(self, expected_account, confirmation):
        async with self._lock:
            await self._require_pending()
            if self.confirmation != (expected_account, confirmation):
                raise ReadUnavailable("confirmation_required")
            self.confirmation = None
            account = await self.runtime.verify(self.page)
            await self._require_pending()
            if (not isinstance(account, str) or not ACCOUNT.fullmatch(account)
                    or account != expected_account):
                raise ReadUnavailable("account_mismatch")
            # Close/flush the candidate before publishing the durable pointer.
            await self._close()
            await self._require_pending()
            record = self.store.confirm(self.pending, account)
            self.pending, self.confirmation, self.deadline = None, None, 0
            return {"status": "confirmed", "generation": record.generation}

    async def cancel(self):
        async with self._lock:
            await self._cancel()
            return {"status": "cancelled"}

    async def _verified(self):
        record = self.store.load()
        if self.pending or record is None or record.paused:
            raise ReadUnavailable("confirmation_required")
        page = await self._open(record.profile)
        try:
            actual = await self.runtime.verify(page)
            if actual != record.account_id:
                raise ReadUnavailable("account_mismatch")
        except ReadUnavailable as exc:
            if str(exc) in BLOCKING:
                self.store.pause()
                await self._close()
            raise

    async def _read(self, actor, method, **kwargs):
        async with self._lock:
            # Do not open a browser for a disabled/unknown actor.
            self.sessions._identity(actor)
            await self._verified()
            try:
                result = await method(actor, **kwargs)
            except ReadUnavailable as exc:
                if str(exc) in BLOCKING:
                    self.store.pause()
                    await self._close()
                raise
            await self._verified()
            self.last_used = self.clock()
            # Verify actor eligibility again after the account recheck.
            self.sessions._identity(actor)
            return result

    async def list_notes(self, actor, *, keyword=None):
        return await self._read(actor, self.sessions.list_notes, keyword=keyword)

    async def read_note(self, actor, handle, note_id):
        return await self._read(actor, self.sessions.read_note, handle=handle, note_id=note_id)

    async def reap_once(self):
        """Called by the dedicated service supervisor, not a browsing scheduler."""
        async with self._lock:
            now = self.clock()
            if self.pending and now >= self.deadline:
                await self._cancel()
                return "expired_login_closed"
            if not self.pending and self.page is not None and now - self.last_used >= 180:
                await self._close()
                return "idle_browser_closed"
            return "unchanged"

    async def status(self):
        async with self._lock:
            record = self.store.load()
            return {"confirmed": record is not None, "paused": bool(record and record.paused),
                    "pending": self.pending is not None, "running": self.page is not None,
                    "expires_in": max(0, int(self.deadline - self.clock())) if self.pending else 0}

    async def shutdown(self):
        async with self._lock:
            await self._cancel()
            await self._close()
            self.store.close()
