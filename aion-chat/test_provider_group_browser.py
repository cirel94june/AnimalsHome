from pathlib import Path
import pytest

pw = pytest.importorskip("playwright.sync_api")
SOURCE = (Path(__file__).parent / "static/settings.html").read_text()


def test_provider_groups_keep_route_ids_keys_and_protocols_and_add_empty_group():
    js = SOURCE[SOURCE.index("function newCustomModel()"):SOURCE.index("// 默认模型：")]
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width":390,"height":844}, is_mobile=True, has_touch=True)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_content('<meta name="viewport" content="width=device-width,initial-scale=1"><div id="customRoutesList"></div>')
        page.add_style_tag(content=SOURCE.split("<style>",1)[1].split("</style>",1)[0])
        page.add_script_tag(content="""
        var customModelRoutes=[], protocolSavedModels=new Map(), protocolProbeBusy=false;
        var counter=0;
        const $=x=>document.getElementById(x), makeRouteId=()=> 'new-'+(++counter);
        const escHtml=x=>String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
        const escAttr=escHtml;
        window.alert=x=>{throw Error(x)};
        """+js+"""
        customModelRoutes=normalizeRoutesForUi([
           {id:'a',name:'站点标准',base_url:'https://relay.example/v1',api_key:'key-a',models:[{key:'a-opus',model:'opus',protocol:'anthropic',protocol_verified:{fingerprint:'a'}}]},
           {id:'b',name:'另一站',base_url:'https://other.example',api_key:'key-b',models:[{key:'b-opus',model:'opus'}]},
           {id:'c',name:'站点特惠',base_url:'https://relay.example/v1/',api_key:'key-c',models:[{key:'c-opus',model:'opus'}]}
        ]);
        const before=JSON.stringify(collectCustomRoutes());
        renderCustomRoutes();
        """)
        assert page.locator(".provider-group").count()==2
        first=page.locator(".provider-group").first
        assert not first.evaluate("(el)=>el.open")
        first.locator("summary").click()
        assert first.locator(".route-card").count()==2
        assert first.locator(".provider-address").count()==1
        assert page.evaluate("JSON.stringify(collectCustomRoutes())===before")
        first.get_by_role("button",name="＋ 新增分组").click()
        assert first.locator(".route-card").count()==3
        fresh=page.evaluate("customModelRoutes.at(-1)")
        assert fresh["id"]=="new-1"
        assert fresh["base_url"]=="https://relay.example/v1"
        assert fresh["api_key"]=="" and fresh["name"]==""
        assert fresh["models"][0]["key"]=="" and "protocol_verified" not in fresh["models"][0]
        # Edit the new group's name, key and model; previous persisted records remain identical.
        card=first.locator(".route-card").last
        card.locator("input").nth(0).fill("新分组")
        card.locator('input[type="password"]').fill("new-test-key")
        card.locator(".model-card-fields input").nth(0).fill("new-opus")
        card.locator(".model-card-fields input").nth(1).fill("opus")
        result=page.evaluate("collectCustomRoutes()")
        assert [x["id"] for x in result]==["a","b","c","new-1"]
        assert result[0]["api_key"]=="key-a" and result[2]["api_key"]=="key-c"
        assert result[0]["models"][0]["protocol_verified"]=={"fingerprint":"a"}
        assert page.evaluate("JSON.stringify(collectCustomRoutes().slice(0,3))===before")
        assert result[-1]["api_key"]=="new-test-key" and result[-1]["name"]=="新分组"
        # Same host, different endpoint paths: group visually, retain exact addresses.
        page.evaluate("customModelRoutes[2].base_url='https://relay.example/other';renderCustomRoutes()")
        assert first.locator(".provider-endpoint").count()==2
        first.locator(".provider-endpoint").nth(1).get_by_role("button",name="＋ 新增分组").click()
        assert page.evaluate("customModelRoutes.at(-1).base_url")=="https://relay.example/other"
        assert page.evaluate("customModelRoutes.at(-1).api_key")== ""
        # Edit shared endpoint once, preserving all group IDs and credential separation.
        address=first.locator(".provider-endpoint").first.locator(".provider-address")
        page.once("dialog",lambda d:d.dismiss())
        address.fill("https://relay.example/v2")
        address.press("Tab")
        assert page.evaluate("customModelRoutes[0].base_url")=="https://relay.example/v1"
        page.once("dialog",lambda d:d.accept())
        address.fill("https://relay.example/v2")
        address.press("Tab")
        assert page.evaluate("customModelRoutes[0].base_url")=="https://relay.example/v2"
        assert page.evaluate("customModelRoutes[3].base_url")=="https://relay.example/v2"
        assert page.evaluate("customModelRoutes[2].base_url")=="https://relay.example/other"
        assert page.evaluate("customModelRoutes[0].api_key")=="key-a"
        assert page.evaluate("customModelRoutes[0].models[0].protocol_verified")==None
        page.evaluate("window.alert=msg=>window.lastAlert=msg")
        address.fill("https://different.example/v1")
        address.press("Tab")
        assert "不能自动沿用旧 Key" in page.evaluate("window.lastAlert")
        assert page.evaluate("customModelRoutes[0].base_url")=="https://relay.example/v2"
        assert page.evaluate("customModelRoutes[0].api_key")=="key-a"
        assert page.evaluate("customModelRoutes[1].api_key")=="key-b"
        # New provider begins with one editable address and a blank group.
        page.evaluate("addCustomRoute()")
        fresh=page.locator(".provider-group").last
        assert fresh.evaluate("(el)=>el.open")
        fresh.locator(".provider-address").fill("https://4router.net/v1")
        fresh.locator(".provider-address").press("Tab")
        assert "4router" in fresh.locator("summary").inner_text()
        assert fresh.locator(".provider-address").count()==1
        fresh.get_by_role("button",name="＋ 新增分组").click()
        assert fresh.locator(".route-card").count()==2
        assert page.evaluate("customModelRoutes.slice(-2).every(r=>r.base_url==='https://4router.net/v1' && !r.api_key)")
        # Collapsing a site persists across unrelated rendering, and no credentials
        # are sent or saved by these interactions.
        first.locator("summary").click()
        page.evaluate("renderCustomRoutes()")
        assert not first.evaluate("(el)=>el.open")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors, errors
        browser.close()
