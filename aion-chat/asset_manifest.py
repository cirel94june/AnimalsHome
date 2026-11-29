"""Versioned client asset manifest shared by every connection route."""

from __future__ import annotations

import hashlib
import json
import mimetypes
from threading import Lock

from config import BASE_DIR, PUBLIC_DIR


_LOCK = Lock()
_CACHED_SIGNATURE: tuple[tuple[str, int, int], ...] | None = None
_CACHED_MANIFEST: dict | None = None
_BILLIARDS_ENABLED = False


def enable_billiards_assets():
    """Advertise optional assets only after their HTTP routes were installed."""
    global _BILLIARDS_ENABLED
    _BILLIARDS_ENABLED = True

_DOCUMENT_ROUTES = {
    "/browsing-room": "browsing-room.html",
    "/": "home.html",
    "/chat": "chat.html",
    "/settings": "settings.html",
    "/tts-test": "tts-test.html",
    "/capabilities": "capabilities.html",
    "/toys": "whisper.html",
    "/whisper": "whisper.html",
    "/toys/sosexy": "toy-sosexy.html",
    "/toys/svakom": "toy-svakom.html",
    "/toys/ankni": "toy-ankni.html",
    "/worldbook": "worldbook.html",
    "/memory": "memory.html",
    "/user-profile": "user-profile.html",
    "/memory-compression": "memory-compression.html",
    "/schedule": "schedule.html",
    "/camera": "camera.html",
    "/monitor-logs": "monitor-logs.html",
    "/app-supervision": "app-supervision.html",
    "/location": "location.html",
    "/heart-whispers": "heart-whispers.html",
    "/moments": "moments.html",
    "/diary": "diary.html",
    "/activity-logs": "activity-logs.html",
    "/family-dynamics": "family-dynamics.html",
    "/reading": "reading.html",
    "/theater": "theater.html",
    "/date-theater": "date_theater.html",
    "/ghost-forest": "ghost-forest.html",
    "/gift": "gift.html",
    "/fund": "fund.html",
    "/wallpaper": "wallpaper.html",
    "/playground/explore": "playground.html",
    "/repair": "repair.html",
    "/family-studio": "family-studio.html",
    "/chatroom": "chatroom.html",
    "/english-corner": "english-corner.html",
    "/doudizhu": "doudizhu.html",
    "/seeky": "seeky.html",
    "/wishes": "wishes.html",
    "/xhs-lite": "xhs-lite.html",
    "/xhs-lite-logs": "xhs-lite-logs.html",
    "/health": "health.html",
    "/hug": "hug.html",
    "/pet": "pet.html",
    "/travel": "travel.html",
    "/usage": "usage.html",
    "/mcp-tools": "mcp-tools.html",
    "/ai-cards": "ib/cards.html",
    "/skin": "ib/workbench.html",
    "/wallets": "wallets.html",
}


def _iter_client_assets():
    static_dir = BASE_DIR / "static"
    lounge = BASE_DIR / "entertainment" / "lobby.html"
    lounge = lounge if lounge.is_file() else static_dir / "playground.html"
    if lounge.is_file():
        yield "/playground", lounge, "document"
    pool = BASE_DIR / "billiards" / "static"
    if _BILLIARDS_ENABLED and (pool / "index.html").is_file():
        yield "/billiards", pool / "index.html", "document"
    from autonomy_state import seeky_pet_enabled
    for route, filename in _DOCUMENT_ROUTES.items():
        # A retired page redirects to home; its original HTML cannot be verified.
        if route == "/seeky" and not seeky_pet_enabled():
            continue
        path = static_dir / filename
        if path.is_file():
            yield route, path, "document"
    for path in static_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in {".js", ".css", ".json"}:
            yield "/static/" + path.relative_to(static_dir).as_posix(), path, "frontend"
        elif path.is_file() and path.suffix.lower() == ".svg" and path.parent == static_dir / "ib" / "icons":
            # Desktop line icons are application-owned, not user uploads.
            yield "/static/" + path.relative_to(static_dir).as_posix(), path, "visual"

    for directory, prefix in ((BASE_DIR / "entertainment", "/entertainment-assets/"),
                              (pool, "/billiards-assets/")):
        if directory == pool and not _BILLIARDS_ENABLED:
            continue
        for path in directory.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(directory)
            if "tests" in relative.parts or path.suffix.lower() in {".html", ".htm"}:
                continue
            category = "frontend" if path.suffix.lower() in {".js", ".css", ".json"} else "visual"
            yield prefix + relative.as_posix(), path, category

    # Wallpaper videos and user-authored HTML story pages remain excluded.
    # App-owned navigable documents above are versioned explicitly by route.
    for path in PUBLIC_DIR.rglob("*"):
        if not path.is_file() or path.suffix.lower() in {".html", ".htm"}:
            continue
        relative = path.relative_to(PUBLIC_DIR).as_posix()
        if relative.startswith("wallpaper/"):
            continue
        # 服务器上换过的图：清单按实际返回的那份算，App 缓存才不会留着原作者的图
        from public_overrides import override_for
        yield "/public/" + relative, override_for(relative) or path, "visual"


def _signature(items) -> tuple[tuple[str, int, int], ...]:
    return tuple(
        (url_path, stat.st_size, stat.st_mtime_ns)
        for url_path, file_path, _category in items
        for stat in (file_path.stat(),)
    )


def get_client_asset_manifest() -> dict:
    """Return a stable, content-addressed manifest without rehashing unchanged files."""
    global _CACHED_SIGNATURE, _CACHED_MANIFEST

    items = sorted(_iter_client_assets(), key=lambda item: item[0])
    signature = _signature(items)
    with _LOCK:
        if signature == _CACHED_SIGNATURE and _CACHED_MANIFEST is not None:
            return _CACHED_MANIFEST

        files = {}
        version_seed = []
        for url_path, file_path, category in items:
            content = file_path.read_bytes()
            if category == "document":
                # 页面返回前会被插入皮肤脚本（skin.SkinInjectMiddleware），哈希按实际返回内容计算
                from skin import inject_html
                content = inject_html(content)
            digest = hashlib.sha256(content).hexdigest()
            size = len(content)
            files[url_path] = {
                "sha256": digest,
                "size": size,
                "content_type": mimetypes.guess_type(file_path.name)[0]
                or "application/octet-stream",
                "category": category,
            }
            version_seed.append(f"{url_path}:{digest}:{size}")

        version = hashlib.sha256(
            json.dumps(version_seed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:20]
        _CACHED_SIGNATURE = signature
        _CACHED_MANIFEST = {
            "schema": 2,
            "version": version,
            "files": files,
        }
        return _CACHED_MANIFEST
