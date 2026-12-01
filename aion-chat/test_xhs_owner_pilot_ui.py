"""Offline real-browser operation of the owner pilot UI; never contacts Rednote."""
import os
import unittest
from pathlib import Path
from playwright.async_api import async_playwright

BROWSER=os.environ.get("XHS_FIXTURE_CHROMIUM")
BASE="https://fixture.invalid"
PAGE=Path(__file__).parent/"static/xhs-owner-pilot.html"
PNG="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=="

@unittest.skipUnless(BROWSER,"requires the isolated Chromium fixture executable")
class PilotUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw=await async_playwright().start()
        self.browser=await self.pw.chromium.launch(executable_path=BROWSER,headless=True,chromium_sandbox=True)
        self.context=await self.browser.new_context(viewport={"width":390,"height":844},service_workers="block")
        self.page=await self.context.new_page()
        self.calls=[]
        self.confirmed=False
        self.pending=False
        self.deny=False
        self.qr=False
        self.candidate_error=None
        self.errors=[]
        self.page.on("pageerror",lambda e:self.errors.append(str(e)))
        async def route(r):
            url=r.request.url
            if url==BASE+"/xhs-owner-pilot":
                return await r.fulfill(status=200,content_type="text/html; charset=utf-8",body=PAGE.read_text())
            prefix=BASE+"/api/xhs-lite/owner-pilot/"
            if not url.startswith(prefix):
                return await r.abort()
            op=url[len(prefix):]
            self.calls.append((op,r.request.post_data_json))
            self.assertEqual(r.request.headers["x-requested-with"],"AnimalsHome")
            if self.deny:
                return await r.fulfill(status=403,json={"ok":False,"error":"owner_required"})
            if op=="status":v={"confirmed":self.confirmed,"paused":False,"pending":self.pending,"expires_in":300 if self.pending else 0}
            elif op=="start":self.pending=True;v={"status":"pending","expires_in":300,"qr_selected":self.qr}
            elif op=="frame":v={"png":PNG}
            elif op=="candidate":
                if self.candidate_error:
                    return await r.fulfill(status=200,json={"ok":False,"error":self.candidate_error})
                v={"account_id":"fixture_account","confirmation":"fixture_token"}
            elif op=="confirm":self.pending=False;self.confirmed=True;v={"status":"confirmed"}
            elif op=="cancel":self.pending=False;v={"status":"cancelled"}
            elif op=="list":v={"feeds":[{"id":"a"*24,"title":"<img src=x onerror=alert(1)>","author":"测试作者"}],"handle":"fixture_handle"}
            elif op=="read":v={"data":{"note":{"title":"测试标题","desc":"真实正文的模拟内容"}}}
            else:raise AssertionError(op)
            await r.fulfill(status=200,json={"ok":True,"result":v})
        await self.context.route("**/*",route)
    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()
    async def click(self,id):
        await self.page.locator("#"+id).click()
        await self.page.wait_for_function("!document.getElementById('status').disabled")
    async def open(self):
        await self.page.goto(BASE+"/xhs-owner-pilot")
        await self.page.wait_for_function("!document.getElementById('status').disabled")
    async def test_complete_manual_flow(self):
        await self.open()
        self.assertTrue(await self.page.locator("#list").is_disabled())
        await self.click("start")
        self.assertIn("尚未识别二维码",await self.page.locator("#loginHint").inner_text())
        self.assertTrue(await self.page.locator("#list").is_disabled())
        await self.click("frameBtn")
        self.assertTrue(await self.page.locator("#frame").is_visible())
        await self.click("candidate")
        self.assertFalse(await self.page.locator("#frame").is_visible())
        self.assertTrue(await self.page.locator("#confirm").is_enabled())
        await self.click("confirm")
        self.assertTrue(await self.page.locator("#list").is_enabled())
        await self.click("list")
        self.assertIn("<img",await self.page.locator("#notes button").inner_text())
        self.assertEqual(await self.page.locator("#notes img").count(),0)
        await self.page.locator("#notes button").click()
        await self.page.wait_for_function("!document.getElementById('status').disabled")
        self.assertIn("真实正文的模拟内容",await self.page.locator("#body").inner_text())
        self.assertEqual([x[0] for x in self.calls],["status","start","frame","candidate","confirm","list","read"])
        self.assertEqual(self.calls[4][1],{"account_id":"fixture_account","confirmation":"fixture_token"})
        self.assertEqual(self.errors,[])
    async def test_cancel_keeps_old_confirmed_and_clears_frame(self):
        self.confirmed=True
        await self.open()
        await self.click("start")
        await self.click("frameBtn")
        await self.click("cancel")
        self.assertFalse(await self.page.locator("#frame").is_visible())
        self.assertTrue(await self.page.locator("#list").is_enabled())
        self.assertFalse(self.pending)
    async def test_no_owner_no_login_controls(self):
        self.deny=True
        await self.open()
        self.assertIn("Cloudflare Access",await self.page.locator("#state").inner_text())
        for id in ("start","frameBtn","candidate","confirm","list"):
            self.assertTrue(await self.page.locator("#"+id).is_disabled())
        self.assertEqual([x[0] for x in self.calls],["status"])

    async def test_candidate_error_shows_backend_code_and_keeps_pending_retry(self):
        await self.open()
        await self.click("start")
        self.candidate_error="unexpected_navigation"
        await self.click("candidate")
        self.assertIn("跳转到了尚未获准识别的地址",await self.page.locator("#state").inner_text())
        self.assertIn("原因代码：unexpected_navigation",await self.page.locator("#state").inner_text())
        self.assertIn("等待本人登录确认",await self.page.locator("#statusText").inner_text())
        self.assertTrue(await self.page.locator("#candidate").is_enabled())
        self.assertTrue(await self.page.locator("#confirm").is_disabled())
        self.candidate_error="unknown_safe_code"
        await self.click("candidate")
        self.assertIn("原因代码：unknown_safe_code",await self.page.locator("#state").inner_text())
        self.assertTrue(await self.page.locator("#candidate").is_enabled())
