"""Synthetic browser probe; no server or model required. Run directly with Playwright."""
import json
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).parent
SPEC={"v":1,"title":"TEST <img src=x onerror=alert(1)>","children":[
    {"type":"grid","children":[{"type":"stat","label":"Score","value":"42"},{"type":"progress","label":"Status","value":42}]},
    {"type":"choice","id":"pick","label":"Choose","options":["A","B"]},
    {"type":"slider","id":"qty","label":"Amount","min":0,"max":10,"value":3},
    {"type":"checkbox","id":"tick","label":"Checked","value":False},
    {"type":"counter","id":"count","label":"Count","value":0},
    {"type":"details","title":"More","children":[{"type":"text","text":"<script>window.pwned=1</script>"}]}
]}

def run():
    with sync_playwright() as pw:
        opts={"headless":True,"chromium_sandbox":True}
        if os.environ.get('BROWSER_PATH'): opts['executable_path']=os.environ['BROWSER_PATH']
        browser=pw.chromium.launch(**opts)
        try:
            page=browser.new_page(viewport={"width":320,"height":720})
            requests=[];errors=[]
            page.on('pageerror', lambda e: errors.append(str(e)))
            def route(r):
                url=r.request.url
                if url=='http://rich-ui.invalid/':return r.fulfill(content_type='text/html',body='<meta charset=utf-8><meta name=viewport content="width=device-width"><style>body{margin:8px;font:16px sans-serif}</style><link rel=stylesheet href=/rich.css><div id=messages></div><script src=/rich.js></script>')
                if url=='http://rich-ui.invalid/rich.js':return r.fulfill(content_type='text/javascript',body=(ROOT/'static/chat-rich-ui.js').read_text())
                if url=='http://rich-ui.invalid/rich.css':return r.fulfill(content_type='text/css',body=(ROOT/'static/chat-rich-ui.css').read_text())
                requests.append(url);r.abort()
            page.route('**/*',route);page.goto('http://rich-ui.invalid/')
            page.evaluate('''spec=>{window.spec=spec;window.show=(id='test',kind='room',s=spec,actor='ai3')=>{let m={id,role:'assistant',sender:actor,content:'hello\\n'+String.fromCharCode(96).repeat(3)+'aion-ui\\n'+JSON.stringify(s)+'\\n'+String.fromCharCode(96).repeat(3)};let v=AionRichUI.prepare(m,kind);document.querySelector('#messages').innerHTML=v?.card||''};show()}''',SPEC)
            assert page.locator('ah-rich-ui').count()==1
            assert page.locator('ah-rich-ui img,ah-rich-ui script').count()==0
            assert page.locator('.ah-ui-title').text_content()==SPEC['title']
            page.get_by_label('Choose').select_option('B')
            page.get_by_role('slider',name='Amount').fill('7')
            page.get_by_label('Checked').check()
            page.get_by_role('button',name='Count 增加').click()
            page.get_by_role('button',name='Count 增加').click()
            page.get_by_text('More',exact=True).click()
            assert page.get_by_text('<script>window.pwned=1</script>',exact=True).is_visible()
            assert page.evaluate('!window.pwned')
            assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
            page.evaluate('show()')
            assert page.get_by_label('Choose').input_value()=='B'
            assert page.get_by_role('slider',name='Amount').input_value()=='7'
            assert page.get_by_label('Checked').is_checked()
            assert page.locator('.ah-ui-counter output').text_content()=='2'
            for call in ["show('other')","show('test','conv')","show('test','room',{...spec,title:'edited'})"]:
                page.evaluate(call)
                assert page.get_by_label('Choose').input_value()==''
                assert page.get_by_role('slider',name='Amount').input_value()=='3'
                assert not page.get_by_label('Checked').is_checked()
                assert page.locator('.ah-ui-counter output').text_content()=='0'
            page.evaluate("show('test','room',spec,'user')")
            assert page.locator('ah-rich-ui').count()==0
            page.evaluate('show()')
            assert page.locator('.ah-ui-counter output').text_content()=='2'
            assert not requests,requests
            assert not errors,errors
            print('PASS: 320px layout; text injection inert; four controls; rerender state; message/kind/revision isolation; user inert; zero external requests or script errors')
            if os.environ.get('SCREENSHOT_PATH'):page.screenshot(path=os.environ['SCREENSHOT_PATH'],full_page=True)
        finally:browser.close()

if __name__=='__main__':run()
