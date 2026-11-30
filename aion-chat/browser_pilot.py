"""Read-only, brokered Chromium pilot. No direct browser network or saved login.
The future runtime must isolate Chromium at OS level and supply an authenticated
Unix-socket fetch broker. This module has no public route or automatic scheduler.
"""
import asyncio
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit


class PilotError(RuntimeError):
    pass


class Policy:
    def __init__(self, hosts):
        self.hosts = frozenset(str(h).lower().rstrip('.') for h in hosts)
        if not self.hosts:
            raise PilotError('未配置允许访问的站点')
        for host in self.hosts:
            if (not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', host)
                    or '.' not in host or host.endswith(('.local', '.internal', '.localhost'))):
                raise PilotError('站点配置无效')
            try:
                ipaddress.ip_address(host)
            except ValueError:
                continue
            raise PilotError('不允许直接访问 IP 地址')

    def url(self, value):
        try:
            if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 for c in value) or '\\' in value:
                raise ValueError()
            p = urlsplit(value)
            host = p.hostname or ''
            if (p.scheme != 'https' or p.username is not None or p.password is not None
                    or p.port not in (None, 443) or host not in self.hosts or p.netloc.lower() not in (host, host+':443')):
                raise ValueError()
            return urlunsplit(('https', host, p.path or '/', p.query, ''))
        except (ValueError, TypeError):
            raise PilotError('地址不在本次允许的公开站点内') from None


@dataclass(frozen=True)
class Resource:
    status: int
    content_type: str
    body: bytes


async def render(url, *, policy, fetch, executable_path=None, screenshot=False, sandbox=True, fixture_html=None):
    """fetch(url, method) is a trusted broker callback; never route.fetch/continue.
    Redirects are deliberately not followed in this pilot; a new URL must be selected explicitly.
    The browser itself must have no network access. sandbox=False is for offline fixture tests only.
    """
    url = policy.url(url)
    if not sandbox and fixture_html is None:
        raise PilotError("正式浏览必须开启 Chromium 沙箱")
    from playwright.async_api import async_playwright
    requests = total = 0
    main_failed = False
    allowed_types = {'document', 'stylesheet', 'script', 'image', 'font', 'xhr', 'fetch'}
    async with asyncio.timeout(35), async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=executable_path, chromium_sandbox=sandbox,
            headless=True, args=['--disable-dev-shm-usage', '--disable-quic', '--no-proxy-server',
                                 '--host-resolver-rules=MAP * ~NOTFOUND'])
        try:
            context = await browser.new_context(viewport={'width': 1000, 'height': 800},
                service_workers='block', accept_downloads=False, ignore_https_errors=False)
            page = await context.new_page()
            async def handle(route):
                nonlocal requests, total, main_failed
                req = route.request
                try:
                    requests += 1
                    if fixture_html is not None or requests > 40 or req.method not in ('GET', 'HEAD') or req.resource_type not in allowed_types:
                        raise PilotError('请求被限制')
                    target = policy.url(req.url)
                    resource = await asyncio.wait_for(fetch(target, req.method), 8)
                    if (not isinstance(resource, Resource) or type(resource.status) is not int or not 200 <= resource.status < 300
                            or len(resource.body) > 2_000_000 or total + len(resource.body) > 8_000_000
                            or '\r' in resource.content_type or '\n' in resource.content_type):
                        raise PilotError('资源不可读取或超过上限')
                    total += len(resource.body)
                    await route.fulfill(status=resource.status, content_type=resource.content_type, body=resource.body)
                except Exception:
                    if req.is_navigation_request() and req.frame == page.main_frame:
                        main_failed = True
                    await route.abort('blockedbyclient')
            await context.route('**/*', handle)
            async def block_socket(ws):
                await ws.close()
            await context.route_web_socket('**/*', block_socket)
            context.on('page', lambda other: asyncio.create_task(other.close()) if other != page else None)
            if fixture_html is not None:
                # Trusted synthetic test content only; all fixture network is blocked.
                await page.set_content(fixture_html, wait_until='domcontentloaded', timeout=20000)
            else:
                await page.goto(url, wait_until='domcontentloaded', timeout=20000)
            await page.wait_for_timeout(350)
            if main_failed:
                raise PilotError('主页面未成功读取')
            final = url if fixture_html is not None else policy.url(page.url)
            text = (await page.locator('body').inner_text(timeout=3000))[:20000].strip()
            if not text:
                raise PilotError('网页没有可读取的文字')
            if len(text) < 3000 and re.search(r'请完成.{0,20}验证|验证码|access denied|verify (?:that )?you are human|sign in to continue', text, re.I):
                raise PilotError('网页要求登录或验证，本次停止')
            links = []
            for row in await page.locator('a[href]').evaluate_all('(nodes) => nodes.slice(0,80).map(a=>({url:a.href,title:(a.innerText||a.title||"").slice(0,200)}))'):
                try:
                    target = policy.url(row['url'])
                except PilotError:
                    continue
                if target not in {x['url'] for x in links}:
                    links.append({'url':target,'title':row['title']})
                if len(links) >= 12:
                    break
            image = await page.screenshot(type='jpeg', quality=70, timeout=5000) if screenshot else None
            if image and len(image) > 1_000_000:
                raise PilotError('截图超过大小上限')
            return {'url':final,'title':(await page.title())[:300], 'text':text,'links':links,'screenshot':image}
        finally:
            await browser.close()
