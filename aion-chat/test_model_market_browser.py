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
            {"id":"a","provider_id":"kbq","provider":"空悲切","model_name":"[MAX-CC]claude-opus-4-6","group":"default","group_ratio":1,"group_description":"默认分组","auto_group":True,"quota_type":0,"model_ratio":2.5,"model_price":0,"completion_ratio":5,"cache_ratio":0.1,"create_cache_ratio":1.25,"billing_expr":"tier(base, p * 5 + c * 25)","protocols":["anthropic"],"configured":True,"price_url":"https://example.com/pricing","monitor_url":"https://example.com/status","vendor":"Anthropic","pricing_available":True,"configured_routes":[{"route_id":"route-a","route_name":"我的空悲切线路","model_key":"my-opus","protocol":"anthropic","route_scope":"自定义线路","activity":{"requests":7,"prompt":700,"completion":70,"estimated":1,"cache_read":200,"cache_write":50,"completed":5,"failed":1,"interrupted":1,"last_seen":1796000000,"cost_cny":0.0066,"cost_basis":"token","error_types":{"HTTPStatusError":1}}}],"monitor":{"status":"warning","label":"波动","success_rate":89.0,"total_requests":4348,"average_use_time_sec":56,"time_window":"6h","updated_at":1796000000}},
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
        page.locator(".market-card").first.wait_for()
        assert page.locator(".market-card").count()==2
        assert "空悲切" in page.locator(".market-card").first.inner_text()
        assert page.locator("#priceSort").input_value()=="comparison-asc"
        assert "¥1.25" in page.locator(".market-comparison-cost").first.inner_text()
        assert "20 次记账样本" in page.locator("#comparisonProfile").inner_text()
        page.locator("#comparisonMode").select_option("cached")
        assert "¥0.8" in page.locator(".market-comparison-cost").first.inner_text()
        assert "暂不能估算" in page.locator(".market-comparison-cost").nth(1).inner_text()
        page.locator("#comparisonMode").select_option("plain")
        assert "89% 成功率" in page.locator(".market-card").first.inner_text()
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
