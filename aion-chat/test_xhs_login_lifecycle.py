"""Persistent-profile lifecycle tests; use only disposable profiles and fake pages."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xhs_login_lifecycle import ProfileStore, LoginLifecycle
from xhs_web_reader import ReadUnavailable
from test_xhs_web_reader import FakePage, NOTE, snap


class Runtime:
    def __init__(self):
        self.opened = []
        self.page = None
        self.account = "test-account"
        self.fail_close = False

    async def open(self, path):
        self.opened.append(path)
        self.page = FakePage(snap())
        return self.page

    async def close(self):
        if self.fail_close:
            raise RuntimeError("close failed")
        self.page = None

    async def verify(self, page):
        if page is not self.page:
            raise AssertionError("incorrect browser page")
        return self.account


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "profiles"
        self.store = ProfileStore(self.root)
        self.addCleanup(self.store.close)

    def test_confirmed_pointer_survives_restart_pending_does_not(self):
        old = self.store.new_profile()
        self.store.confirm(old,"test-account")
        pending = self.store.new_profile()
        self.store.close()
        with_store = ProfileStore(self.root)
        try:
            self.assertEqual(with_store.load().profile,old)
            with self.assertRaises(ReadUnavailable):
                with_store.confirm(pending,"other")
            self.assertTrue((self.root/pending).is_dir())
        finally:
            with_store.close()

    def test_old_accepted_profiles_are_protected(self):
        old = self.store.new_profile()
        self.store.confirm(old,"test-account")
        new = self.store.new_profile()
        self.store.confirm(new,"new-account")
        for profile in (old,new):
            with self.assertRaises(ReadUnavailable):
                self.store.discard_pending(profile)
            self.assertTrue((self.root/profile).is_dir())
        self.assertEqual(self.store.load().generation,2)

    def test_permissions_and_exclusive_process_lock(self):
        old = self.store.new_profile()
        self.store.confirm(old,"test-account")
        self.assertEqual(self.root.stat().st_mode & 0o777,0o700)
        self.assertEqual((self.root/old).stat().st_mode & 0o777,0o700)
        self.assertEqual((self.root/"confirmed.json").stat().st_mode & 0o777,0o600)
        with self.assertRaises(BlockingIOError):
            ProfileStore(self.root)

    def test_invalid_or_symlink_profile_fails_closed(self):
        with self.assertRaises(ReadUnavailable):
            self.store.profile_path("../outside")
        name = "profile-"+"a"*32
        (self.root/name).symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ReadUnavailable):
            self.store.profile_path(name)

    def test_invalid_state_does_not_silently_reset(self):
        profile=self.store.new_profile()
        self.store.confirm(profile,"test-account")
        (self.root/"confirmed.json").write_text("broken")
        with self.assertRaises(ReadUnavailable):
            self.store.load()
        self.assertEqual((self.root/"confirmed.json").read_text(),"broken")

    def test_atomic_replace_failure_preserves_previous_login(self):
        old=self.store.new_profile()
        self.store.confirm(old,"test-account")
        pending=self.store.new_profile()
        with patch("xhs_login_lifecycle.os.replace",side_effect=OSError("test failure")):
            with self.assertRaises(OSError):
                self.store.confirm(pending,"other")
        self.assertEqual(self.store.load().profile,old)
        self.store.discard_pending(pending)
        self.assertTrue((self.root/old).is_dir())

    def test_pause_survives_restart(self):
        self.store.confirm(self.store.new_profile(),"test-account")
        self.store.pause()
        self.store.close()
        new_store=ProfileStore(self.root)
        try:
            self.assertTrue(new_store.load().paused)
        finally:
            new_store.close()


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"profiles"
        self.store=ProfileStore(self.root)
        self.runtime=Runtime()
        self.allowed={"aion","connor","ai3"}
        self.now=1
        self.service=LoginLifecycle(self.store,self.runtime,actor_allowed=lambda a:a in self.allowed,clock=lambda:self.now)

    async def asyncTearDown(self):
        self.runtime.fail_close=False
        if self.store.fd is not None:
            await self.service.shutdown()

    async def login(self):
        await self.service.start()
        candidate=await self.service.candidate()
        await self.service.confirm(candidate["account_id"],candidate["confirmation"])
        return self.store.load()

    async def test_cancel_keeps_previous_profile_and_reopens_it(self):
        old=await self.login()
        await self.service.start()
        pending=self.service.pending
        with self.assertRaises(ReadUnavailable):
            await self.service.list_notes("aion")
        await self.service.cancel()
        self.assertEqual(self.store.load(),old)
        self.assertFalse((self.root/pending).exists())
        result=await self.service.list_notes("aion")
        self.assertEqual(result["feeds"][0]["id"],NOTE)
        self.assertEqual(self.runtime.opened[-1],self.root/old.profile)

    async def test_unconfirmed_or_stale_nonce_cannot_replace(self):
        old=await self.login()
        await self.service.start()
        first=await self.service.candidate()
        await self.service.start()
        second=await self.service.candidate()
        with self.assertRaises(ReadUnavailable):
            await self.service.confirm(first["account_id"],first["confirmation"])
        self.assertEqual(self.store.load(),old)
        await self.service.confirm(second["account_id"],second["confirmation"])
        self.assertEqual(self.store.load().generation,old.generation+1)

    async def test_account_changed_before_confirmation(self):
        old=await self.login()
        await self.service.start()
        c=await self.service.candidate()
        self.runtime.account="different"
        with self.assertRaisesRegex(ReadUnavailable,"account_mismatch"):
            await self.service.confirm(c["account_id"],c["confirmation"])
        self.assertEqual(self.store.load(),old)

    async def test_expired_login_cannot_replace_old(self):
        old=await self.login()
        await self.service.start()
        c=await self.service.candidate()
        self.now+=301
        with self.assertRaisesRegex(ReadUnavailable,"login_expired"):
            await self.service.confirm(c["account_id"],c["confirmation"])
        self.assertEqual(self.store.load(),old)
        self.assertIsNone(self.service.pending)

    async def test_close_failure_does_not_publish_candidate(self):
        old=await self.login()
        await self.service.start()
        c=await self.service.candidate()
        self.runtime.fail_close=True
        with self.assertRaises(RuntimeError):
            await self.service.confirm(c["account_id"],c["confirmation"])
        self.assertEqual(self.store.load(),old)

    async def test_restart_reopens_confirmed_profile_and_verifies(self):
        old=await self.login()
        await self.service.shutdown()
        self.store=ProfileStore(self.root)
        self.service=LoginLifecycle(self.store,self.runtime,actor_allowed=lambda a:a in self.allowed)
        result=await self.service.list_notes("aion")
        self.assertEqual(result["feeds"][0]["id"],NOTE)
        self.assertEqual(self.runtime.opened[-1],self.root/old.profile)

    async def test_read_and_cross_actor_isolation(self):
        await self.login()
        a=await self.service.list_notes("aion")
        b=await self.service.list_notes("connor")
        with self.assertRaises(ReadUnavailable):
            await self.service.read_note("connor",a["handle"],NOTE)
        self.runtime.page.value=snap(detail={"desc":"synthetic body"})
        result=await self.service.read_note("aion",a["handle"],NOTE)
        self.assertEqual(result["data"]["note"]["desc"],"synthetic body")
        result=await self.service.read_note("connor",b["handle"],NOTE)
        self.assertEqual(result["data"]["note"]["desc"],"synthetic body")

    async def test_verification_failure_persists_pause(self):
        await self.login()
        a=await self.service.list_notes("aion")
        self.runtime.page.value=snap(challenge=True)
        with self.assertRaisesRegex(ReadUnavailable,"verification_required"):
            await self.service.read_note("aion",a["handle"],NOTE)
        self.assertTrue(self.store.load().paused)
        await self.service.shutdown()
        self.store=ProfileStore(self.root)
        self.service=LoginLifecycle(self.store,self.runtime,actor_allowed=lambda a:a in self.allowed)
        before=len(self.runtime.opened)
        with self.assertRaises(ReadUnavailable):
            await self.service.list_notes("connor")
        self.assertEqual(len(self.runtime.opened),before)
        await self.login()
        self.assertFalse(self.store.load().paused)

    async def test_unexpected_account_at_read_pauses_without_result(self):
        await self.login()
        self.runtime.account="different"
        with self.assertRaisesRegex(ReadUnavailable,"account_mismatch"):
            await self.service.list_notes("aion")
        self.assertTrue(self.store.load().paused)

    async def test_disabled_actor_never_opens_browser(self):
        await self.login()
        before=len(self.runtime.opened)
        self.allowed.remove("aion")
        with self.assertRaises(ReadUnavailable):
            await self.service.list_notes("aion")
        self.assertEqual(len(self.runtime.opened),before)

    async def test_reaper_expires_pending_and_preserves_old_login(self):
        old=await self.login()
        await self.service.start()
        self.assertTrue((await self.service.status())["pending"])
        self.now+=301
        self.assertEqual(await self.service.reap_once(),"expired_login_closed")
        self.assertEqual(self.store.load(),old)
        self.assertFalse((await self.service.status())["running"])

    async def test_idle_browser_reclaimed_and_confirmed_login_reusable(self):
        old=await self.login()
        result=await self.service.list_notes("aion")
        self.now+=180
        self.assertEqual(await self.service.reap_once(),"idle_browser_closed")
        self.assertFalse((await self.service.status())["running"])
        with self.assertRaises(ReadUnavailable):
            await self.service.read_note("aion",result["handle"],NOTE)
        self.assertEqual(self.store.load(),old)
        self.assertTrue((await self.service.list_notes("ai3"))["feeds"])
