import importlib.util
import shutil
import unittest
from browser_pilot import Policy, PilotError, Resource, render

HOST = 'https://example.org/'
HTML = b'''<title>Fixture</title><body><h1>Shared reading</h1><p id="content">Before JS</p>
<a href="https://example.org/next">Next article</a><a href="https://127.0.0.1/admin">Forbidden</a>
<script>
document.getElementById('content').textContent='Rendered with JavaScript';
</script></body>'''


class PolicyTests(unittest.TestCase):
    def test_exact_allowed_host(self):
        p=Policy(['example.org'])
        self.assertEqual(p.url(HOST+'next#section'),HOST+'next')
        for url in ('http://example.org/','https://example.org.evil.test/','https://example.org@evil.test/','https://example.org:444/','https://127.0.0.1/','file:///etc/passwd','https://example.org\\@evil.test/'):
            with self.assertRaises(PilotError):p.url(url)


class RealChromiumTest(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("chromium") and importlib.util.find_spec("playwright"), "Chromium/Playwright not installed")
    async def test_js_render_and_blocked_requests(self):
        seen=[]
        async def fixture(url, method):
            seen.append((url,method))
            return Resource(200,'text/html; charset=utf-8',HTML)
        result=await render(HOST,policy=Policy(['example.org']),fetch=fixture,
                            executable_path=shutil.which('chromium'),screenshot=True,sandbox=False,fixture_html=HTML.decode())
        self.assertIn('Rendered with JavaScript',result['text'])
        self.assertEqual(result['title'],'Fixture')
        self.assertEqual(result['links'],[{'url':HOST+'next','title':'Next article'}])
        self.assertTrue(result['screenshot'].startswith(b'\xff\xd8'))
        self.assertEqual(seen,[])

    async def test_live_without_sandbox_refused(self):
        async def fixture(url, method):return Resource(302,'text/html',b'')
        with self.assertRaises(PilotError):
            await render(HOST,policy=Policy(['example.org']),fetch=fixture,
                         executable_path=shutil.which('chromium'),sandbox=False)
