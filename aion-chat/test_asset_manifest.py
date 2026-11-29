import hashlib

from asset_manifest import get_client_asset_manifest
from config import BASE_DIR, PUBLIC_DIR


def test_client_asset_manifest_is_content_addressed():
    manifest = get_client_asset_manifest()
    assert manifest["schema"] == 2
    assert len(manifest["version"]) == 20
    assert "/static/chat.js" in manifest["files"]
    assert "/public/AIIcon.png" in manifest["files"]

    chat_js = BASE_DIR / "static" / "chat.js"
    expected = hashlib.sha256(chat_js.read_bytes()).hexdigest()
    assert manifest["files"]["/static/chat.js"]["sha256"] == expected


def test_client_asset_manifest_excludes_large_user_content_but_includes_app_documents():
    manifest = get_client_asset_manifest()
    paths = set(manifest["files"])
    assert not any(path.startswith("/public/wallpaper/") for path in paths)
    assert "/" in paths
    assert "/memory" in paths
    assert "/app-supervision" in paths
    assert "/moments" in paths
    assert all((PUBLIC_DIR / path.removeprefix("/public/")).is_file()
               for path in paths if path.startswith("/public/"))


def test_english_corner_document_route_is_content_addressed():
    manifest = get_client_asset_manifest()
    entry = manifest["files"]["/english-corner"]
    document = BASE_DIR / "static" / "english-corner.html"

    assert entry["category"] == "document"
    assert entry["content_type"] == "text/html"
    # 页面返回前会插入皮肤脚本，哈希按实际返回内容计算
    from skin import inject_html
    assert entry["sha256"] == hashlib.sha256(inject_html(document.read_bytes())).hexdigest()


def test_nested_markdown_vendor_is_in_the_verified_frontend_cache():
    manifest = get_client_asset_manifest()
    asset_path = "/static/vendor/markdown-it-15.0.1.min.js"
    entry = manifest["files"][asset_path]
    assert entry["category"] == "frontend"
    assert entry["sha256"] == hashlib.sha256(
        (BASE_DIR / asset_path.lstrip("/")).read_bytes()
    ).hexdigest()


def test_desktop_line_icons_are_verified_and_distinct():
    import re
    import xml.etree.ElementTree as ET
    root = BASE_DIR / "static"
    home = (root / "home.html").read_text()
    css = (root / "ib/ib-skin.css").read_text()
    apps = re.findall(r"\{ id: '([^']+)',\s*name:", home.split("const FOLDERS")[0].split("const APPS = [")[1])
    files = get_client_asset_manifest()["files"]
    seen = set()
    seen_hashes = set()
    for app in apps:
        if app == "lounge-friends":
            continue  # Two explicit destination variants in the existing CSS.
        desktop = re.findall(r'\.app-icon\[data-app-id="'+re.escape(app)+r'"\] \.icon-img img \{ content: url\("(/static/ib/icons/[^"]+)"\); \}', css)
        mini = re.findall(r'\.mini-icon\[data-app-id="'+re.escape(app)+r'"\] img \{ content: url\("(/static/ib/icons/[^"]+)"\); \}', css)
        assert len(desktop) == 1 and desktop == mini, app
        url = desktop[0]
        assert url not in seen
        seen.add(url)
        entry = files[url]
        path = BASE_DIR / url.lstrip("/")
        assert entry["category"] == "visual" and entry["content_type"] == "image/svg+xml"
        assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert entry["sha256"] not in seen_hashes, app
        seen_hashes.add(entry["sha256"])
        ET.parse(path)


def test_retired_seeky_redirect_is_not_in_essential_asset_manifest(monkeypatch):
    import autonomy_state
    monkeypatch.setattr(autonomy_state, "seeky_pet_enabled", lambda: False)
    assert "/seeky" not in get_client_asset_manifest()["files"]
    monkeypatch.setattr(autonomy_state, "seeky_pet_enabled", lambda: True)
    assert "/seeky" in get_client_asset_manifest()["files"]
    monkeypatch.setattr(autonomy_state, "seeky_pet_enabled", lambda: False)
    assert "/seeky" not in get_client_asset_manifest()["files"]
