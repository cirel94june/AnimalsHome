"""Optional Chromium regression using real skin/desk JS and synthetic data."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).parent


def test_widget_settings_save_reload_and_failure():
    from skin import inject_html
    saved = {"enabled": True, "desk": {"widgets": ["meet", "notes", "cal"], "sizes": {}}}
    fail = [False]
    errors = []
    home = inject_html((ROOT / "static/home.html").read_bytes())

    def route(r):
        path = urlsplit(r.request.url).path
        if path == "/":
            r.fulfill(content_type="text/html; charset=utf-8", body=home)
        elif path == "/api/skin/desk":
            if fail[0]:
                fail[0] = False
                r.fulfill(status=500, json={"detail": "test"})
            else:
                saved["desk"] = r.request.post_data_json
                r.fulfill(json=saved)
        elif path == "/api/skin":
            r.fulfill(json=saved)
        elif path == "/api/home/layout":
            r.fulfill(json={"version": 2, "positions": {"folder-home": 0, "__rows": 4}})
        elif path == "/api/actors":
            r.fulfill(json={"user":{"name":"Test","avatar":""},"actors":[]})
        elif path == "/api/desk/notes":
            r.fulfill(json=[])
        elif path == "/api/timeline":
            r.fulfill(json={"items":[]})
        elif path.startswith("/api/"):
            r.fulfill(json={})
        elif path.startswith("/static/") and path.endswith((".js",".css")) and (ROOT / path[1:]).is_file():
            r.fulfill(content_type="application/javascript" if path.endswith(".js") else "text/css", body=(ROOT / path[1:]).read_bytes())
        elif path.endswith(".js"):
            r.fulfill(content_type="application/javascript",body="")
        else:
            r.fulfill(status=404, body="")

    with playwright.sync_playwright() as p:
        b = p.chromium.launch(headless=True,args=["--disable-dev-shm-usage"])
        ctx = b.new_context(viewport={"width":390,"height":844},is_mobile=True,has_touch=True,service_workers="block")
        ctx.route("**/*",route)
        page = ctx.new_page()
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.goto("http://desktop.test/")
        page.locator("#widgetSizeEntry").click()
        page.locator('[data-k="meet"] .size-w').select_option("2")
        page.locator('[data-k="meet"] .size-h').select_option("3")
        page.locator('[data-k="cal"] .size-w').select_option("3")
        page.locator('[data-k="cal"] .size-h').select_option("2")
        page.locator('.ib-sheet [data-x="save"]').click()
        page.locator(".ib-sheet").wait_for(state="detached")
        assert saved["desk"]["sizes"]["meet"]=={"w":2,"h":3}
        assert saved["desk"]["sizes"]["cal"]=={"w":3,"h":2}
        assert page.evaluate("homeWidgets.get('w:meet').w === 2 && homeWidgets.get('w:meet').h === 3")
        assert page.evaluate("document.querySelector('[data-widget=\"w:meet\"] .wgt').dataset.gridWidth === '2'")
        page.reload()
        page.locator("#widgetSizeEntry").click()
        assert page.locator('[data-k="meet"] .size-w').input_value()=="2"
        assert page.locator('[data-k="meet"] .size-h').input_value()=="3"
        page.locator('[data-k="meet"] .size-w').select_option("4")
        fail[0]=True
        page.locator('.ib-sheet [data-x="save"]').click()
        page.wait_for_function("document.querySelector('.desk-save-status').textContent.includes('保存失败')")
        assert page.locator(".ib-sheet").is_visible()
        assert saved["desk"]["sizes"]["meet"]["w"]==2
        assert page.evaluate("homeWidgets.get('w:meet').w === 2")
        page.locator('.ib-sheet [data-x="cancel"]').click()
        # Stationary long press enters resize mode, without moving the widget.
        page.wait_for_timeout(500)
        page.evaluate("setCurrentPage(Math.floor(currentPlacement()['w:meet']/pageCapacity), false)")
        page.wait_for_timeout(300)
        widget = page.locator('[data-widget="w:meet"]')
        rect = widget.bounding_box()
        x, y = rect["x"]+rect["width"]/2, rect["y"]+rect["height"]/2
        page.mouse.move(x,y)
        page.mouse.down()
        page.wait_for_timeout(550)
        page.mouse.up()
        handle = widget.locator('.widget-resize-handle')
        handle.wait_for(state="visible")
        rect = handle.bounding_box()
        x,y=rect["x"]+rect["width"]/2,rect["y"]+rect["height"]/2
        pitch=widget.bounding_box()["width"]/2
        page.mouse.move(x,y)
        page.mouse.down()
        page.mouse.move(x+pitch,y,steps=8)
        assert page.locator('.widget-resize-preview').inner_text()=="3 × 3"
        page.mouse.up()
        page.wait_for_function("homeWidgets.get('w:meet').w === 3")
        assert saved["desk"]["sizes"]["meet"]=={"w":3,"h":3}
        assert not page.locator('.widget-resize-preview').count()
        # Save 1×1 and verify the real compact view, then drag it wider.
        page.locator("#widgetSizeEntry").click()
        for key in ("meet","cal","notes"):
            page.locator(f'[data-k="{key}"] .size-w').select_option("1")
            page.locator(f'[data-k="{key}"] .size-h').select_option("1")
        page.locator('.ib-sheet [data-x="save"]').click()
        page.locator(".ib-sheet").wait_for(state="detached")
        for key in ("meet","cal","notes"):
            assert saved["desk"]["sizes"][key]=={"w":1,"h":1}
            assert page.evaluate("(key)=>homeWidgets.get('w:'+key).w===1 && homeWidgets.get('w:'+key).h===1",key)
            mini=page.locator(f'[data-widget="w:{key}"] .widget-mini')
            assert mini.evaluate("(el)=>getComputedStyle(el).display")== "flex"
        page.reload()
        page.wait_for_function("homeWidgets.get('w:meet')?.w === 1")
        page.evaluate("setCurrentPage(Math.floor(currentPlacement()['w:meet']/pageCapacity), false)")
        page.wait_for_timeout(300)
        widget=page.locator('[data-widget="w:meet"]')
        rect=widget.bounding_box()
        x,y=rect["x"]+rect["width"]/2,rect["y"]+rect["height"]/2
        session=ctx.new_cdp_session(page)
        session.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[{"x":x,"y":y}]})
        page.wait_for_timeout(550)
        session.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
        handle=widget.locator('.widget-resize-handle')
        handle.wait_for(state="visible")
        rect=handle.bounding_box()
        x,y=rect["x"]+rect["width"]/2,rect["y"]+rect["height"]/2
        pitch=widget.bounding_box()["width"]
        session.send("Input.dispatchTouchEvent",{"type":"touchStart","touchPoints":[{"x":x,"y":y}]})
        session.send("Input.dispatchTouchEvent",{"type":"touchMove","touchPoints":[{"x":x+pitch,"y":y}]})
        assert page.locator('.widget-resize-preview').inner_text()=="2 × 1"
        session.send("Input.dispatchTouchEvent",{"type":"touchEnd","touchPoints":[]})
        page.wait_for_function("homeWidgets.get('w:meet').w===2")
        assert saved["desk"]["sizes"]["meet"]=={"w":2,"h":1}
        assert not errors, errors
        b.close()
