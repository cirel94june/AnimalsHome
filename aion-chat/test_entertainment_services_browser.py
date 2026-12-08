"""Mobile browser test for the actual entertainment service directory; mocked HTTP only."""
import re
from pathlib import Path
import json

from playwright.sync_api import sync_playwright


def test_mobile_service_cards_use_canonical_name_and_selected_actor():
    root=Path(__file__).parent/"entertainment"
    html=re.sub(r"<script\b[^>]*>[\s\S]*?</script>","",(root/"lobby.html").read_text(encoding="utf-8"))
    html=re.sub(r"<link\b[^>]*>","",html)
    calls=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page(viewport={"width":375,"height":812})
            def route(r):
                url=r.request.url
                if url.endswith("/api/mcp-services"):
                    return r.fulfill(json={"services":[{"name":"4399","members":[
                      {"id":"aion","name":"小克","state":"ready","scope":"personal","busy":False},
                      {"id":"connor","name":"狐狸","state":"ready","scope":"personal","busy":False},
                      {"id":"ai3","name":"狗蛋","state":"disabled","scope":None,"busy":False}]}],
                      "recent":[{"actor":"aion","service":"4399","status":"ok","at":1234}]})
                if url.endswith("/api/mcp-services/4399/outing"):
                    calls.append(r.request.post_data_json)
                    return r.fulfill(json={"started":True})
                if url.endswith("/api/billiards"):
                    return r.fulfill(json={"games":[],"names":{},"available":True})
                return r.abort()
            page.route("**/*",route)
            page.route("https://synthetic.invalid/entertainment",lambda r:r.fulfill(body=html,content_type="text/html"))
            page.goto("https://synthetic.invalid/entertainment")
            page.add_style_tag(content=(root/"lobby.css").read_text(encoding="utf-8"))
            page.add_script_tag(content=(root/"lobby.js").read_text(encoding="utf-8"))
            card=page.locator(".service-card")
            card.wait_for()
            assert card.get_by_text("4399",exact=True).is_visible()
            assert card.get_by_text("狗蛋 · 未启用",exact=True).is_visible()
            assert card.locator("select option").count()==2
            assert page.locator("#recentServiceVisits").get_by_text("小克 · 4399 · 已回来",exact=False).is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            card.locator("select").select_option("connor")
            card.locator("input").fill("看看小游戏")
            card.get_by_role("button",name="出发",exact=True).click()
            card.get_by_text("已出发，回来会在私聊分享结果。").wait_for()
            assert calls==[{"actor":"connor","purpose":"看看小游戏"}]
        finally:
            browser.close()
