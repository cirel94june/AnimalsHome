"""Read visible Xiaohongshu pages through an already-authorized browser.

This is an isolated reader, not a login service. The caller must own the
page, verify the confirmed account, isolate browser networking and serialize
access. No cookies, signing code, login automation or public routes here.
"""
import asyncio
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

ORIGIN = "https://www.xiaohongshu.com"
REDNOTE_ORIGIN = "https://www.rednote.com"
ALLOWED_ORIGINS = {ORIGIN, REDNOTE_ORIGIN}
NOTE_ID = re.compile(r"[0-9a-f]{24}")
TOKEN = re.compile(r"[A-Za-z0-9_+=/-]{1,512}")
NOTE_PATH = re.compile(r"/(?:explore|search_result|discovery/item|(?:zh|en)/discovery/item)/([0-9a-f]{24})")
LIST_PATHS = {"/explore", "/search_result"}
MAX_NOTES = 20

# Restrict extraction to visible note cards and detail containers. Never use
# the whole page body, embedded state, hidden elements or unrelated dialogs.
SNAPSHOT = """() => {
    const visible = el => {
        if (!el || !el.getClientRects().length) return false;
        for (let p = el; p; p = p.parentElement) {
            const s = getComputedStyle(p);
            if (s.visibility === 'hidden' || s.display === 'none' || s.opacity === '0') return false;
        }
        return true;
    };
    const first = (root, selector) => Array.from(root.querySelectorAll(selector)).find(visible);
    const text = (el, max) => el && visible(el) ? (el.innerText || '').trim().slice(0, max) : '';
    const challenge = first(document, '.captcha-container, .verify-container, .security-verification, [id="captcha"]');
    const login = first(document, '.login-container, .login-modal, .xhs-overseas-login-host');
    const cards = [];
    for (const card of Array.from(document.querySelectorAll('section.note-item, .note-item')).slice(0, 100)) {
        if (!visible(card)) continue;
        const link = Array.from(card.querySelectorAll('a[href]')).find(el => {
            if (!visible(el)) return false;
            try {
                const u = new URL(el.getAttribute('href'), location.href);
                return u.origin === location.origin && /^\\/(explore|search_result|discovery\\/item|(zh|en)\\/discovery\\/item)\\/[0-9a-f]{24}$/.test(u.pathname);
            } catch (_) { return false; }
        });
        if (!link) continue;
        cards.push({href: link.getAttribute('href'), title: text(first(card, '.title, .note-title'), 300),
            author: text(first(card, '.author .name, .author-name, .name'), 120)});
        if (cards.length >= 40) break;
    }
    const detail = first(document, '#noteContainer, .note-detail-mask, .note-detail');
    const title = detail ? first(detail, '#detail-title, .note-title, .title') : null;
    const desc = detail ? first(detail, '#detail-desc, .note-desc, .desc') : null;
    const author = detail ? first(detail, '.author .name, .author-name') : null;
    const empty = first(document, '.empty-result, .search-empty, .no-result');
    return {challenge: !!challenge, login: !!login,
        cards, empty: text(empty, 120), detail: detail ? {
            title: text(title, 300), desc: text(desc, 12000), author: text(author, 120)
        } : null};
}"""


class ReadUnavailable(RuntimeError):
    """Fixed diagnostic only; never includes external response bodies."""


def _url(value, origin=ORIGIN):
    if origin not in ALLOWED_ORIGINS:
        raise ReadUnavailable("invalid_origin")
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 for c in value) or "\\" in value:
        raise ReadUnavailable("invalid_page")
    try:
        p = urlsplit(urljoin(origin, value))
    except ValueError:
        raise ReadUnavailable("invalid_page") from None
    if p.scheme != "https" or p.netloc != urlsplit(origin).netloc or p.fragment:
        raise ReadUnavailable("invalid_page")
    return p


def _note_link(href, origin=ORIGIN):
    p = _url(href, origin)
    match = NOTE_PATH.fullmatch(p.path)
    if not match:
        raise ReadUnavailable("invalid_note")
    token = parse_qs(p.query).get("xsec_token", [])
    if len(token) > 1 or (token and not TOKEN.fullmatch(token[0])):
        raise ReadUnavailable("invalid_note")
    source = parse_qs(p.query).get("xsec_source", [])
    if len(source) > 1 or (source and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", source[0])):
        raise ReadUnavailable("invalid_note")
    # Retain the observed detail path, and only the site's note parameters.
    query = {}
    if token:
        query["xsec_token"] = token[0]
    if source:
        query["xsec_source"] = source[0]
    return match.group(1), token[0] if token else "", p.path, query


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def _guard(snapshot):
    if not isinstance(snapshot, dict):
        raise ReadUnavailable("page_unavailable")
    if snapshot.get("challenge"):
        raise ReadUnavailable("verification_required")
    if snapshot.get("login"):
        raise ReadUnavailable("login_required")


def listing(snapshot, *, links=None, origin=ORIGIN):
    _guard(snapshot)
    cards = snapshot.get("cards")
    if not isinstance(cards, list):
        raise ReadUnavailable("listing_unavailable")
    notes = []
    seen = set()
    for card in cards[:40]:
        if not isinstance(card, dict):
            continue
        try:
            note_id, token, path, query = _note_link(card.get("href"), origin)
        except ReadUnavailable:
            continue
        title = _text(card.get("title"), 300)
        if not title or note_id in seen:
            continue
        seen.add(note_id)
        if links is not None:
            links[note_id] = (path, query)
        notes.append({"id": note_id, "title": title,
                      "author": _text(card.get("author"), 120), "xsec_token": token})
        if len(notes) == MAX_NOTES:
            break
    if not notes and not (not cards and re.fullmatch(r"(暂无搜索结果|没有找到相关笔记|未找到相关结果|暂无相关笔记)[。！!]?", _text(snapshot.get("empty"), 120))):
        raise ReadUnavailable("listing_unavailable")
    return {"success": True, "feeds": notes}


def detail(snapshot, note_id):
    _guard(snapshot)
    data = snapshot.get("detail")
    if not isinstance(data, dict):
        raise ReadUnavailable("detail_unavailable")
    desc = _text(data.get("desc"), 12000)
    if not desc:
        # Image-only notes require a future explicitly authorized image reader.
        raise ReadUnavailable("detail_unavailable")
    return {"success": True, "data": {"note": {
        "note_id": note_id, "title": _text(data.get("title"), 300),
        "desc": desc, "user": {"nickname": _text(data.get("author"), 120)}
    }, "comments": {"list": []}}}


class PageReader:
    """One bounded read using only fixed destinations or links from its listing.

    Authentication and OS-level sandboxing are prerequisites, not implemented
    by this class. Instantiate once per confirmed browser session; discard on
    logout, account change or profile change. It never clicks or submits forms.
    """
    def __init__(self, page, *, origin=ORIGIN):
        if origin not in ALLOWED_ORIGINS:
            raise ReadUnavailable("invalid_origin")
        self.origin = origin
        self.page = page
        self._notes = {}
        self._lock = asyncio.Lock()

    async def _read(self, url, expected_path, extractor):
        try:
            async with asyncio.timeout(25):
                response = await self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
                if response is not None and response.status in (401,403,429):
                    raise ReadUnavailable("verification_required")
                if response is None or response.status >= 400:
                    raise ReadUnavailable("page_unavailable")
                # Allow a bounded amount of time for normal client rendering.
                for attempt in range(8):
                    final = _url(self.page.url, self.origin)
                    if final.path == '/login':
                        raise ReadUnavailable("login_required")
                    if final.path != expected_path:
                        raise ReadUnavailable("unexpected_navigation")
                    snapshot = await self.page.evaluate(SNAPSHOT)
                    if _url(self.page.url, self.origin).path != expected_path:
                        raise ReadUnavailable("unexpected_navigation")
                    try:
                        return extractor(snapshot)
                    except ReadUnavailable as exc:
                        if str(exc) not in {"listing_unavailable", "detail_unavailable"} or attempt == 7:
                            raise
                        await asyncio.sleep(0.5)
        except ReadUnavailable:
            raise
        except Exception:
            raise ReadUnavailable("page_unavailable") from None

    async def read(self, operation, *, keyword="", note_id=""):
        async with self._lock:
            if operation in {"list-feeds", "search"}:
                self._notes = {}
                # RedNote's public Chinese home is /zh. Its former /explore
                # entry redirects to /, which our strict path guard rejects.
                # Keep origin/detail/verification checks unchanged.
                if operation == "list-feeds":
                    path = "/zh" if self.origin == REDNOTE_ORIGIN else "/explore"
                else:
                    path = "/search_result"
                if operation == "search":
                    if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 40 or any(ord(c) < 32 for c in keyword):
                        raise ReadUnavailable("invalid_keyword")
                query = "?" + urlencode({"keyword": keyword}) if operation == "search" else ""
                links = {}
                result = await self._read(self.origin + path + query, path, lambda value: listing(value, links=links, origin=self.origin))
                self._notes = links
                return result
            if operation != "get-feed-detail" or not isinstance(note_id, str) or not NOTE_ID.fullmatch(note_id) or note_id not in self._notes:
                raise ReadUnavailable("invalid_operation_or_note")
            path, params = self._notes[note_id]
            query = "?" + urlencode(params) if params else ""
            try:
                return await self._read(self.origin + path + query, path, lambda value: detail(value, note_id))
            except ReadUnavailable:
                self._notes = {}
                raise
