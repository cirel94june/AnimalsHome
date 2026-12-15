"""Actual Chromium fixture for Rednote's observed role=tab and zero-height host."""
import os
import unittest
from playwright.async_api import async_playwright
from xhs_pilot_runtime import RednoteRuntime, LOGIN, LOGIN_CARD
from xhs_web_reader import ReadUnavailable

BROWSER=os.environ.get("XHS_FIXTURE_CHROMIUM")
HTML="""<!doctype html><style>
.xhs-overseas-login-host{height:0}.xhs-adaptive-login-modal{position:fixed;inset:0;display:grid;place-items:center}
.xhs-login-card{width:420px;min-height:300px;background:white;padding:10px}
[hidden]{display:none!important}
</style><div class="xhs-overseas-login-host"><div class="xhs-adaptive-login-modal"><div class="xhs-login-card">
<button id="choose" onclick="this.hidden=true;document.querySelector('#tabs').hidden=false">Use phone or QR code</button>
<div id="tabs" role="tablist" hidden><button role="tab" aria-selected="true">Phone number</button>
<button role="tab" aria-selected="false" onclick="this.setAttribute('aria-selected','true');document.querySelector('#qr').hidden=false">QR code</button></div>
<div id="qr" hidden>SIMULATED QR REGION</div></div></div></div>
<button onclick="window.decoy=true">QR code</button>"""

@unittest.skipUnless(BROWSER,"requires isolated Chromium fixture executable")
class LoginLayoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw=await async_playwright().start()
        self.browser=await self.pw.chromium.launch(executable_path=BROWSER,headless=True,chromium_sandbox=True,args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        self.ctx=await self.browser.new_context(service_workers="block")
        self.page=await self.ctx.new_page()
        self.runtime=RednoteRuntime(proxy_port=1,hosts={"www.rednote.com"})
        async def route(r):
            if r.request.url==LOGIN:return await r.fulfill(status=200,content_type="text/html",body=HTML)
            await r.abort()
        await self.ctx.route("**/*",route)
    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()
    async def test_real_role_tab_and_zero_height_host(self):
        self.assertTrue((await self.runtime.prepare_login(self.page))["qr_selected"])
        self.assertFalse(await self.page.locator(".xhs-overseas-login-host").is_visible())
        self.assertTrue(await self.page.locator("#qr").is_visible())
        self.assertFalse(await self.page.evaluate("!!window.decoy"))
        data=await self.runtime.login_frame(self.page)
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertLess(len(data),1_500_000)
    async def test_direct_qr_layout_without_intermediate_button(self):
        direct=HTML.replace('<button id="choose" onclick="this.hidden=true;document.querySelector(\'#tabs\').hidden=false">Use phone or QR code</button>', '').replace('role="tablist" hidden','role="tablist"')
        await self.ctx.unroute("**/*")
        async def route(r):
            if r.request.url==LOGIN:
                return await r.fulfill(status=200,content_type="text/html",body=direct)
            await r.abort()
        await self.ctx.route("**/*",route)
        self.assertTrue((await self.runtime.prepare_login(self.page))["qr_selected"])
        self.assertTrue(await self.page.locator("#qr").is_visible())
        self.assertFalse(await self.page.evaluate("!!window.decoy"))

    async def test_ambiguous_card_rejected(self):
        await self.runtime.prepare_login(self.page)
        await self.page.locator(LOGIN_CARD).evaluate("(e)=>e.parentNode.append(e.cloneNode(true))")
        with self.assertRaisesRegex(ReadUnavailable,"login_frame_unavailable"):
            await self.runtime.login_frame(self.page)
    async def test_challenge_and_navigation_are_not_captured(self):
        await self.runtime.prepare_login(self.page)
        await self.page.evaluate("()=>{let e=document.createElement('div');e.className='captcha-container';e.style='position:fixed;inset:0';document.body.append(e)}")
        with self.assertRaisesRegex(ReadUnavailable,"verification_required"):
            await self.runtime.login_frame(self.page)
        await self.page.evaluate("()=>history.pushState({},'', '/explore')")
        with self.assertRaisesRegex(ReadUnavailable,"login_frame_unavailable"):
            await self.runtime.login_frame(self.page)

    async def _route_verification_pages(self, home_html):
        await self.ctx.unroute("**/*")
        async def route(request):
            from urllib.parse import urlsplit
            parsed=urlsplit(request.request.url)
            if parsed.scheme=="https" and parsed.netloc=="www.rednote.com" and parsed.path.rstrip("/")=="/login":
                return await request.fulfill(status=200,content_type="text/html",body=HTML)
            if parsed.scheme=="https" and parsed.netloc=="www.rednote.com" and parsed.path.rstrip("/")=="/zh":
                return await request.fulfill(status=200,content_type="text/html",body=home_html)
            return await request.abort()
        await self.ctx.route("**/*",route)
        self.runtime.context=self.ctx
        await self.page.goto(LOGIN)

    async def test_qr_approval_can_finish_while_original_tab_stays_on_login(self):
        account="0123456789abcdef01234567"
        await self._route_verification_pages(
            f'<nav><a href="/user/profile/{account}">Me</a></nav>')
        self.assertEqual(await self.runtime.verify(self.page),account)
        self.assertEqual(self.page.url,LOGIN)

    async def test_pending_login_without_approval_is_rejected_by_home_check(self):
        await self._route_verification_pages('<div class="xhs-overseas-login-host">login required</div>')
        with self.assertRaisesRegex(ReadUnavailable,"login_required"):
            await self.runtime.verify(self.page)
        self.assertEqual(self.page.url,LOGIN)

    async def test_unrecognized_profile_navigation_fails_closed(self):
        await self._route_verification_pages('<nav><a href="/user/profile/not-a-valid-id">Me</a></nav>')
        with self.assertRaisesRegex(ReadUnavailable,"account_unverified"):
            await self.runtime.verify(self.page)

    async def test_verification_challenge_on_home_fails_closed(self):
        await self._route_verification_pages('<div class="captcha-container" style="position:fixed;inset:0">verify</div>')
        with self.assertRaisesRegex(ReadUnavailable,"verification_required"):
            await self.runtime.verify(self.page)

    async def test_allowlisted_auth_subdomain_redirect_is_accepted_for_verification(self):
        account="0123456789abcdef01234567"
        await self._route_verification_pages(
            f'<nav><a href="/user/profile/{account}">Me</a></nav>')
        self.runtime.hosts=frozenset({"www.rednote.com","as.rednote.com"})
        async def auth_route(request):
            await request.fulfill(status=200,content_type="text/html",body="<main>authorization complete</main>")
        await self.ctx.route("https://as.rednote.com/**",auth_route)
        await self.page.goto("https://as.rednote.com/login/complete")
        self.assertEqual(await self.runtime.verify(self.page),account)
        self.assertEqual(self.page.url,"https://as.rednote.com/login/complete")

    async def test_auth_subdomain_is_rejected_when_not_in_network_allowlist(self):
        await self._route_verification_pages(
            '<nav><a href="/user/profile/0123456789abcdef01234567">Me</a></nav>')
        async def auth_route(request):
            await request.fulfill(status=200,content_type="text/html",body="<main>authorization complete</main>")
        await self.ctx.route("https://as.rednote.com/**",auth_route)
        await self.page.goto("https://as.rednote.com/login/complete")
        with self.assertRaisesRegex(ReadUnavailable,"unexpected_navigation_pending_as_rednote_com"):
            await self.runtime.verify(self.page)

    async def test_domestic_origin_is_not_implicitly_trusted_for_qr_callback(self):
        await self._route_verification_pages(
            '<nav><a href="/user/profile/0123456789abcdef01234567">Me</a></nav>')
        async def domestic_route(request):
            await request.fulfill(status=200,content_type="text/html",body="<main>callback</main>")
        await self.ctx.route("https://www.xiaohongshu.com/**",domestic_route)
        await self.page.goto("https://www.xiaohongshu.com/login/complete")
        with self.assertRaisesRegex(ReadUnavailable,"unexpected_navigation_pending_www_xiaohongshu_com"):
            await self.runtime.verify(self.page)

    async def _route_home_auth_redirect(self, *, auth_allowed):
        await self.ctx.unroute("**/*")
        account="0123456789abcdef01234567"
        async def route(request):
            from urllib.parse import urlsplit
            u=urlsplit(request.request.url)
            if u.scheme=="https" and u.netloc=="www.rednote.com" and u.path=="/login":
                return await request.fulfill(status=200,content_type="text/html",body=HTML)
            if u.scheme=="https" and u.netloc=="as.rednote.com" and u.path=="/authorized/home":
                body=f'<nav><a href="/user/profile/{account}">Me</a></nav>'
                return await request.fulfill(status=200,content_type="text/html",body=body)
            return await request.abort()
        await self.ctx.route("**/*",route)
        self.runtime.hosts=frozenset({"www.rednote.com","as.rednote.com"} if auth_allowed else {"www.rednote.com"})
        self.runtime.context=self.ctx
        await self.page.goto(LOGIN)
        check=await self.ctx.new_page()
        original_goto=check.goto
        async def goto_auth(_url,**kwargs):
            return await original_goto("https://as.rednote.com/authorized/home",**kwargs)
        check.goto=goto_auth
        async def new_page():
            return check
        self.runtime.context.new_page=new_page
        return account

    async def test_home_verification_tab_accepts_allowlisted_auth_redirect(self):
        account=await self._route_home_auth_redirect(auth_allowed=True)
        self.assertEqual(await self.runtime.verify(self.page),account)

    async def test_home_verification_tab_rejects_auth_redirect_missing_from_allowlist(self):
        await self._route_home_auth_redirect(auth_allowed=False)
        with self.assertRaisesRegex(ReadUnavailable,"unexpected_navigation_home_check_as_rednote_com"):
            await self.runtime.verify(self.page)

    async def test_unlisted_auth_host_is_reported_without_url_path_or_query(self):
        async def unknown_route(request):
            await request.fulfill(status=200,content_type="text/html",body="<main>callback</main>")
        await self.ctx.route("https://passport.xiaohongshu.com/**",unknown_route)
        await self.page.goto("https://passport.xiaohongshu.com/oauth/callback?token=DO_NOT_LEAK")
        with self.assertRaises(ReadUnavailable) as caught:
            await self.runtime.verify(self.page)
        message=str(caught.exception)
        self.assertEqual(message,"unexpected_navigation_pending_passport_xiaohongshu_com")
        self.assertNotIn("callback",message)
        self.assertNotIn("DO_NOT_LEAK",message)
        self.assertNotIn("https://",message)
