"""Optional browser test; real reaction UI code, fake message API, no live data."""
from pathlib import Path
import pytest

pw=pytest.importorskip("playwright.sync_api")
ROOT=Path(__file__).parent/"static"


def test_reaction_picker_touch_and_custom():
    js=(ROOT/"chatroom.js").read_text()
    helpers=js[js.index("function crReactionEntries("):js.index("function crMsgMenuHtml(")]
    ui=js[js.index("let crReactionPopover = null;"):js.index("let crMsgFeedbackPopover = null;")]
    with pw.sync_playwright() as p:
        b=p.chromium.launch(headless=True,args=["--disable-dev-shm-usage"])
        ctx=b.new_context(viewport={"width":390,"height":844},is_mobile=True,has_touch=True)
        page=ctx.new_page()
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content('<meta name="viewport" content="width=device-width,initial-scale=1"><div id="messages"></div>')
        page.add_style_tag(content=(ROOT/"chatroom.css").read_text())
        page.add_script_tag(content="""
        let currentRoom={id:'g',type:'group'},crMessagesById={m:{id:'m',sender:'aion',attachments:[{type:'group_likes',actors:['connor']}]}},crMessageRevision=0;
        let requests=[], reject=false;
        const esc=x=>String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
        const crName=x=>({aion:'小克',connor:'狐狸',user:'小猫'}[x]||x);
        const closeMsgMenus=()=>{};
        function msgHTML(m){return '<div class="message-row aion" data-msg-id="m" style="width:100%;min-height:100px"><div class="bubble" style="height:60px">测试消息</div>'+crReactionHtml(m.attachments)+'</div>';}
        async function api(path,opts){
          const body=JSON.parse(opts.body);requests.push(body);
          if(reject)return {detail:'测试拒绝'};
          const entries=crReactionEntries(crMessagesById.m.attachments);
          if(body.emoji)entries.set('user',body.emoji);else entries.delete('user');
          return {ok:true,message:{...crMessagesById.m,attachments:[{type:'group_reactions',items:[...entries].map(([actor,emoji])=>({actor,emoji}))}]}};
        }
        """+helpers+ui+"""
        document.getElementById('messages').innerHTML=msgHTML(crMessagesById.m);
        """)
        session=ctx.new_cdp_session(page)
        box=page.locator(".bubble").bounding_box()
        x,y=box["x"]+box["width"]/2,box["y"]+box["height"]/2
        session.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[{"x":x,"y":y}]})
        page.wait_for_timeout(650)
        session.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
        pop=page.locator(".cr-reaction-popover")
        pop.wait_for(state="visible")
        assert "狐狸" in pop.inner_text()
        pop.get_by_role("button",name="😂",exact=True).click()
        pop.wait_for(state="detached")
        assert page.locator(".group-reaction-chip.mine").inner_text()=="😂 1"
        page.locator(".group-reaction-chip.mine").click()
        pop.locator("input").fill("(>_<)")
        pop.get_by_role("button",name="保存自定义").click()
        pop.wait_for(state="detached")
        assert page.locator(".group-reaction-chip.mine").inner_text()=="(>_<) 1"
        page.locator(".group-reaction-chip.mine").click()
        page.evaluate("reject=true")
        pop.get_by_role("button",name="取消我的回应").click()
        assert "测试拒绝" in pop.locator(".cr-reaction-status").inner_text()
        assert page.locator(".group-reaction-chip.mine").count()==1
        page.evaluate("reject=false")
        pop.get_by_role("button",name="取消我的回应").click()
        pop.wait_for(state="detached")
        assert page.locator(".group-reaction-chip.mine").count()==0
        assert page.locator(".group-reaction-chip").inner_text()=="❤️ 1"
        assert not errors,errors
        b.close()
