"""Real Chromium, synthetic messages and mocked API; never touches real chat."""
import os
import json
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).parent
SPEC={"v":1,"title":"Night heron <img src=x onerror=alert(1)>","children":[
    {"type":"choice","id":"pick","label":"Choose","options":["A","B"]},
    {"type":"slider","id":"qty","label":"Amount","min":0,"max":10,"value":3},
    {"type":"checkbox","id":"tick","label":"Checked","value":False},
    {"type":"counter","id":"count","label":"Count","value":0}]}
SETUP="""({spec,saved})=>{
 window.spec=spec;window.calls=[];window.drafts=[];window.scope='r1';
 window.show=(s='r1',id='m1',data=spec,state=saved)=>{
   window.msg={id,room_id:s,sender:'ai3',content:'hello',attachments:[{type:'rich_ui',v:1,spec:JSON.stringify(data),...(state?{state}:{})}]};
   document.querySelector('#messages').innerHTML=AionRichUI.prepare(msg,'room').card;
 };
 AionRichUI.configure('room',{
   current:(s,id)=>s===window.scope&&msg.room_id===s&&msg.id===id?msg:null,
   save:async(s,id,body)=>{calls.push({s,id,body});return {revision:body.revision+1,values:JSON.parse(JSON.stringify(body.values))}},
   draft:(s,text)=>{if(s!==window.scope||document.querySelector('#input').value)throw Error('draft busy');drafts.push(text);document.querySelector('#input').value=text}
 });
 show();
}"""

def run():
    with sync_playwright() as pw:
        opts={"headless":True,"chromium_sandbox":os.environ.get("ISOLATED_CONTAINER_NO_SANDBOX")!="1"}
        if os.environ.get("BROWSER_PATH"):opts["executable_path"]=os.environ["BROWSER_PATH"]
        browser=pw.chromium.launch(**opts)
        try:
            ctx=browser.new_context(viewport={"width":320,"height":800})
            requests=[];errors=[]
            def route(r):
                url=r.request.url
                if url=="http://rich-ui.invalid/":return r.fulfill(content_type="text/html",body='<meta charset=utf-8><meta name=viewport content="width=device-width"><link rel=stylesheet href=/rich.css><div id=messages></div><textarea id=input></textarea><script src=/rich.js></script>')
                if url=="http://rich-ui.invalid/rich.js":return r.fulfill(content_type="text/javascript",body=(ROOT/"static/chat-rich-ui.js").read_text())
                if url=="http://rich-ui.invalid/rich.css":return r.fulfill(content_type="text/css",body=(ROOT/"static/chat-rich-ui.css").read_text())
                requests.append(url);r.abort()
            ctx.route("**/*",route)
            page=ctx.new_page();page.on("pageerror",lambda e:errors.append(str(e)))
            page.goto("http://rich-ui.invalid/");page.evaluate(SETUP,{"spec":SPEC,"saved":None})
            page.get_by_label("Choose").select_option("B")
            page.get_by_role("slider",name="Amount").fill("7")
            page.get_by_label("Checked").check()
            page.get_by_role("button",name="Count 增加").click()
            assert page.evaluate("calls.length===0&&drafts.length===0")
            assert not page.evaluate("document.documentElement.scrollWidth>innerWidth")
            page.reload();page.evaluate(SETUP,{"spec":SPEC,"saved":None})
            assert page.get_by_label("Choose").input_value()=="B"
            assert page.get_by_role("slider",name="Amount").input_value()=="7"
            assert page.get_by_label("Checked").is_checked()
            assert page.locator(".ah-ui-counter output").text_content()=="1"
            page.get_by_role("button",name="保存到家里").click()
            page.get_by_text("已保存到家里。之后的操作仍先记在本机。").wait_for()
            result=page.evaluate("msg.attachments[0].state")
            assert result=={"revision":1,"values":{"pick":"B","qty":7,"tick":True,"count":1}}
            assert page.evaluate("calls.length===1&&drafts.length===0")
            page.get_by_role("button",name="把结果告诉动物").click()
            assert "Amount：7" in page.locator("#input").input_value()
            page.get_by_role("button",name="把结果告诉动物").click()
            assert page.evaluate("drafts.length===1")
            page.evaluate("window.scope='r2';document.querySelector('#input').value=''")
            page.get_by_role("button",name="把结果告诉动物").click()
            page.get_by_role("button",name="保存到家里").click()
            assert page.evaluate("calls.length===1&&drafts.length===1")
            # A different browser/device restores the server state from message history.
            device=browser.new_context(viewport={"width":320,"height":800})
            device.route("**/*",route)
            other=device.new_page();other.on("pageerror",lambda e:errors.append(str(e)))
            other.goto("http://rich-ui.invalid/");other.evaluate(SETUP,{"spec":SPEC,"saved":result})
            assert other.get_by_role("slider",name="Amount").input_value()=="7"
            other.evaluate("show('r2','m1',spec,null)")
            assert other.get_by_role("slider",name="Amount").input_value()=="3"
            other.evaluate("show('r1','m1',{...spec,title:'edited'},null)")
            assert other.get_by_role("slider",name="Amount").input_value()=="3"
            # Exercise the actual advanced rendering, including SVG, hidden
            # carousel pages, dynamic results and narrow-screen layout.
            advanced=json.loads((ROOT/"rich_ui_advanced_fixtures.json").read_text())[0]["spec"]
            page.evaluate("window.scope='r1'")
            page.evaluate("s=>show('r1','advanced',s,null)",advanced)
            assert page.get_by_label("幸福指数").text_content()=="40%"
            page.get_by_role("slider",name="口粮").fill("100")
            page.get_by_role("slider",name="拉磨").fill("0")
            assert page.get_by_label("幸福指数").text_content()=="100%"
            assert page.get_by_text("偷偷高兴",exact=True).is_visible()
            page.get_by_role("button",name="下一页").click()
            assert page.get_by_text("拒绝无偿加班",exact=True).is_visible()
            assert not page.get_by_text("照顾夜鹭",exact=True).is_visible()
            assert page.locator("svg.ah-ui-line-chart polyline").count()==1
            assert not page.evaluate("document.documentElement.scrollWidth>innerWidth")
            assert not requests,requests
            assert not errors,errors
            print("PASS: 320px; four controls; refresh persistence; explicit mocked save and draft; busy draft and scope guard; second-device restore; revision isolation; no external requests")
        finally:browser.close()

if __name__=="__main__":run()
