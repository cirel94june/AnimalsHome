"""Optional Chromium regression. Uses synthetic layout API, never production data."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).parent
HOME = ROOT / "static" / "home.html"


def test_desktop_folder_drag_browser():
    saved = {"version": 2, "positions": {
        "folder-play": 0, "folder-home": 1, "folder-life": 2,
        "folder-switches": 3, "folder-later": 4, "family-studio": 5, "__rows": 4,
    }}
    requests = []
    reject_next = [False]
    errors = []

    def route(r):
        path = urlsplit(r.request.url).path
        if path == "/api/home/layout":
            if r.request.method == "PUT":
                data = r.request.post_data_json
                requests.append(data)
                if reject_next[0]:
                    reject_next[0] = False
                    r.fulfill(status=500, json={"error": "test failure"})
                    return
                if data.get("folder_revision", 0) != saved.get("folder_revision", 0):
                    r.fulfill(status=409, json={"error": "conflict"})
                    return
                saved["positions"] = data["positions"]
                if "folders" in data:
                    if data["folders"] != saved.get("folders"):
                        saved["folder_revision"] = saved.get("folder_revision", 0) + 1
                    saved["folders"] = data["folders"]
                r.fulfill(json={"ok": True, "layout": saved})
            else:
                r.fulfill(json=saved)
        elif path == "/":
            r.fulfill(content_type="text/html; charset=utf-8", body=HOME.read_bytes())
        elif path == "/static/home-grid.js":
            r.fulfill(content_type="application/javascript", body=(ROOT / path[1:]).read_bytes())
        elif path == "/api/actors":
            r.fulfill(json={"actors": []})
        elif path == "/api/timeline":
            r.fulfill(json={"items": []})
        elif path.startswith("/api/"):
            r.fulfill(json={})
        elif path.endswith(".js"):
            r.fulfill(content_type="application/javascript", body="")
        else:
            r.fulfill(status=404, body="")

    def center(locator):
        box = locator.bounding_box()
        assert box, "target must be visible"
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    def press(page, locator):
        page.mouse.move(*center(locator))
        page.mouse.down()
        page.wait_for_timeout(520)

    def desktop_icon(page, app_id):
        return page.locator(f'#appPages .app-icon[data-app-id="{app_id}"]')

    def show(page, app_id):
        page.evaluate("(id) => setCurrentPage(Math.floor(appLayout[id] / pageCapacity), false)", app_id)
        page.wait_for_timeout(80)
        return desktop_icon(page, app_id)

    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True,
                                  has_touch=True, service_workers="block")
        ctx.route("**/*", route)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto("http://desktop.test/")
        page.wait_for_function("document.querySelector('#appPages .folder-icon')")
        show(page, "folder-home").click()
        album = page.locator('#folderGrid .app-icon[data-app-id="album"]')
        album.wait_for()
        # CDP touch gesture: long press, move to out-zone, release.
        session = ctx.new_cdp_session(page)
        x, y = center(album)
        session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x":x,"y":y}]})
        page.wait_for_timeout(550)
        target = page.locator("#folderOutTarget")
        target.wait_for(state="visible")
        x, y = center(target)
        session.send("Input.dispatchTouchEvent", {"type":"touchMove","touchPoints":[{"x":x,"y":y}]})
        session.send("Input.dispatchTouchEvent", {"type":"touchEnd","touchPoints":[]})
        page.wait_for_function("!folderSaving && getGridAppIds().includes('album') && customFolders !== null")
        assert not any("album" in f["apps"] for f in saved["folders"])
        assert page.locator("#folderOverlay").is_hidden()

        # Put it back using actual pointer movement and the folder hit target.
        album = show(page, "album")
        assert page.evaluate("Math.floor(appLayout.album/pageCapacity) === Math.floor(appLayout['folder-home']/pageCapacity)")
        press(page, album)
        target = desktop_icon(page, "folder-home")
        page.mouse.move(*center(target), steps=5)
        assert target.evaluate("(el) => el.classList.contains('drop-ready')")
        page.mouse.up()
        page.wait_for_function("!folderSaving && !getGridAppIds().includes('album')")
        assert any(f["id"]=="folder-home" and "album" in f["apps"] for f in saved["folders"])

        # Cancel a drag: no writes, no navigation or lost icon.
        page.wait_for_timeout(420)
        show(page, "folder-home").click()
        album = page.locator('#folderGrid .app-icon[data-app-id="album"]')
        before = len(requests)
        x, y = center(album)
        session.send("Input.dispatchTouchEvent", {"type":"touchStart","touchPoints":[{"x":x,"y":y}]})
        page.wait_for_timeout(550)
        session.send("Input.dispatchTouchEvent", {"type":"touchCancel","touchPoints":[]})
        page.wait_for_function("folderIconDrag === null")
        assert len(requests) == before and album.is_visible()
        assert page.locator("#folderOutTarget").is_hidden()

        # A failed server response must leave the icon in the original drawer.
        page.wait_for_timeout(420)
        press(page, album)
        page.mouse.move(*center(page.locator("#folderOutTarget")), steps=4)
        reject_next[0] = True
        page.mouse.up()
        page.wait_for_function("!folderSaving && folderIconDrag === null")
        assert any("album" in f["apps"] for f in saved["folders"])
        assert page.locator('#folderGrid .app-icon[data-app-id="album"]').is_visible()

        # A separate browser context reads the same committed drawer state.
        other = browser.new_context(viewport={"width": 430, "height": 920}, service_workers="block")
        other.route("**/*", route)
        second = other.new_page()
        second.goto("http://desktop.test/")
        second.wait_for_function("folderRevision === 2")
        assert second.evaluate("activeFolders().find(f=>f.id==='folder-home').apps.includes('album')")
        # Cancel and save the folder editor; actual DOM controls, not mocked handlers.
        page.wait_for_timeout(420)
        page.locator('#folderOverlay .home-layout-edit').click()
        page.locator('#folderEditorList input').nth(1).fill('生活')
        page.locator('#folderCancel').click()
        assert saved["folders"][1]["name"] == "家里的事"
        page.locator('#screen .home-edit-actions .home-layout-edit:first-child').click()
        page.locator('#folderEditorList input').nth(1).fill('生活')
        page.locator('#folderAdd').click()
        page.locator('#folderEditorList input').last.fill('收藏')
        page.locator('#folderAppList select[aria-label="相册放在哪里"]').select_option(label="收藏")
        page.locator('#folderSave').click()
        page.wait_for_function("!editingFolders && folderRevision === 3")
        assert saved["folders"][1]["name"] == "生活"
        assert saved["folders"][-1]["name"] == "收藏"
        assert saved["folders"][-1]["apps"] == ["album"]
        # Dissolve all drawers, then reload: all apps remain available.
        page.locator('#screen .home-edit-actions .home-layout-edit:first-child').click()
        while page.locator('#folderEditorList button').count():
            page.locator('#folderEditorList button').first.click()
        page.locator('#folderSave').click()
        page.wait_for_function("!editingFolders && folderRevision === 4")
        assert saved["folders"] == []
        page.reload()
        page.wait_for_function("customFolders !== null && customFolders.length === 0")
        assert page.evaluate("getGridAppIds().length === APPS.filter(a => !a.dock).length")
        # Changing a widget's dimensions must reflow the mixed grid without overlaps.
        page.evaluate("""() => {
          const node=document.createElement('div'); node.className='wgt';
          window.HomeGrid.setWidgets([{key:'test', w:2,h:2,node,material:'glass'}]);
          window.HomeGrid.setWidgets([{key:'test', w:4,h:4,node,material:'glass'}]);
        }""")
        page.wait_for_function("document.querySelector('[data-widget=\"w:test\"] .wgt')?.dataset.gridWidth === '4'")
        assert page.evaluate("""() => {
          const occupied=new Set(), rows=getRowsPerPage(), placed=currentPlacement();
          for (const item of gridItems(placed)) {
            if (!Number.isInteger(placed[item.id])) return false;
            const at=HomeGridSolver.split(placed[item.id],PAGE_COLUMNS,rows);
            if (at.row+item.h>rows || at.col+item.w>PAGE_COLUMNS) return false;
            for(let r=0;r<item.h;r++) for(let c=0;c<item.w;c++){
              const cell=at.page*rows*PAGE_COLUMNS+(at.row+r)*PAGE_COLUMNS+at.col+c;
              if(occupied.has(cell))return false; occupied.add(cell);
            }
          } return true;
        }""")
        assert not errors, errors
        other.close()
        ctx.close()
        browser.close()
