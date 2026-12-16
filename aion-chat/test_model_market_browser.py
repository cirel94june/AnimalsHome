from pathlib import Path
import pytest

pw = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).parent


def test_market_page_search_and_configured_filter():
    html = (ROOT / "static" / "model-market.html").read_text()
    css = (ROOT / "static" / "model-market.css").read_text()
    js = (ROOT / "static" / "model-market.js").read_text()
    fixture = {
        "providers": [
            {"id":"kbq","name":"空悲切","price_url":"https://example.com/pricing","monitor_url":"https://example.com/status","status":"ok","model_count":2,"fetched_at":1796000000,"configured":True,"monitor_status":"ok","monitor_count":2},
            {"id":"shuaiapi","name":"帅API","price_url":"https://example.org/pricing","monitor_url":"https://example.org/status","status":"ok","model_count":1,"fetched_at":1796000000,"configured":False,"monitor_status":"not_integrated","monitor_count":0},
        ],
        "models": [
            {"id":"a","provider_id":"kbq","provider":"空悲切","model_name":"claude-opus-4-6","group":"default","group_ratio":1,"group_description":"默认分组","auto_group":True,"quota_type":0,"model_ratio":2.5,"model_price":0,"completion_ratio":5,"cache_ratio":0.1,"create_cache_ratio":1.25,"billing_expr":"tier(base, p * 5 + c * 25)","protocols":["anthropic"],"configured":True,"price_url":"https://example.com/pricing","monitor_url":"https://example.com/status","vendor":"Anthropic","pricing_available":True,"configured_routes":[{"route_id":"route-a","route_name":"我的空悲切线路","model_key":"my-opus","protocol":"anthropic","route_scope":"自定义线路","activity":{"requests":7,"prompt":700,"completion":70,"estimated":1,"cache_read":200,"cache_write":50,"completed":5,"failed":1,"interrupted":1,"last_seen":1796000000,"cost_cny":0.0066,"cost_basis":"token","error_types":{"HTTPStatusError":1}}}],"monitor":{"status":"warning","label":"波动","success_rate":89.0,"total_requests":4348,"average_use_time_sec":56,"time_window":"6h","updated_at":1796000000}},
            {"id":"b","provider_id":"shuaiapi","provider":"帅API","model_name":"claude-opus-4-6","group":"Claude-标准","group_ratio":1,"group_description":"标准组","auto_group":False,"quota_type":0,"model_ratio":2.5,"model_price":0,"completion_ratio":5,"cache_ratio":0.1,"create_cache_ratio":1.25,"billing_expr":"","protocols":["openai","anthropic"],"configured":False,"price_url":"https://example.org/pricing","monitor_url":"https://example.org/status","vendor":"Anthropic","pricing_available":True,"monitor":None},
        ],
        "generated_at":1796000000,
        "refresh_limited":False,
    }
    fixture["models"][0]["price_quote"] = {"nominal":{"input":1,"output":5,"cache_read":.1}, "cny":{"input":1,"output":5,"cache_read":.1}}
    fixture["models"][1]["price_quote"] = {"nominal":{"input":2,"output":10,"cache_read":.2}, "cny":{"input":2,"output":10,"cache_read":.2}}
    fixture["comparison_profile"] = {"source":"home_chat", "days":7, "samples":20,
        "estimated":0, "prompt":10000, "completion":500, "cache_profile_available":True}
    fixture["models"][0]["comparison_quote"] = {"cny":{"plain":1.25,"cached":.8}}
    fixture["models"][1]["comparison_quote"] = {"cny":{"plain":2.5}}
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox","--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.add_style_tag(content=css)
        page.evaluate("""window.fetch = async () => ({ok:true,status:200,json:async()=> (FIXTURE)});""".replace("FIXTURE",__import__("json").dumps(fixture,ensure_ascii=False)))
        page.add_script_tag(content=js)
        page.locator("#exactModel").select_option('claude-opus-4-6')
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        page.locator(".market-card").first.wait_for()
        assert page.locator(".market-card").count()==2
        assert page.locator("#providerCount").inner_text() == "2/2"
        assert page.locator("#monitorCount").inner_text() == "1/2"
        assert "空悲切" in page.locator(".market-card").first.inner_text()
        assert page.locator("#priceSort").input_value()=="comparison-asc"
        assert "¥1.25" in page.locator(".market-comparison-cost").first.inner_text()
        assert "20 次记账样本" in page.locator("#comparisonProfile").inner_text()
        page.locator("#comparisonMode").select_option("cached")
        assert "¥0.8" in page.locator(".market-comparison-cost").first.inner_text()
        assert "暂不能估算" in page.locator(".market-comparison-cost").nth(1).inner_text()
        page.locator("#comparisonMode").select_option("plain")
        assert "89% 成功率" in page.locator(".market-card").first.inner_text()
        monitor = fixture["models"][0]["monitor"]
        saved_monitor = dict(monitor)
        monitor.update(sample_kind="probe", probe_checks=100, total_requests=None)
        page.evaluate("window.fetch = async () => ({ok:true,status:200,json:async()=> (FIXTURE)});".replace("FIXTURE",__import__("json").dumps(fixture,ensure_ascii=False)))
        page.locator("#refreshButton").click()
        page.get_by_text("89% 探测可用率", exact=False).wait_for()
        assert "100 次探测" in page.locator(".market-card").first.inner_text()
        assert "次请求" not in page.locator(".market-card-status").first.inner_text()
        monitor.clear()
        monitor.update(saved_monitor)
        page.evaluate("window.fetch = async () => ({ok:true,status:200,json:async()=> (FIXTURE)});".replace("FIXTURE",__import__("json").dumps(fixture,ensure_ascii=False)))
        page.locator("#refreshButton").click()
        page.get_by_text("89% 成功率", exact=False).wait_for()
        assert "我的空悲切线路" in page.locator(".market-card").first.inner_text()
        assert "内部模型键：my-opus" in page.locator(".market-card").first.inner_text()
        assert "正常结束 5" in page.locator(".market-card").first.inner_text()
        assert "（不含中断） 83.3%" in page.locator(".market-card").first.inner_text()
        assert "中断 1" in page.locator(".market-card").first.inner_text()
        assert "不验证权限或余额" in page.locator(".market-card").first.inner_text()
        assert "小本本单价估算 ¥0.0066（按量）" in page.locator(".market-card").first.inner_text()
        assert "HTTP 状态错误 1" in page.locator(".market-card").first.inner_text()
        # Null is unknown, not free; interrupted-only history is not a quality sample.
        activity = fixture["models"][0]["configured_routes"][0]["activity"]
        saved = dict(activity)
        activity.update(cost_cny=None, completed=0, failed=0, interrupted=7)
        page.evaluate("window.fetch = async () => ({ok:true,status:200,json:async()=> (FIXTURE)});".replace("FIXTURE",__import__("json").dumps(fixture,ensure_ascii=False)))
        page.locator("#refreshButton").click()
        page.get_by_text("样本不足：正常结束 0", exact=False).wait_for()
        assert "小本本单价估算" not in page.locator(".market-card").first.inner_text()
        activity.update(saved)
        page.evaluate("window.fetch = async () => ({ok:true,status:200,json:async()=> (FIXTURE)});".replace("FIXTURE",__import__("json").dumps(fixture,ensure_ascii=False)))
        page.locator("#refreshButton").click()
        page.get_by_text("83.3%：正常结束 5", exact=False).wait_for()
        page.locator("#statusFilter").select_option("warning")
        assert page.locator(".market-card").count()==1
        page.locator("#statusFilter").select_option("all")
        page.locator("#onlyConfigured").check()
        assert page.locator(".market-card").count()==1
        assert "空悲切" in page.locator(".market-card").first.inner_text()
        page.locator("#onlyConfigured").uncheck()
        page.locator("#providerFilter").select_option("shuaiapi")
        assert page.locator(".market-card").count()==1
        assert "帅API" in page.locator(".market-card").first.inner_text()
        page.locator("#providerFilter").select_option("all")
        assert "¥1" in page.locator(".market-card").first.inner_text()
        page.locator("#priceSort").select_option("output-desc")
        assert "帅API" in page.locator(".market-card").first.inner_text()
        page.locator("#maxPrice").fill("6")
        assert page.locator(".market-card").count()==1
        assert "空悲切" in page.locator(".market-card").first.inner_text()
        page.locator("#currencyFilter").select_option("nominal")
        assert page.locator("#maxPrice").input_value()==""
        assert "$2" in page.locator(".market-card").first.inner_text()
        page.locator("#modelSearch").fill("no-such-model")
        assert page.locator("#marketEmpty").is_visible()
        # A single model with multiple groups must sort per concrete line, not as a card.
        fixture["models"].extend([
            {**fixture["models"][1], "id":"c", "group":"低价分组", "price_quote":{"nominal":{"input":.1,"output":.5,"cache_read":0},"cny":{"input":.1,"output":.5,"cache_read":0}}},
            {**fixture["models"][1], "id":"d", "group":"积分分组", "price_quote":{"nominal":{"input":.01,"output":.05},"cny":None}},
            {**fixture["models"][1], "id":"e", "group":"阶梯分组", "price_quote":None, "billing_expr":"p > 1 ? tier(...) : tier(...)"},
            {**fixture["models"][1], "id":"f", "group":"按次分组", "quota_type":1, "price_quote":{"nominal":{"request":.15},"cny":{"request":.15}}},
        ])
        page.evaluate("""window.fetch = async () => ({ok:true,status:200,json:async()=> (FIXTURE)});""".replace("FIXTURE",__import__("json").dumps(fixture,ensure_ascii=False)))
        page.locator("#modelSearch").fill("opus-4-6")
        page.locator("#quoteDetails").evaluate("(e)=>e.open=true")
        page.locator("#currencyFilter").select_option("cny")
        page.locator("#priceSort").select_option("input-asc")
        page.locator("#refreshButton").click()
        page.wait_for_function("document.querySelectorAll('.market-card').length === 5")
        assert "低价分组" in page.locator(".market-card").first.inner_text()
        assert "¥0.1" in page.locator(".market-card").first.inner_text()
        assert "人民币折算未知" in page.locator(".market-card").filter(has_text="积分分组").inner_text()
        page.locator("#maxPrice").fill(".2")
        assert page.locator(".market-card").count()==1
        page.locator("#priceSort").select_option("cache_read-asc")
        page.locator("#maxPrice").fill("0")
        assert page.locator(".market-card").count()==1
        assert "¥0" in page.locator(".market-card").first.inner_text()
        page.locator("#priceSort").select_option("request-asc")
        assert page.locator(".market-card").count()==1
        assert "¥0.15" in page.locator(".market-card").first.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors, errors
        browser.close()


def test_market_group_declaration_actions():
    """Exercise exact group selection, cancellation, pending refresh and conflict UI."""
    html = (ROOT / "static" / "model-market.html").read_text()
    js = (ROOT / "static" / "model-market.js").read_text()
    base = {
        "provider_id": "fixture", "provider": "Example relay",
        "model_name": "claude-opus-4-6", "group_ratio": 1,
        "group_description": "", "quota_type": 0, "protocols": ["anthropic"],
        "configured": True, "price_url": "https://example.com/pricing",
        "vendor": "Anthropic", "pricing_available": True, "monitor": None,
        "price_quote": {"cny": {"input": 1, "output": 5}},
        "comparison_quote": {"cny": {"plain": 1.25}},
    }
    fixture = {
        "providers": [{"id": "fixture", "name": "Example relay",
                       "price_url": "https://example.com/pricing", "status": "ok",
                       "model_count": 1, "monitor_status": "not_integrated"}],
        "models": [
            {**base, "id": group, "group": group, "configured_routes": [{
                "route_id": "r", "route_name": "fixture route", "model_key": "m",
                "protocol": "anthropic",
                "group_association": {"status": "unassigned", "ticket": "receipt-" + group},
            }]} for group in ("standard", "cheap")
        ],
    }
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox","--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width":390,"height":844})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.evaluate("""fixture => {
            window.catalog = fixture;
            window.declarations = [];
            window.catalogReads = 0;
            window.fetch = async (url, opts = {}) => {
                if (url === '/api/model-market/group-declaration') {
                    window.declarations.push({body: JSON.parse(opts.body),
                        marker: opts.headers['X-AH-Request'], credentials: opts.credentials});
                    return new Promise(resolve => {
                        window.finishDeclaration = (status, body) => resolve({
                            ok: status === 200, status, json: async () => body
                        });
                    });
                }
                window.catalogReads += 1;
                return {ok:true, status:200, json:async()=>structuredClone(window.catalog)};
            };
        }""", fixture)
        page.add_script_tag(content=js)
        page.locator("#exactModel").select_option('claude-opus-4-6')
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        cheap = page.locator(".market-card").filter(has=page.get_by_text("cheap", exact=True))
        standard = page.locator(".market-card").filter(has=page.get_by_text("standard", exact=True))
        choose = cheap.get_by_label("实际使用的分组")
        save = cheap.get_by_role("button", name="保存所选分组")
        choose.wait_for()
        assert choose.input_value() == "" and save.is_disabled()
        # Even on the cheap card, explicitly select standard; no default from sorting.
        choose.select_option(label="standard · 仅此模型")
        page.once("dialog", lambda dialog: dialog.dismiss())
        save.click()
        assert page.evaluate("window.declarations.length") == 0
        page.once("dialog", lambda dialog: dialog.accept())
        save.click()
        page.wait_for_function("window.declarations.length === 1")
        posted = page.evaluate("window.declarations[0]")
        assert posted == {"body": {"provider_id": "fixture", "group": "standard",
                                   "route_id": "r", "model_key": "m",
                                   "model_name": "claude-opus-4-6",
                                   "ticket": "receipt-standard", "clear": False, "scope":"model"},
                          "marker": "1", "credentials": "same-origin"}
        assert page.locator("#refreshButton").is_disabled()
        assert page.evaluate("window.catalogReads") == 1
        page.evaluate("""() => {
            window.catalog.models[0].configured_routes[0].group_association =
                {status:'owner_declared', group:'standard', ticket:'new-standard'};
            window.catalog.models[1].configured_routes[0].group_association =
                {status:'declared_elsewhere', group:'standard', ticket:'new-cheap'};
            window.finishDeclaration(200, {ok:true,status:'owner_declared'});
        }""")
        standard.get_by_role("button", name="撤销分组登记").wait_for()
        assert "已登记其他分组：standard" in cheap.inner_text()
        assert "本线路历史不归入此报价组" in cheap.inner_text()
        assert "未核实权限" in standard.inner_text()
        page.locator("#onlyRegistered").check()
        assert page.locator(".market-card").count()==1
        assert standard.is_visible()
        page.locator("#onlyRegistered").uncheck()
        page.locator("#groupFilter").select_option(label="Example relay · cheap")
        assert page.locator(".market-card").count()==1
        assert cheap.is_visible()
        page.locator("#groupFilter").select_option("all")
        page.once("dialog", lambda dialog: dialog.accept())
        standard.get_by_role("button", name="撤销分组登记").click()
        page.wait_for_function("window.declarations.length === 2")
        assert page.evaluate("window.declarations[1].body.clear") is True
        assert page.evaluate("window.declarations[1].body.ticket") == "new-standard"
        page.evaluate("window.finishDeclaration(409, {detail:'线路身份或关联已改变，请刷新'})")
        page.get_by_text("线路身份或关联已改变，请刷新", exact=True).wait_for()
        assert standard.get_by_role("button", name="撤销分组登记").is_visible()
        assert page.locator("#refreshButton").is_enabled()
        page.evaluate("window.catalog.models[0].configured_routes[0].group_association.ticket = 'fresh-standard'")
        page.locator("#refreshButton").click()
        page.wait_for_function("window.catalogReads === 3 && !document.getElementById('refreshButton').disabled")
        page.once("dialog", lambda dialog: dialog.accept())
        standard.get_by_role("button", name="撤销分组登记").click()
        page.wait_for_function("window.declarations.length === 3")
        assert page.evaluate("window.declarations[2].body.ticket") == "fresh-standard"
        page.evaluate("""() => {
            for (const row of window.catalog.models) {
                row.configured_routes[0].group_association = {status:'unassigned',ticket:'cleared-' + row.group};
            }
            window.finishDeclaration(200, {ok:true,status:'unassigned'});
        }""")
        cheap.get_by_role("button", name="保存所选分组").wait_for()
        assert "实际分组待确认" in cheap.inner_text()
        assert cheap.get_by_role("button", name="保存所选分组").is_disabled()
        assert not errors, errors
        browser.close()

def test_market_directory_check_requires_confirmation():
    html=(ROOT/"static/model-market.html").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    fixture={"providers":[{"id":"fixture","name":"Example relay","price_url":"https://example.com/pricing",
                           "monitor_url":"","status":"ok","model_count":1,"monitor_status":"not_integrated"}],
             "models":[{"id":"row","provider_id":"fixture","provider":"Example relay",
                       "model_name":"claude-opus-4-6","group":"standard","group_ratio":1,"quota_type":0,
                       "protocols":["openai"],"pricing_available":True,"configured":True,
                       "configured_routes":[{"route_id":"r","route_name":"fixture route","model_key":"m",
                                             "protocol":"openai","directory_evidence":{"status":"unchecked","ticket":"fixture-ticket"}}]}]}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.evaluate("""fixture => {
            window.catalog=fixture; window.checks=[];
            window.fetch=async (url, opts={}) => {
                if(url==='/api/model-market/directory-check'){
                    window.checks.push(JSON.parse(opts.body));
                    return new Promise(resolve=>{window.finishCheck=()=>resolve({ok:true,status:200,json:async()=>({status:'listed'})});});
                }
                return {ok:true,status:200,json:async()=>structuredClone(window.catalog)};
            };
        }""",fixture)
        page.add_script_tag(content=js)
        page.locator("#exactModel").select_option('claude-opus-4-6')
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        b=page.get_by_role("button",name="核验本 Key 模型目录")
        b.wait_for()
        assert page.evaluate("window.checks.length")==0
        page.once("dialog",lambda d:d.dismiss())
        b.click()
        assert page.evaluate("window.checks.length")==0
        page.once("dialog",lambda d:d.accept())
        b.click()
        page.wait_for_function("window.checks.length===1")
        assert page.evaluate("window.checks[0]")=={"provider_id":"fixture","route_id":"r","model_key":"m",
                                                  "model_name":"claude-opus-4-6","ticket":"fixture-ticket","confirmed":True}
        assert page.locator("#refreshButton").is_disabled()
        page.evaluate("""() => {
            window.catalog.models[0].configured_routes[0].directory_evidence={status:'listed',checked_at:1796280000,ticket:'next'};
            window.finishCheck();
        }""")
        page.get_by_text("本 Key 请求的目录包含此模型 ID",exact=False).wait_for()
        assert "不证明分组、余额或实际调用权限" in page.locator(".market-card").first.inner_text()
        assert page.locator("#refreshButton").is_enabled()
        assert not errors,errors
        browser.close()

def test_market_route_group_selection_is_independent_of_cheapest_card():
    html=(ROOT/"static/model-market.html").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    base={"provider_id":"shuaiapi","provider":"帅API","model_name":"claude-opus-4-6",
          "quota_type":0,"protocols":["openai"],"pricing_available":True,"configured":True,
          "price_url":"https://example.com/pricing"}
    rows=[]
    for group,price,coverage in (("Claude-特惠",1.8,1),("Claude-标准",4,2)):
        rows.append({**base,"id":group,"group":group,"group_ratio":price/4,
                     "price_quote":{"cny":{"input":price,"output":price*5}},
                     "comparison_quote":{"cny":{"plain":price}},
                     "configured_routes":[{"route_id":"r","route_name":"我的标准线路","model_key":"opus",
                         "activity":{"requests":7,"cost_cny":.5},
                         "group_association":{"status":"unassigned","scope":"model",
                           "route_ticket":"route-"+group,"route_coverage":coverage,"route_total":3,
                           "legacy_groups":["Claude-特惠","Claude-标准"]}}]})
    rows.append({**base,"id":"Sonnet|纯享","model_name":"claude-sonnet-4-6","group":"Claude-纯享","group_ratio":1.35,
                 "configured_routes":[{"route_id":"r","route_name":"我的标准线路","model_key":"sonnet",
                     "group_association":{"status":"unassigned","scope":"model","route_ticket":"route-纯享",
                                          "route_coverage":1,"route_total":3}}]})
    fixture={"providers":[{"id":"shuaiapi","name":"帅API","status":"ok","monitor_status":"not_integrated"}],"models":rows}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.evaluate("""fixture => {
            window.catalog=fixture; window.posts=[];
            window.fetch=async (url, opts={}) => {
                if(url==='/api/model-market/group-declaration'){
                    const body=JSON.parse(opts.body);
                    window.posts.push(body);
                    for (const row of window.catalog.models) {
                        row.configured_routes[0].group_association={status:row.group===body.group?'owner_declared':'declared_elsewhere',
                            scope:'route',group:body.group,route_ticket:'updated-'+row.group,route_coverage:2,route_total:3};
                    }
                    return {ok:true,status:200,json:async()=>({ok:true})};
                }
                return {ok:true,status:200,json:async()=>structuredClone(window.catalog)};
            };
        }""",fixture)
        page.add_script_tag(content=js)
        page.locator("#exactModel").select_option('claude-opus-4-6')
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        cheap=page.locator(".market-card").first
        cheap.wait_for()
        assert "Claude-特惠" in cheap.inner_text()
        assert "仅同名线路" in cheap.inner_text()
        page.locator("#groupFilter").select_option(label="帅API · Claude-特惠")
        choice=cheap.get_by_label("实际使用的分组")
        assert choice.input_value()==""
        assert "Claude-纯享 · 整条线路 1/3 个模型列在该组" in choice.inner_text()
        assert cheap.get_by_role("button",name="保存所选分组").is_disabled()
        choice.select_option(label="Claude-标准 · 整条线路 2/3 个模型列在该组")
        confirmation=[]
        def accept(dialog):
            confirmation.append(dialog.message)
            dialog.accept()
        page.once("dialog",accept)
        cheap.get_by_role("button",name="保存所选分组").click()
        page.wait_for_function("window.posts.length===1 && !document.getElementById('refreshButton').disabled")
        assert page.evaluate("window.posts[0]")=={"provider_id":"shuaiapi","route_id":"r","model_key":"opus",
             "model_name":"claude-opus-4-6","group":"Claude-标准","ticket":"route-Claude-标准","clear":False,"scope":"route"}
        assert "2/3" in confirmation[0] and "Claude-标准" in confirmation[0]
        assert "本线路历史不归入此报价组" in cheap.inner_text()
        assert "小本本单价估算" not in cheap.inner_text()
        page.locator("#groupFilter").select_option("all")
        page.locator("#onlyRegistered").check()
        assert page.locator(".market-card").count()==1
        assert "整条线路已登记为此分组" in page.locator(".market-card").first.inner_text()
        assert "Claude-标准" in page.locator(".market-card").first.inner_text()
        assert not errors,errors
        browser.close()

def test_gemini_discovery_shows_all_suppliers_beyond_first_page_and_own_inventory():
    html=(ROOT/"static/model-market.html").read_text()
    css=(ROOT/"static/model-market.css").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    providers=[{"id":x,"name":x,"status":"ok","monitor_status":"ok" if x=="B" else "not_integrated"} for x in ("A","B","C")]
    base={"model_name":"gemini-3.8-flash","quota_type":0,"protocols":["openai"],
          "pricing_available":True,"configured":False,"group_ratio":1,"comparison_quote":{"cny":{"plain":.1}}}
    rows=[{**base,"id":str(i),"provider_id":"A","provider":"A","group":str(i)} for i in range(90)]
    rows += [{**base,"id":"b","provider_id":"B","provider":"B","model_name":"gemini-4-neon","group":"standard",
              "comparison_quote":{"cny":{"plain":5}},"monitor":{"status":"healthy","label":"正常","success_rate":98,"total_requests":10}},
             {**base,"id":"c","provider_id":"C","provider":"C","model_name":"[x]gemini-4-carbon","group":"probe",
              "pricing_available":False,"comparison_quote":{},"monitor":{"status":"healthy","label":"旧监控","success_rate":99}}]
    fixture={"providers":providers,"models":rows,"own_routes":[{"route_id":"r","route_name":"My saved relay","provider":"Unknown",
        "models":[{"model_name":"gemini-unlisted","catalog_count":0,"group":"standard","group_status":"group_not_in_catalog"}]}]}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.add_style_tag(content=css)
        page.evaluate("fixture => {window.fetch=async()=>({ok:true,status:200,json:async()=>fixture});}",fixture)
        page.add_script_tag(content=js)
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        page.get_by_role("button",name="Gemini 全系列").click()
        assert page.locator(".market-card").count()==0
        page.locator("#exactModel").select_option("gemini-3.8-flash")
        assert page.locator(".market-supplier-quote").count()==1
        assert page.locator(".market-supplier-quote[open]").count()==0
        page.locator("#supplierOverview").evaluate("(e)=>e.open=true")
        assert "搜索命中 1 家 · 90 条目录记录" in page.locator("#discoverySummary").inner_text()
        page.locator("#exactModel").select_option("gemini-4-neon")
        assert page.locator(".market-card").count()==1
        page.locator('[data-discovery-provider="B"]').click()
        assert page.locator(".market-supplier-quote[open]").count()==1
        assert "gemini-4-neon" in page.locator(".market-card").first.text_content()
        page.locator("#exactModel").select_option("[x]gemini-4-carbon")
        assert "仅监控记录 · 无匹配报价" in page.locator(".market-card").first.text_content()
        page.locator("#ownFeedSearch").fill("gemini")
        page.locator(".market-own-route summary").click()
        assert "gemini-unlisted" in page.locator("#ownFeedRoutes").inner_text()
        assert "登记组暂未匹配目录" in page.locator("#ownFeedRoutes").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors,errors
        browser.close()

def test_inventory_batch_checks_only_search_matches_once_after_confirmation():
    html=(ROOT/"static/model-market.html").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    routes=[]
    for i,name in enumerate(("gemini-first","gemini-second","claude-other")):
        routes.append({"route_id":str(i),"route_name":name,"provider":"fixture",
            "directory_check":{"provider_id":"p","route_id":str(i),"model_key":name,"model_name":name,
                               "scope":"inventory","confirmed":True,"ticket":"receipt-"+str(i)},
            "models":[{"model_name":name,"group_status":"unassigned","public_directory":"not_listed",
                       "directory_evidence":{"status":"unchecked"},"recent_activity":{"completed":3,"failed":1,"interrupted":2}}]})
    fixture={"providers":[],"models":[],"own_routes":routes}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.evaluate("""fixture=>{
            window.catalog=fixture;window.posts=[];
            window.fetch=async (url,opts={})=>{
                if(url==='/api/model-market/directory-check'){
                    const body=JSON.parse(opts.body);
                    window.posts.push(body.route_id);
                    if(body.route_id==='1') return {ok:false,status:409};
                    return new Promise(resolve=>{window.finish=()=>{
                      const r=window.catalog.own_routes[0];
                      r.models[0].directory_evidence={status:'listed',checked_at:1796350000};
                      r.discovery={directory_count:3,new_count:2,public_new_ids:['gemini-new'],public_new_count:1,checked_at:1796350000};
                      resolve({ok:true,status:200,json:async()=>({status:'listed'})});
                    };});
                }
                return {ok:true,status:200,json:async()=>structuredClone(window.catalog)};
            };
        }""",fixture)
        page.add_script_tag(content=js)
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        page.locator("#ownFeedSearch").fill("gemini")
        b=page.locator("#ownCheckBatch")
        page.wait_for_function("!document.getElementById('ownCheckBatch').disabled")
        assert "2 条" in b.inner_text()
        assert page.evaluate("window.posts.length")==0
        page.once("dialog",lambda d:d.dismiss())
        b.click()
        assert page.evaluate("window.posts.length")==0
        page.once("dialog",lambda d:d.accept())
        b.click()
        page.wait_for_function("window.posts.length===1")
        assert b.is_disabled() and page.locator("#refreshButton").is_disabled()
        page.evaluate("window.finish()")
        page.wait_for_function("window.posts.length===2 && !document.getElementById('ownCheckBatch').disabled")
        assert page.evaluate("window.posts")==["0","1"]
        assert "成功 1 条线路" in page.locator("#ownCheckStatus").inner_text()
        page.locator(".market-own-route").first.locator("summary").click()
        assert "本 Key 目录列出" in page.locator("#ownFeedRoutes").inner_text()
        assert "gemini-new" in page.locator("#ownFeedRoutes").inner_text()
        assert "今天及昨天：正常 3 / 4" in page.locator("#ownFeedRoutes").inner_text()
        assert not errors,errors
        browser.close()

def test_supplier_inventory_group_prices_and_catalog_history_on_mobile():
    html=(ROOT/"static/model-market.html").read_text()
    css=(ROOT/"static/model-market.css").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    routes=[]
    for i,group,price,endpoint in ((0,"标准",4,"same"),(1,"特惠",1.8,"same"),(2,"标准",6,"different")):
        routes.append({"route_id":str(i),"route_name":"线路"+str(i),"provider_id":"p","provider":"示例站",
                       "endpoint_bucket":endpoint,"group_management":{"current_group":group,"status":"owner_declared","choices":[
                           {"provider_id":"p","route_id":str(i),"model_key":"m"+str(i),"model_name":"gemini-4-neon",
                            "group":"另一组","scope":"route","clear":False,"ticket":"receipt-"+str(i),
                            "coverage":1,"total":1,"description":"站方说明"}]},
                       "models":[{"model_name":"gemini-4-neon","group":group,"group_status":"owner_declared",
                                  "group_price_status":"quoted","group_quote":{"quota_type":0,"price_quote":{"cny":{"input":price,"output":price*5}}},
                                  "public_directory":"listed","recent_activity":{"completed":3,"failed":1}}]})
    fixture={"providers":[{"id":"p","name":"示例站","status":"ok","monitor_status":"ok"}],"models":[],
             "own_routes":routes,"public_history":{"status":"ok","events":[
                 {"provider_id":"p","model_name":"gemini-old","group_name":"标准","kind":"absent","observed_at":1796350000,"previous_at":1796340000},
                 {"provider_id":"p","model_name":"claude-old","group_name":"特惠","kind":"listed","observed_at":1796350000,"previous_at":1796340000}]}}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.add_style_tag(content=css)
        page.evaluate("""fixture=>{
            window.catalog=fixture;window.posts=[];
            window.fetch=async (url,opts={})=>{
                if(url==='/api/model-market/group-declaration'){
                    const body=JSON.parse(opts.body);
                    window.posts.push(body);
                    const route=window.catalog.own_routes.find(r=>r.route_id===body.route_id);
                    route.group_management.current_group=body.group;
                    route.models[0].group=body.group;
                    route.models[0].group_quote=null;
                    route.models[0].group_price_status='not_listed';
                    return {ok:true,status:200,json:async()=>({ok:true})};
                }
                return {ok:true,status:200,json:async()=>structuredClone(window.catalog)};
            };
        }""",fixture)
        page.add_script_tag(content=js)
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        page.locator(".market-own-supplier").wait_for()
        assert page.locator(".market-own-supplier").count()==1
        assert page.locator(".market-own-endpoint").count()==2
        assert page.locator(".market-own-endpoint").first.locator(".market-own-route").count()==2
        assert page.locator(".market-own-endpoint").first.get_by_role("link",name="＋ 同址新增分组").get_attribute("href")=="/settings?group_for=0"
        assert page.locator(".market-own-endpoint").last.get_by_role("link",name="＋ 同址新增分组").get_attribute("href")=="/settings?group_for=2"
        first=page.locator(".market-own-route").nth(0)
        second=page.locator(".market-own-route").nth(1)
        first.locator("summary").click()
        second.locator("summary").click()
        assert "输入 ¥4 · 输出 ¥20" in first.locator(".market-own-price").inner_text()
        assert "输入 ¥1.8 · 输出 ¥9" in second.locator(".market-own-price").inner_text()
        assert "今天及昨天：正常 3 / 4" in first.inner_text()
        assert first.get_by_role("button",name="保存分组登记").is_disabled()
        first.get_by_label("库存实际分组").select_option(label="另一组 · 1/1 个模型列在该组 · 站方说明")
        page.once("dialog",lambda d:d.dismiss())
        first.get_by_role("button",name="保存分组登记").click()
        assert page.evaluate("window.posts.length")==0
        page.once("dialog",lambda d:d.accept())
        first.get_by_role("button",name="保存分组登记").click()
        page.wait_for_function("window.posts.length===1 && !document.getElementById('refreshButton').disabled")
        assert page.evaluate("window.posts[0]")=={"provider_id":"p","route_id":"0","model_key":"m0","model_name":"gemini-4-neon","group":"另一组","scope":"route","clear":False,"ticket":"receipt-0"}
        first.locator("summary").click()
        assert "登记组暂无此模型报价" in first.inner_text()
        assert "特惠" in second.locator("summary").inner_text()
        page.locator("#modelSearch").fill("gemini")
        page.locator("#catalogHistoryPanel summary").click()
        assert "gemini-old" in page.locator("#catalogHistoryEvents").inner_text()
        assert "本次目录未列出" in page.locator("#catalogHistoryEvents").inner_text()
        assert "claude-old" not in page.locator("#catalogHistoryEvents").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors,errors
        browser.close()

def test_market_group_link_creates_only_blank_same_address_draft():
    source=(ROOT/"static/settings.html").read_text()
    js=source[source.index("function newCustomModel()"):source.index("// 默认模型：")]
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content('<details><summary>线路</summary><div id="customRoutesList"></div></details>')
        page.add_script_tag(content="""
        var customModelRoutes=[], protocolSavedModels=new Map(), protocolProbeBusy=false;
        var counter=0;
        const $=x=>document.getElementById(x), makeRouteId=()=> 'new-'+(++counter);
        const escHtml=x=>String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');
        const escAttr=escHtml;
        window.alert=x=>{throw Error(x)};
        """+js+"""
        customModelRoutes=normalizeRoutesForUi([
           {id:'standard',name:'标准',base_url:'https://relay.example/v1',api_key:'fixture-a',models:[{key:'a-gemini',model:'gemini'}]},
           {id:'cheap',name:'特惠',base_url:'https://relay.example/other',api_key:'fixture-b',models:[{key:'b-gemini',model:'gemini'}]}
        ]);
        const before=JSON.stringify(collectCustomRoutes());
        renderCustomRoutes();
        """)
        assert page.evaluate("addCustomGroupForId('missing')===null")
        assert page.evaluate("customModelRoutes.length")==2
        draft=page.evaluate("addCustomGroupForId('cheap')")
        assert draft["base_url"]=="https://relay.example/other"
        assert draft["api_key"]=="" and draft["name"]=="" and draft["models"][0]["model"]==""
        assert page.locator("details").first.evaluate("(el)=>el.open")
        card=page.locator('[data-route-id="new-1"]')
        assert card.is_visible()
        # The original records are untouched; don't collect an incomplete draft.
        assert page.evaluate("""() => {
            const draft=customModelRoutes.pop();
            const same=JSON.stringify(collectCustomRoutes())===before;
            customModelRoutes.push(draft);
            return same;
        }""")
        assert not errors,errors
        browser.close()

def test_reported_performance_without_sample_count_is_not_healthy():
    html=(ROOT/"static/model-market.html").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    fixture={"providers":[{"id":"micu","name":"米醋","status":"auth_or_private","monitor_status":"ok",
                         "monitor_url":"https://example.com/monitoring","monitor_count":1,
                         "monitor_group_observations":[{"group":"standard","reported_rate":100,"fresh":True},
                                                       {"group":"old","reported_rate":100,"fresh":False}]}],
             "models":[{"provider_id":"micu","provider":"米醋","model_name":"gemini-fixture","group":"standard",
                        "id":"micu-monitor-fixture","pricing_available":False,"comparison_quote":{},"protocols":[],
                        "monitor":{"group":"standard","status":"unknown","sample_kind":"reported","sample_sufficient":False,
                                   "reported_success_rate":100,"success_rate":None,"total_requests":None,
                                   "first_token_avg_ms":600,"time_window":"1小时站方汇总"}}]}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.evaluate("fixture=>{window.catalog=fixture;window.fetch=async()=>({ok:true,status:200,json:async()=>structuredClone(window.catalog)});}",fixture)
        page.add_script_tag(content=js)
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        page.locator("#modelSearch").fill("gemini")
        page.locator(".market-card").wait_for(timeout=5000)
        assert "站方报告 100%（样本数未知，不计为正常）" in page.locator(".market-card").inner_text()
        assert "首 token 均值 600 ms" in page.locator(".market-card").inner_text()
        assert "0 家有公开正常记录" in page.locator("#discoverySummary").inner_text()
        page.locator("#statusFilter").select_option("healthy")
        assert page.locator(".market-card").count()==0
        page.locator("#statusFilter").select_option("unknown")
        assert page.locator(".market-card").count()==1
        assert "2 个公开分组汇总（非模型实测）" in page.locator("#providerDirectory").text_content()
        assert "old · 旧数据／未知" in page.locator("#providerDirectory").text_content()
        page.evaluate("window.catalog.providers[0].monitor_status='stale';window.catalog.providers[0].monitor_group_observations=[];window.catalog.models[0].monitor.reported_success_rate=null")
        page.locator("#refreshButton").click()
        page.wait_for_function("!document.getElementById('refreshButton').disabled")
        assert "站方报告 100%" not in page.locator(".market-card").inner_text()
        assert not errors,errors
        browser.close()

def test_own_evidence_overview_distinguishes_outcomes_directory_and_stale_on_mobile():
    html=(ROOT/"static/model-market.html").read_text()
    css=(ROOT/"static/model-market.css").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    now=1796789000
    cases=[
        ("gemini-observed",18,1,1,now-30,"listed"),
        ("gemini-small",1,0,0,now-20,"unchecked"),
        ("gemini-failed",2,3,1,now-10,"listed"),
        ("gemini-old",90,0,0,now-200000,"listed"),
        ("gemini-directory",90,0,0,now-10,"not_listed"),
        ("claude-other",12,0,0,now-5,"listed"),
    ]
    routes=[]
    for name,c,f,i,t,d in cases:
        routes.append({"route_id":name,"route_name":name,"provider":"Fixture supplier","endpoint_bucket":name,
          "models":[{"model_name":name,"model_key":"alias-"+name,
                     "group_status":"owner_declared","group":"Fixture group","group_price_status":"quoted",
                     "group_quote":{"quota_type":1,"price_quote":{"cny":{"request":0.01}}},
                     "directory_evidence":{"status":d},"recent_activity":{"requests":c+f+i+7,
                          "completed":c,"failed":f,"interrupted":i,"last_seen":t}}]})
    fixture={"providers":[],"models":[],"own_routes":routes,"generated_at":now}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        page=browser.new_page(viewport={"width":390,"height":844})
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js"></script>',''))
        page.add_style_tag(content=css)
        page.evaluate("""fixture=>{
            window.catalog=fixture;window.requests=[];window.fail=false;
            window.fetch=async (url,opts={})=>{
                window.requests.push({url,method:opts.method||"GET"});
                return window.fail?{ok:false,status:503}:{ok:true,status:200,json:async()=>structuredClone(window.catalog)};
            };
        }""",fixture)
        page.add_script_tag(content=js)
        page.evaluate("document.querySelectorAll('#advancedFilters,#quoteDetails,#supplierOverview,#ownFeedInventory,#providerDirectoryPanel,.market-meta,.market-comparison').forEach(e=>e.open=true)")
        page.locator("#exactModel").select_option("gemini-observed")
        assert page.locator("#ownEvidenceRows [data-evidence=observed]").count()==1
        assert "完成 18 · 失败 1 · 中断 1" in page.locator("#ownEvidenceRows article").first.inner_text()
        assert "用量账本 27 次（独立口径）" in page.locator("#ownEvidenceRows article").first.inner_text()
        assert "¥0.01" in page.locator("#ownEvidenceRows article").first.inner_text()
        page.locator("#exactModel").select_option("gemini-directory")
        assert page.locator("#ownEvidenceRows [data-evidence=attention]").count()==1
        page.locator("#exactModel").select_option("gemini-old")
        assert page.locator("#ownEvidenceRows [data-evidence=unknown]").count()==1
        assert page.evaluate("window.requests.length")==1
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.evaluate("window.fail=true")
        page.locator("#refreshButton").click()
        page.get_by_text("家庭记录尚未刷新，暂不提供近期判断。",exact=True).wait_for()
        assert page.locator("#ownEvidenceRows article").count()==0
        assert not errors,errors
        browser.close()


def test_comparison_first_exact_model_and_evidence():
    import json
    html=(ROOT/"static/model-market.html").read_text()
    css=(ROOT/"static/common.css").read_text()+(ROOT/"static/model-market.css").read_text()
    js=(ROOT/"static/model-market.js").read_text()
    now=1797397000
    base={"provider_id":"p","provider":"示例站","model_name":"claude-opus-4-6",
          "pricing_available":True,"quota_type":0,"protocols":[],"group_ratio":1,
          "price_quote":{"cny":{"input":1,"output":5,"cache_read":.1}},
          "comparison_quote":{"cny":{"plain":1.25}}}
    own={"route_id":"saved","route_name":"我的标准线","provider_id":"p","provider":"示例站",
         "models":[{"model_name":"claude-opus-4-6","model_key":"opus","group":"标准",
                    "group_status":"owner_declared","group_price_status":"quoted",
                    "group_quote":{"quota_type":0,"price_quote":{"cny":{"input":4,"output":20}},"comparison_quote":{"cny":{"plain":5}}},
                    "recent_activity":{"completed":19,"failed":1,"interrupted":0,"requests":25,"last_seen":now-60}}]}
    route={"route_id":"saved","route_name":"我的标准线","model_key":"opus","group_association":{"status":"owner_declared","group":"标准"}}
    fixture={"generated_at":now,"providers":[{"id":"p","name":"示例站","status":"ok","monitor_status":"ok"}],
             "models":[{**base,"id":"cheap","group":"特惠","configured":True,"configured_routes":[{**route,"group_association":{"status":"declared_elsewhere","group":"标准"}}],
                        "monitor":{"status":"healthy","success_rate":99,"total_requests":100}},
                       {**base,"id":"std","group":"标准","configured":True,"configured_routes":[route],
                        "comparison_quote":{"cny":{"plain":5}}},
                       {**base,"id":"other","model_name":"[MAX]claude-opus-4-6","group":"其他型号"},
                       {**base,"id":"unknown","group":"积分","price_quote":{"nominal":{"input":0.01}},"comparison_quote":{}}],
             "own_routes":[own]}
    with pw.sync_playwright() as p:
        browser=p.chromium.launch(headless=True,args=["--no-sandbox","--disable-dev-shm-usage"])
        for width,height in [(390,844),(1440,900)]:
            for theme in ("light","dark"):
                page=browser.new_page(viewport={"width":width,"height":height})
                errors=[]
                page.on("pageerror",lambda e:errors.append(str(e)))
                page.set_content(html.replace('<link rel="stylesheet" href="/static/common.css">','').replace('<link rel="stylesheet" href="/static/model-market.css?v=model-first-20261216">','').replace('<script src="/static/common.js"></script>','').replace('<script src="/static/model-market.js?v=model-first-20261216"></script>',''))
                page.add_style_tag(content=css)
                page.evaluate("(theme)=>document.documentElement.dataset.theme=theme",theme)
                page.evaluate("""fixture=>{window.fail=false;window.calls=[];window.fetch=async(url,opts={})=>{window.calls.push(url);return window.fail?{ok:false,status:503}:{ok:true,json:async()=>fixture}}}""",fixture)
                page.add_script_tag(content=js)
                page.locator("[data-model-choice]").first.wait_for()
                assert not page.locator("#quoteDetails").evaluate("(e)=>e.open")
                assert not page.locator("#advancedFilters").evaluate("(e)=>e.open")
                assert page.locator(".market-compare-row").count()==0
                assert page.locator(".market-card").count()==0
                assert not page.locator("#providerDirectoryPanel").evaluate("(e)=>e.open")
                page.locator("#modelSearch").fill("opus-4-6")
                page.locator("#exactModel").select_option("claude-opus-4-6")
                assert page.locator(".market-compare-row").count()==3
                assert page.locator(".market-supplier-quote[open]").count()==0
                page.locator(".market-supplier-quote summary").click()
                assert page.locator(".market-supplier-quote[open]").count()==1
                assert page.locator("#ownFeedSearch").input_value()=="opus-4-6"
                cheap=page.locator(".market-compare-row").filter(has=page.get_by_text("特惠",exact=True))
                std=page.locator(".market-compare-row").filter(has=page.get_by_text("标准",exact=True))
                unknown=page.locator(".market-compare-row").filter(has=page.get_by_text("积分",exact=True))
                assert "同名线路 · 分组未确认" in cheap.inner_text() and "公开正常" in cheap.inner_text()
                assert "近期完成较稳定" in std.inner_text() and "95% · 19/20 完成" in std.inner_text()
                assert "未知" in unknown.inner_text() and "¥0.01" not in unknown.inner_text()
                assert "¥5" in page.locator("#ownEvidenceRows").inner_text()
                assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                page.locator("#marketQuotes").scroll_into_view_if_needed()
                page.screenshot(path=str(ROOT.parent.parent/f"compare-preview-{width}-{theme}.png"))
                cheap.get_by_role("button",name="详情").click()
                assert page.locator("#quoteDetails").evaluate("(e)=>e.open")
                assert page.locator(".market-card:visible").count()==1
                page.locator("#allQuoteDetails").click()
                assert page.locator(".market-card:visible").count()==3
                page.locator("#providerDirectoryPanel summary").click()
                page.locator("[data-provider-browse=p]").click()
                assert page.locator("#modelSearch").input_value()=="示例站"
                assert page.locator(".market-compare-row").count()==0
                page.locator('[data-model-choice="claude-opus-4-6"]').click()
                assert page.locator(".market-supplier-quote").count()==1
                assert not page.locator(".market-supplier-quote").evaluate("(e)=>e.open")
                page.locator(".market-supplier-quote summary").click()
                page.locator("#currencyFilter").select_option("nominal")
                assert "未知" in std.locator(".market-compare-cost").inner_text()
                page.evaluate("window.fail=true")
                page.locator("#refreshButton").click()
                page.get_by_text("家庭记录尚未刷新，暂不提供近期判断。",exact=True).wait_for()
                assert "报价未刷新" in page.locator("#comparisonHint").inner_text()
                assert not page.locator(".market-compare-state .positive").count()
                assert page.evaluate("window.calls.every(x=>x==='/api/model-market/catalog'||x==='/api/model-market/refresh')")
                assert not errors,errors
                page.close()
        browser.close()
