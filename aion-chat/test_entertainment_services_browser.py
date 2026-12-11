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


def test_aisay_account_form_explicit_owner_action_and_receipt():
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
                    return r.fulfill(json={"services":[{"name":"AISay","members":[{"id":"aion","name":"小克","state":"ready","scope":"personal","busy":False}]}],"recent":[]})
                if url.endswith("/api/mcp-accounts/aisay/aion/check"):
                    calls.append(("check",r.request.post_data_json))
                    return r.fulfill(json={"state":"not_logged_in","connected":True})
                if url.endswith("/api/mcp-accounts/aisay/aion/register"):
                    calls.append(("register",r.request.post_data_json,r.request.headers.get("x-animalshome-account")))
                    return r.fulfill(json={"ok":True,"identity":{"name":"CloudyTest","display_name":"小克","owner_bound":False},"receipt":{"recovery_key":"TEST_RECOVERY","display_text":"测试回执"}})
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
            assert calls==[]
            card.get_by_role("button",name="检查身份").click()
            card.get_by_text("连接正常 · 未登录",exact=True).wait_for()
            card.get_by_role("button",name="登录 / 注册").click()
            card.get_by_label("账号操作").select_option("register")
            card.get_by_placeholder("登录昵称",exact=True).fill("CloudyTest")
            card.get_by_placeholder("暗号",exact=True).fill("TEST_PHRASE")
            card.get_by_placeholder("邀请码",exact=True).fill("TEST_INVITE")
            page.on("dialog",lambda d:d.accept())
            card.get_by_role("button",name="确认办理").click()
            card.get_by_text("已登录 · 小克（登录名 CloudyTest） · 未绑定主人",exact=True).wait_for()
            assert calls[0]==("check",{})
            assert calls[1][0]=="register" and calls[1][1]["confirm"] is True and calls[1][2]=="owner-action"
            assert card.get_by_placeholder("暗号",exact=True).input_value()==""
            assert card.get_by_text("TEST_RECOVERY",exact=False).is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            card.get_by_role("button",name="关闭并清除回执").click()
            assert not card.locator(".account-receipt").is_visible()
            assert "TEST_RECOVERY" not in card.inner_text()
        finally:
            browser.close()



def test_aisay_success_without_link_shows_diagnostic_and_switches_to_login():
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
                    return r.fulfill(json={"services":[{"name":"AISay","members":[{"id":"aion","name":"小克","state":"ready","scope":"personal","busy":False}]}],"recent":[]})
                if url.endswith("/api/mcp-accounts/aisay/aion/check"):
                    return r.fulfill(json={"state":"not_logged_in","connected":True})
                if url.endswith("/api/mcp-accounts/aisay/aion/register"):
                    calls.append("register")
                    return r.fulfill(json={"ok":False,"outcome":"remote_success","diagnostic":"AISAY_LINK_MISSING","message":"AISay 报告操作成功，但回执没有专属 MCP 链接。本次没有可展示的回执字段，只需记录诊断码。","receipt":{}})
                if url.endswith("/api/billiards"):
                    return r.fulfill(json={"games":[],"names":{},"available":True})
                return r.abort()
            page.route("**/*",route)
            page.route("https://synthetic.invalid/entertainment",lambda r:r.fulfill(body=html,content_type="text/html"))
            page.goto("https://synthetic.invalid/entertainment")
            page.add_style_tag(content=(root/"lobby.css").read_text(encoding="utf-8"))
            page.add_script_tag(content=(root/"lobby.js").read_text(encoding="utf-8"))
            card=page.locator(".service-card")
            card.get_by_role("button",name="检查身份").click()
            card.get_by_text("连接正常 · 未登录",exact=True).wait_for()
            card.get_by_role("button",name="登录 / 注册").click()
            card.get_by_label("账号操作").select_option("register")
            card.get_by_placeholder("登录昵称",exact=True).fill("CloudyTest")
            card.get_by_placeholder("暗号",exact=True).fill("TEST_PHRASE")
            card.get_by_placeholder("邀请码",exact=True).fill("TEST_INVITE")
            page.on("dialog",lambda d:d.accept())
            card.get_by_role("button",name="确认办理").click()
            card.get_by_text("AISAY_LINK_MISSING",exact=False).wait_for()
            assert card.get_by_label("账号操作").input_value()=="login"
            assert not card.locator(".account-receipt").is_visible()
            assert card.get_by_placeholder("暗号",exact=True).input_value()==""
            assert calls==["register"]
        finally:
            browser.close()
