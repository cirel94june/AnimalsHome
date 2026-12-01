"""Sandboxed Chromium profile persistence using only synthetic offline pages."""
import os
import tempfile
import unittest
from pathlib import Path

from xhs_login_lifecycle import ProfileStore, LoginLifecycle
from test_xhs_web_reader import NOTE
from xhs_web_reader import ORIGIN

BROWSER = os.environ.get("XHS_FIXTURE_CHROMIUM")
HOME = f"""<html><body><section class="note-item">
<a href="/explore/{NOTE}">打开</a><div class="title">测试笔记</div></section></body></html>"""
DETAIL = """<html><body><div id="noteContainer">
<div id="detail-title">测试标题</div><div id="detail-desc">测试正文</div></div></body></html>"""


class OfflineRuntime:
    """Fixture only: localStorage represents the simulated site's account."""
    def __init__(self, pw):
        self.pw = pw
        self.context = None
        self.page = None

    async def open(self, path):
        self.context = await self.pw.chromium.launch_persistent_context(
            str(path), executable_path=BROWSER, chromium_sandbox=True, headless=True,
            service_workers="block", accept_downloads=False,
            args=["--disable-dev-shm-usage","--disable-quic","--no-proxy-server",
                  "--host-resolver-rules=MAP * ~NOTFOUND"])
        async def route_request(route):
            if route.request.method != "GET":
                return await route.abort()
            if route.request.url == ORIGIN+"/explore":
                return await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=HOME)
            if route.request.url == ORIGIN+"/explore/"+NOTE:
                return await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=DETAIL)
            await route.abort()
        async def close_socket(ws):
            await ws.close()
        await self.context.route("**/*",route_request)
        await self.context.route_web_socket("**/*",close_socket)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        await self.page.goto(ORIGIN+"/explore")
        return self.page

    async def verify(self, page):
        return await page.evaluate("() => localStorage.getItem('fixture-account')")

    async def close(self):
        if self.context:
            await self.context.close()
        self.context = self.page = None


@unittest.skipUnless(BROWSER, "set XHS_FIXTURE_CHROMIUM to run offline Chromium profile test")
class BrowserLoginFixtures(unittest.IsolatedAsyncioTestCase):
    async def test_real_profile_persists_and_pending_cancel_keeps_previous(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)/"profiles"
                runtime=OfflineRuntime(pw)
                store=ProfileStore(root)
                service=LoginLifecycle(store,runtime,actor_allowed=lambda a:a in {"aion","connor","ai3"})
                try:
                    await service.start()
                    await runtime.page.evaluate("() => localStorage.setItem('fixture-account','test-account')")
                    candidate=await service.candidate()
                    await service.confirm(candidate["account_id"],candidate["confirmation"])
                    original=store.load()
                    await service.shutdown()
                    store=ProfileStore(root)
                    service=LoginLifecycle(store,runtime,actor_allowed=lambda a:a in {"aion","connor","ai3"})
                    a=await service.list_notes("aion")
                    b=await service.list_notes("connor")
                    for actor,record in [("aion",a),("connor",b)]:
                        result=await service.read_note(actor,record["handle"],NOTE)
                        self.assertEqual(result["data"]["note"]["desc"],"测试正文")
                    await service.start()
                    await runtime.page.evaluate("() => localStorage.setItem('fixture-account','other-account')")
                    await service.candidate()
                    await service.cancel()
                    self.assertEqual(store.load(),original)
                    self.assertEqual((await service.list_notes("ai3"))["feeds"][0]["id"],NOTE)
                finally:
                    await service.shutdown()
