from pathlib import Path
import pytest

pw=pytest.importorskip("playwright.sync_api")
SOURCE=(Path(__file__).parent/"static/settings.html").read_text()


def test_model_card_probe_and_apply():
    start=SOURCE.index("function newCustomModel()")
    end=SOURCE.index("// 默认模型：",start)
    js=SOURCE[start:end]
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844},has_touch=True,is_mobile=True)
        errors=[]
        page.on("pageerror",lambda err:errors.append(str(err)))
        page.set_content('<meta name="viewport" content="width=device-width,initial-scale=1"><div id="customRoutesList"></div>')
        css=SOURCE.split("<style>",1)[1].split("</style>",1)[0]
        page.add_style_tag(content=css)
        page.add_script_tag(content="""
        var customModelRoutes=[],customRoutesRev=4,protocolSavedModels=new Map(),protocolProbeBusy=false;
        const $=x=>document.getElementById(x),makeRouteId=()=> 'new-route';
        const escHtml=x=>String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
        const escAttr=escHtml;
        let requests=[],toasts=[],alerts=[],confirmations=[true,true],probeSuccess=true;
        window.confirm=x=>{alerts.push(x);return confirmations.shift()||false;};
        window.alert=x=>alerts.push(x);
        const showToast=x=>toasts.push(x);
        async function api(method,url,body){
          requests.push({method,url,body});
          if(!probeSuccess)return {recommended:null,attempts:[{protocol:'anthropic',http_status:500,verified:false}],mode:'vision'};
          return {recommended:'anthropic',verified:{protocol:'anthropic',mode:'vision',checked_at:1796010000,fingerprint:'test'},attempts:[{protocol:'anthropic',verified:true}],cache:[]};
        }
        """+js+"""
        customModelRoutes=normalizeRoutesForUi([{id:'r',name:'test',base_url:'https://example.com',api_key:'unit',models:[{key:'unit',model:'claude-unit',vision:true},{key:'other',model:'gpt-unit'}]}],{r:false});
        rememberProtocolProbeRoutes();renderCustomRoutes();
        """)
        card=page.locator(".model-card").first
        card.get_by_role("button",name="智能检测",exact=True).click()
        card.locator(".protocol-hint").get_by_text("已实测识图",exact=False).wait_for() if False else None
        page.wait_for_function("customModelRoutes[0].models[0].protocol==='anthropic'")
        assert "已实测识图" in card.locator(".protocol-hint").inner_text()
        data=page.evaluate("collectCustomRoutes()")
        assert data[0]["models"][0]["protocol"]=="anthropic"
        assert data[0]["models"][1]["protocol"]=="openai"
        req=page.evaluate("requests[0]")
        assert req["body"]=={"model_key":"unit","routes_revision":4,"check_cache":False}
        assert "api_key" not in req["body"]
        page.evaluate("confirmations=[false]")
        card.get_by_role("button",name="智能检测",exact=True).click()
        assert page.evaluate("requests.length")==1
        page.evaluate("confirmations=[true];probeSuccess=false")
        card.get_by_role("button",name="智能检测",exact=True).click()
        page.wait_for_function("requests.length===2 && !protocolProbeBusy")
        assert page.evaluate("customModelRoutes[0].models[0].protocol")=="anthropic"
        page.evaluate("updateCustomRoute(0,'base_url','https://changed.example.com');confirmations=[true]")
        card.get_by_role("button",name="智能检测",exact=True).click()
        assert page.evaluate("requests.length")==2
        assert "先保存" in page.evaluate("alerts.at(-1)")
        assert not errors,errors
        browser.close()
