"""Optional real Chromium test on synthetic pages, with all network blocked."""
import os
import unittest
from xhs_web_reader import PageReader, ReadUnavailable, ORIGIN, SNAPSHOT, listing
from test_xhs_web_reader import NOTE, OTHER

BROWSER = os.environ.get("XHS_FIXTURE_CHROMIUM")
LISTING = f"""<html><body>
<section class="note-item"><a href="/explore/{NOTE}?xsec_token=abc&xsec_source=pc_feed">打开</a>
<div class="title">窗边小猫</div><div class="author"><span class="name">作者</span></div></section>
<section class="note-item" style="display:none"><a href="/explore/{OTHER}">隐藏</a>
<div class="title">隐藏笔记</div></section>
<div class="login-modal" style="display:none">登录</div>
<a href="https://example.com/">不相关链接</a></body></html>"""
DETAIL = """<html><body><div id="noteContainer"><div id="detail-title">窗边小猫</div>
<div id="detail-desc">这是模拟笔记的真实可见正文。</div></div>
<div style="display:none">不可读取的隐藏文字</div></body></html>"""


@unittest.skipUnless(BROWSER, "set XHS_FIXTURE_CHROMIUM for offline browser test")
class BrowserFixtures(unittest.IsolatedAsyncioTestCase):
    async def test_real_rendered_listing_detail_and_challenge(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=BROWSER,
                chromium_sandbox=True, headless=True,
                args=["--disable-dev-shm-usage","--disable-quic","--no-proxy-server",
                      "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                context = await browser.new_context(service_workers="block", accept_downloads=False)
                async def route_request(route):
                    if route.request.method != "GET":
                        return await route.abort()
                    if route.request.url == ORIGIN+"/explore":
                        return await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=LISTING)
                    if route.request.url == ORIGIN+"/explore/"+NOTE+"?xsec_token=abc&xsec_source=pc_feed":
                        return await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=DETAIL)
                    await route.abort()
                await context.route("**/*",route_request)
                async def close_socket(ws):
                    await ws.close()
                await context.route_web_socket("**/*",close_socket)
                page = await context.new_page()
                reader = PageReader(page)
                result = await reader.read("list-feeds")
                self.assertEqual([x["id"] for x in result["feeds"]], [NOTE])
                self.assertEqual(result["feeds"][0]["title"],"窗边小猫")
                result = await reader.read("get-feed-detail",note_id=NOTE)
                self.assertEqual(result["data"]["note"]["desc"],"这是模拟笔记的真实可见正文。")
                await page.set_content(LISTING+'<div class="captcha-container">请完成安全验证</div>')
                with self.assertRaisesRegex(ReadUnavailable,"verification_required"):
                    listing(await page.evaluate(SNAPSHOT))
            finally:
                await browser.close()
