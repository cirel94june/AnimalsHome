"""Session isolation tests with synthetic readers and confirmed accounts."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from xhs_reader_sessions import Account, ReaderSessions
from xhs_web_reader import ReadUnavailable
from test_xhs_web_reader import NOTE, OTHER


class SessionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.current = Account("test-account", 1)
        self.allowed = {"aion", "connor", "ai3"}
        self.now = 10
        self.page = AsyncMock(return_value=object())
        self.sessions = ReaderSessions(account=lambda:self.current,
            actor_allowed=lambda actor:actor in self.allowed, page=self.page, clock=lambda:self.now)
        self.readers = []
        def factory(page, **kwargs):
            reader=AsyncMock()
            note=NOTE if not self.readers else OTHER
            reader.read.return_value={"success":True,"feeds":[{"id":note,"title":"fixture","xsec_token":"private-example"}]}
            self.readers.append(reader)
            return reader
        self.patch=patch("xhs_reader_sessions.PageReader",side_effect=factory)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    async def test_independent_listings_and_no_token_exposure(self):
        a=await self.sessions.list_notes("aion")
        b=await self.sessions.list_notes("connor")
        self.assertNotEqual(a["handle"],b["handle"])
        self.assertNotIn("private-example",str(a))
        self.assertNotIn("private-example",str(b))
        with self.assertRaisesRegex(ReadUnavailable,"invalid_session"):
            await self.sessions.read_note("connor",a["handle"],NOTE)
        self.readers[0].read.return_value={"success":True,"data":{"note":{"desc":"a"}}}
        self.readers[1].read.return_value={"success":True,"data":{"note":{"desc":"b"}}}
        self.assertEqual((await self.sessions.read_note("aion",a["handle"],NOTE))["data"]["note"]["desc"],"a")
        self.assertEqual((await self.sessions.read_note("connor",b["handle"],OTHER))["data"]["note"]["desc"],"b")
        with self.assertRaises(ReadUnavailable):
            await self.sessions.read_note("aion",a["handle"],NOTE)

    async def test_account_change_revokes_old_handle(self):
        a=await self.sessions.list_notes("aion")
        self.current=Account("another-account",2)
        with self.assertRaises(ReadUnavailable):
            await self.sessions.read_note("aion",a["handle"],NOTE)
        self.assertEqual(self.readers[0].read.await_count,1)

    async def test_same_account_generation_change_revokes(self):
        a=await self.sessions.list_notes("aion")
        self.current=Account("test-account",2)
        with self.assertRaises(ReadUnavailable):
            await self.sessions.read_note("aion",a["handle"],NOTE)

    async def test_expiry_and_explicit_invalidation(self):
        a=await self.sessions.list_notes("aion")
        self.now+=181
        with self.assertRaises(ReadUnavailable):
            await self.sessions.read_note("aion",a["handle"],NOTE)
        b=await self.sessions.list_notes("aion")
        self.sessions.invalidate()
        with self.assertRaises(ReadUnavailable):
            await self.sessions.read_note("aion",b["handle"],OTHER)

    async def test_disabled_actor_and_unconfirmed_account(self):
        self.allowed.remove("aion")
        with self.assertRaises(ReadUnavailable):
            await self.sessions.list_notes("aion")
        self.current=None
        with self.assertRaises(ReadUnavailable):
            await self.sessions.list_notes("connor")
        self.page.assert_not_awaited()

    async def test_account_changes_during_read_no_result(self):
        a=await self.sessions.list_notes("aion")
        async def change(*args,**kwargs):
            self.current=Account("another-account",2)
            return {"success":True,"data":{"note":{"desc":"not returned"}}}
        self.readers[0].read.side_effect=change
        with self.assertRaisesRegex(ReadUnavailable,"session_changed"):
            await self.sessions.read_note("aion",a["handle"],NOTE)

    async def test_new_listing_only_invalidates_same_actor(self):
        a=await self.sessions.list_notes("aion")
        b=await self.sessions.list_notes("connor")
        await self.sessions.list_notes("aion")
        with self.assertRaises(ReadUnavailable):
            await self.sessions.read_note("aion",a["handle"],NOTE)
        await self.sessions.read_note("connor",b["handle"],OTHER)

    async def test_failed_or_cancelled_detail_is_consumed(self):
        for exc in (ReadUnavailable("detail_unavailable"),asyncio.CancelledError()):
            a=await self.sessions.list_notes("aion")
            self.readers[-1].read.side_effect=exc
            with self.assertRaises(type(exc)):
                await self.sessions.read_note("aion",a["handle"],NOTE)
            with self.assertRaisesRegex(ReadUnavailable,"invalid_session"):
                await self.sessions.read_note("aion",a["handle"],NOTE)

    async def test_queued_operation_cannot_cross_account_change(self):
        entered=asyncio.Event()
        release=asyncio.Event()
        async def blocked(identity):
            entered.set()
            await release.wait()
            return object()
        self.page.side_effect=blocked
        first=asyncio.create_task(self.sessions.list_notes("aion"))
        await entered.wait()
        second=asyncio.create_task(self.sessions.list_notes("connor"))
        await asyncio.sleep(0)
        self.current=Account("another-account",2)
        release.set()
        for task in (first,second):
            with self.assertRaises(ReadUnavailable):
                await task
        self.assertEqual(self.page.await_count,1)

    async def test_challenge_revokes_other_animals_pending_links(self):
        a=await self.sessions.list_notes("aion")
        b=await self.sessions.list_notes("connor")
        self.readers[0].read.side_effect=ReadUnavailable("verification_required")
        with self.assertRaisesRegex(ReadUnavailable,"verification_required"):
            await self.sessions.read_note("aion",a["handle"],NOTE)
        with self.assertRaisesRegex(ReadUnavailable,"confirmation_required"):
            await self.sessions.read_note("connor",b["handle"],OTHER)
        with self.assertRaisesRegex(ReadUnavailable,"confirmation_required"):
            await self.sessions.list_notes("connor")
        self.assertEqual(self.readers[1].read.await_count,1)
        self.current=Account("test-account",2)
        await self.sessions.list_notes("connor")
