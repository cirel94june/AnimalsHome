"""Browser regression for the owner panel; no real bot or model calls."""
from pathlib import Path
import pytest

pw=pytest.importorskip("playwright.sync_api")
ROOT=Path(__file__).parent

def test_fixed_choice_requires_confirmation_and_distinguishes_ack():
    html=(ROOT/"static/tg-group.html").read_text()
    panel=html[html.index('<div class="top-bar">'):html.index('<div id="list">')]
    js=(ROOT/"static/tg-model-control.js").read_text()
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(panel)
        page.add_script_tag(content="""
        window.posts=[];
        window.bots=[
          {actor:"aion",route:"default",model:"",revision:0,inventory:{},seen_at:0,applied_revision:-1},
          {actor:"connor",route:"default",model:"",revision:0,inventory:{primary:["gpt-fixture"],backup:["other-fixture"]},seen_at:1796360000,applied_revision:0},
          {actor:"ai3",route:"primary",model:"gone-fixture",revision:2,inventory:{primary:["gemini-new"]},seen_at:1796360000,applied_revision:-1}
        ];
        window.fetch=async (url,options={})=>{
          if(options.method==="POST"){
            const body=JSON.parse(options.body);window.posts.push({body,header:options.headers["X-AH-Request"]});
            const b=window.bots.find(b=>b.actor===body.actor);
            b.route=body.route;b.model=body.model;b.revision++;b.applied_revision=-1;
            return {ok:true,json:async()=>({ok:true})};
          }
          return {ok:true,json:async()=>({bots:structuredClone(window.bots)})};
        };
        """)
        page.add_script_tag(content=js)
        page.locator("#model-toggle").click()
        cards=page.locator("#model-cards section")
        cards.nth(2).wait_for()
        assert "尚未接入" in cards.nth(0).inner_text()
        assert cards.nth(0).locator("select").is_disabled()
        assert "需手动换粮" in cards.nth(2).inner_text()
        assert cards.nth(2).get_by_role("button",name="保存模型").is_disabled()
        fox=cards.nth(1)
        assert "可能自动换粮" in fox.inner_text()
        fox.locator("select").select_option(label="固定主用线路 · gpt-fixture")
        page.once("dialog",lambda d:d.dismiss())
        fox.get_by_role("button",name="保存模型").click()
        assert page.evaluate("window.posts.length")==0
        page.once("dialog",lambda d:d.accept())
        fox.get_by_role("button",name="保存模型").click()
        page.wait_for_function("window.posts.length===1 && document.getElementById('model-status').textContent.includes('已保存')")
        assert page.evaluate("window.posts[0]")=={"body":{"actor":"connor","route":"primary","model":"gpt-fixture","revision":0},"header":"1"}
        assert "固定线路 · 禁止自动换粮" in fox.inner_text()
        assert "等待 BOT 接收" in fox.inner_text()
        assert "gone-fixture" in cards.nth(2).locator("select option:checked").inner_text()
        page.evaluate("window.bots[1].applied_revision=1")
        page.locator("#model-refresh").click()
        page.wait_for_function("document.querySelectorAll('#model-cards section')[1].textContent.includes('BOT 已接收')")
        assert "未做付费测试" in fox.inner_text()
        assert not errors,errors
        browser.close()
