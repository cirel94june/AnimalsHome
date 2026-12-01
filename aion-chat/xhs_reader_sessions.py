"""Session boundary for the dedicated, confirmed Xiaohongshu browser.

This module is not a public endpoint or a login implementation. The trusted
application supplies the current confirmed account generation, allowed actor,
and already-isolated browser page. No session credentials leave the browser.
"""
import asyncio
import secrets
import time
from dataclasses import dataclass

from xhs_web_reader import PageReader, ReadUnavailable, ORIGIN


@dataclass(frozen=True)
class Account:
    account_id: str
    generation: int


@dataclass
class Listing:
    actor: str
    account: Account
    reader: PageReader
    expires_at: float


class ReaderSessions:
    """Serialize page access, keeping independently scoped listing handles.

    The provider must supply a fresh page for a confirmed account, and the
    account callback must reflect logout/disable/switch immediately. Call
    invalidate on any browser replacement even for the same account.
    """
    def __init__(self, *, account, actor_allowed, page, clock=time.monotonic, origin=ORIGIN):
        self._account = account
        self._actor_allowed = actor_allowed
        self._page = page
        self._origin = origin
        self._clock = clock
        self._epoch = 0
        self._listings = {}
        self._blocked_account = None
        self._lock = asyncio.Lock()

    def invalidate(self):
        self._epoch += 1
        self._listings.clear()

    def _identity(self, actor):
        current = self._account()
        if (not isinstance(current, Account) or not current.account_id
                or type(current.generation) is not int or current.generation < 0
                or not self._actor_allowed(actor)):
            raise ReadUnavailable("session_unavailable")
        if current == self._blocked_account:
            raise ReadUnavailable("confirmation_required")
        return current

    def _check(self, actor, identity, epoch):
        if epoch != self._epoch or self._identity(actor) != identity:
            raise ReadUnavailable("session_changed")

    def _prune(self, current):
        now = self._clock()
        self._listings = {key: value for key, value in self._listings.items()
                          if value.expires_at > now and value.account == current}

    async def _read(self, reader, operation, *, identity, **kwargs):
        try:
            return await reader.read(operation, **kwargs)
        except ReadUnavailable as exc:
            # Account-level failures invalidate every animal's pending selection.
            if str(exc) in {"login_required", "verification_required", "unexpected_navigation", "invalid_page"}:
                self.invalidate()
                # A verified new account generation is required to resume.
                self._blocked_account = identity
            raise

    async def list_notes(self, actor, *, keyword=None):
        identity, epoch = self._identity(actor), self._epoch
        async with self._lock:
            self._check(actor, identity, epoch)
            self._prune(identity)
            # A new listing invalidates that actor's previous selection only.
            self._listings = {key: value for key, value in self._listings.items()
                              if value.actor != actor}
            if len(self._listings) >= 8:
                raise ReadUnavailable("too_many_sessions")
            page = await self._page(identity)
            self._check(actor, identity, epoch)
            reader = PageReader(page, origin=self._origin)
            if keyword is None:
                result = await self._read(reader, "list-feeds", identity=identity)
            else:
                result = await self._read(reader, "search", identity=identity, keyword=keyword)
            self._check(actor, identity, epoch)
            handle = secrets.token_urlsafe(24)
            if result["feeds"]:
                self._listings[handle] = Listing(actor, identity, reader, self._clock()+180)
            # Site-specific query parameters remain inside the reader.
            cards = [{k: v for k, v in row.items() if k != "xsec_token"}
                     for row in result["feeds"]]
            return {"success": True, "feeds": cards, "handle": handle if cards else ""}

    async def read_note(self, actor, handle, note_id):
        identity, epoch = self._identity(actor), self._epoch
        async with self._lock:
            self._check(actor, identity, epoch)
            self._prune(identity)
            if not isinstance(handle, str) or len(handle) > 80:
                raise ReadUnavailable("invalid_session")
            entry = self._listings.get(handle)
            if entry is None or entry.actor != actor or entry.account != identity:
                raise ReadUnavailable("invalid_session")
            # Consume before I/O, including failures and cancellations.
            del self._listings[handle]
            result = await self._read(entry.reader, "get-feed-detail", identity=identity, note_id=note_id)
            self._check(actor, identity, epoch)
            return result
