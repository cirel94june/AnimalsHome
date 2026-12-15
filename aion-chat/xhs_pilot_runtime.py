"""Real, dedicated Rednote browser runtime for the owner-only pilot.

No cookie export, browser scripting endpoint, automatic login or challenge
handling. Browser networking must be restricted by the service namespace;
the local proxy is the sole HTTPS egress. Account identity is taken from
the site's visible own-profile navigation, not a note author or cookie.
"""
import asyncio
import re
from urllib.parse import urlsplit
from xhs_web_reader import REDNOTE_ORIGIN, ReadUnavailable

LOGIN = REDNOTE_ORIGIN + "/login"
HOME = REDNOTE_ORIGIN + "/zh"
BROWSER = "/opt/animalshome-browser-pilot/browsers/chromium_headless_shell-1200/chrome-headless-shell-linux64/chrome-headless-shell"
PROFILE_PATH = re.compile(r"/user/profile/([0-9a-f]{24})")
CHOICE = re.compile(r"^(Use phone or QR code|使用手机号或二维码|使用手机号码或二维码)$", re.I)
QR = re.compile(r"^(QR code|二维码|扫码登录)$", re.I)
# The outer host has zero layout height; the actual modal card is visible.
LOGIN_CARD = ".xhs-overseas-login-host .xhs-adaptive-login-modal .xhs-login-card:visible"
OWN_NAV = r"""() => {
    const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
    const ids = new Set();
    for (const a of document.querySelectorAll('nav a[href], aside a[href], .side-bar a[href], .sidebar a[href]')) {
        if (!visible(a) || !/^(Me|My profile|Profile|我|我的|我的主页)$/i.test((a.innerText||a.getAttribute('aria-label')||'').trim())) continue;
        const u = new URL(a.href,location.href);
        if (u.origin !== location.origin) continue;
        const match = u.pathname.match(/^\/user\/profile\/([0-9a-f]{24})$/);
        if (match) ids.add(match[1]);
    }
    return Array.from(ids);
}"""
VERIFY_MARKERS = """() => {
    const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
    return {login: location.pathname === '/login' || Array.from(document.querySelectorAll('.login-container,.login-modal,.xhs-overseas-login-host')).some(visible),
        challenge: Array.from(document.querySelectorAll('.captcha-container,.verify-container,.security-verification,#captcha')).some(visible)};
}"""


class RednoteRuntime:
    def __init__(self, *, proxy_port, hosts, executable=BROWSER):
        self.proxy_port = proxy_port
        self.hosts = frozenset(hosts)
        self.executable = executable
        self.driver = self.context = self.page = None

    async def open(self, profile):
        await self.close()
        from playwright.async_api import async_playwright
        self.driver = await async_playwright().start()
        try:
            self.context = await self.driver.chromium.launch_persistent_context(
                str(profile), executable_path=self.executable, chromium_sandbox=True, headless=True,
                proxy={"server":f"http://127.0.0.1:{self.proxy_port}"},
                viewport={"width":1280,"height":800}, service_workers="block",
                accept_downloads=False, ignore_https_errors=False,
                args=["--disable-quic","--disable-dev-shm-usage","--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                      "--proxy-bypass-list=<-loopback>","--no-first-run"])
            async def guard(route):
                try:
                    p=urlsplit(route.request.url)
                    if p.scheme=="https" and p.netloc in self.hosts:
                        await route.continue_()
                        return
                except ValueError:
                    pass
                await route.abort()
            await self.context.route("**/*",guard)
            async def close_ws(ws):await ws.close()
            await self.context.route_web_socket("**/*",close_ws)
            self.page=self.context.pages[0] if self.context.pages else await self.context.new_page()
            for other in self.context.pages:
                if other != self.page:
                    await other.close()
            return self.page
        except BaseException:
            await self.close()
            raise

    async def close(self):
        context, driver = self.context, self.driver
        self.context = self.driver = self.page = None
        try:
            if context:
                await asyncio.wait_for(context.close(),12)
        finally:
            if driver:
                await asyncio.wait_for(driver.stop(),8)

    def _site(self,page,*,allow_auth=False,diagnostic=None):
        p=urlsplit(page.url)
        allowed={"www.rednote.com"}
        # The owner QR flow may return through Rednote's explicitly
        # allowlisted authentication subdomain. Never generalize this to
        # every network-allowed CDN/API host or to arbitrary redirects.
        if allow_auth and "as.rednote.com" in self.hosts:
            allowed.add("as.rednote.com")
        if p.scheme!="https" or p.netloc not in allowed:
            if diagnostic:
                # Report only a normalized hostname label (never path, query,
                # fragment, cookies, or page contents). This is diagnostic
                # only: it does not add the host to the navigation allowlist.
                raw_host=p.hostname or ""
                if not re.search(r"[a-z]",raw_host.lower()):
                    host="ip_address" if raw_host else "unknown_host"
                else:
                    host=re.sub(r"[^a-z]+","_",raw_host.lower()).strip("_")[:28] or "unknown_host"
                raise ReadUnavailable(f"unexpected_navigation_{diagnostic}_{host}")
            raise ReadUnavailable("unexpected_navigation")
        return p.path

    async def _markers(self,page,*,allow_auth=False,diagnostic=None):
        self._site(page,allow_auth=allow_auth,diagnostic=diagnostic)
        m=await page.evaluate(VERIFY_MARKERS)
        if m["challenge"]:
            raise ReadUnavailable("verification_required")
        return m

    async def prepare_login(self,page):
        try:
            response=await page.goto(LOGIN,wait_until="domcontentloaded",timeout=20000)
            if response is None or response.status>=400 or self._site(page)!="/login":
                raise ReadUnavailable("login_page_unavailable")
            # The current official page can present its QR tab directly,
            # without the former phone/QR choice button. Support both layouts.
            card=page.locator(LOGIN_CARD)
            choice=page.get_by_role("button",name=CHOICE)
            for _ in range(20):
                if self._site(page)!="/login":
                    raise ReadUnavailable("unexpected_navigation")
                await self._markers(page)
                if await card.count()==1 and await card.get_by_role("tab",name=QR).is_visible():
                    break
                if await choice.count()==1 and await choice.is_visible():
                    await choice.click(timeout=3000)
                    break
                await asyncio.sleep(.25)
            await card.first.wait_for(state="visible",timeout=5000)
            if self._site(page)!="/login":
                raise ReadUnavailable("unexpected_navigation")
            if await card.count()!=1:
                raise ReadUnavailable("login_page_unavailable")
            await self._markers(page)
            qr=card.get_by_role("tab",name=QR)
            selected=False
            if await qr.count()==1 and await qr.is_visible():
                if await qr.get_attribute("aria-selected")!="true":
                    await qr.click(timeout=3000)
                selected=await qr.get_attribute("aria-selected")=="true"
            if self._site(page)!="/login":
                raise ReadUnavailable("unexpected_navigation")
            await self._markers(page)
            return {"qr_selected":selected}
        except ReadUnavailable:
            raise
        except Exception:
            raise ReadUnavailable("login_page_unavailable") from None

    async def login_frame(self,page):
        try:
            if self._site(page)!="/login":
                raise ReadUnavailable("login_frame_unavailable")
            await self._markers(page)
            card=page.locator(LOGIN_CARD)
            if await card.count()!=1 or not await card.is_visible():
                raise ReadUnavailable("login_frame_unavailable")
            # Only the actual official modal card, never the entire page.
            data=await card.screenshot(type="png",timeout=5000)
            # Do not release a frame if login finished or verification
            # appeared while Chromium was taking the screenshot.
            if self._site(page)!="/login":
                raise ReadUnavailable("login_frame_unavailable")
            await self._markers(page)
            if await card.count()!=1:
                raise ReadUnavailable("login_frame_unavailable")
            return data
        except ReadUnavailable:
            raise
        except Exception:
            raise ReadUnavailable("login_frame_unavailable") from None

    async def verify(self,page):
        # QR approval may update the shared browser profile while the
        # original login tab remains on /login. The pathname alone is not
        # proof of failure: verify the same persistent context by opening
        # HOME in a separate page and checking its own-profile navigation.
        # Keep origin and challenge checks on the pending tab.
        if page.url != "about:blank":
            self._site(page,allow_auth=True,diagnostic="pending")
            await self._markers(page,allow_auth=True,diagnostic="pending")
        check=None
        try:
            check=await self.context.new_page()
            response=await check.goto(HOME,wait_until="domcontentloaded",timeout=20000)
            if response is None or response.status in (401,403,429):
                raise ReadUnavailable("verification_required")
            if response.status>=400:
                raise ReadUnavailable("account_unverified")
            for _ in range(6):
                # The HOME verification tab can itself traverse the same
                # explicitly allowlisted auth callback host after QR approval.
                # Trust remains exact-host + HTTPS + network allowlist; identity
                # is still accepted only from the visible own-profile control.
                m=await self._markers(check,allow_auth=True,diagnostic="home_check")
                if m["login"]:
                    raise ReadUnavailable("login_required")
                identities=await check.evaluate(OWN_NAV)
                if len(identities)==1 and re.fullmatch(r"[0-9a-f]{24}",identities[0]):
                    return identities[0]
                if len(identities)>1:
                    raise ReadUnavailable("account_unverified")
                await asyncio.sleep(.5)
            # If the site's own identity control is not recognized, fail
            # closed. Do not guess from a profile in the recommendation feed.
            raise ReadUnavailable("account_unverified")
        except ReadUnavailable:
            raise
        except Exception:
            raise ReadUnavailable("account_unverified") from None
        finally:
            if check:
                await check.close()
