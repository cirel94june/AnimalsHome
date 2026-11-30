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
            {"id":"a","provider_id":"kbq","provider":"空悲切","model_name":"[MAX-CC]claude-opus-4-6","group":"default","group_ratio":1,"group_description":"默认分组","auto_group":True,"quota_type":0,"model_ratio":2.5,"model_price":0,"completion_ratio":5,"cache_ratio":0.1,"create_cache_ratio":1.25,"billing_expr":"tier(base, p * 5 + c * 25)","protocols":["anthropic"],"configured":True,"price_url":"https://example.com/pricing","monitor_url":"https://example.com/status","vendor":"Anthropic","pricing_available":True,"monitor":{"status":"warning","label":"波动","success_rate":89.0,"total_requests":4348,"average_use_time_sec":56,"time_window":"6h","updated_at":1796000000}},
            {"id":"b","provider_id":"shuaiapi","provider":"帅API","model_name":"claude-opus-4-6","group":"Claude-标准","group_ratio":1,"group_description":"标准组","auto_group":False,"quota_type":0,"model_ratio":2.5,"model_price":0,"completion_ratio":5,"cache_ratio":0.1,"create_cache_ratio":1.25,"billing_expr":"","protocols":["openai","anthropic"],"configured":False,"price_url":"https://example.org/pricing","monitor_url":"https://example.org/status","vendor":"Anthropic","pricing_available":True,"monitor":None},
        ],
        "generated_at":1796000000,
        "refresh_limited":False,
    }
    fixture["models"][0]["price_quote"] = {"nominal":{"input":1,"output":5,"cache_read":.1}, "cny":{"input":1,"output":5,"cache_read":.1}}
    fixture["models"][1]["price_quote"] = {"nominal":{"input":2,"output":10,"cache_read":.2}, "cny":{"input":2,"output":10,"cache_read":.2}}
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
        assert "89% 成功率" in page.locator(".market-card").first.inner_text()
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
        assert not errors, errors
        browser.close()
