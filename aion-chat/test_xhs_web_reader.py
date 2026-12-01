"""Offline fixtures; no real account, site requests, or model calls."""
import unittest
from unittest.mock import AsyncMock, patch
from xhs_web_reader import PageReader, ReadUnavailable, listing, detail, ORIGIN

NOTE = "0123456789abcdef01234567"
OTHER = "abcdef0123456789abcdef01"


def card(note=NOTE, **values):
    return {"href": "/explore/" + note, "title": "一篇测试笔记", "author": "测试作者", **values}


def snap(**values):
    return {"cards": [card()], "detail": None, "login": False,
            "challenge": False, "empty": "", **values}


class ExtractionTests(unittest.TestCase):
    def test_listing_deduplicates_and_limits(self):
        items = [card(), card(title="duplicate")] + [card(f"{i:024x}") for i in range(30)]
        result = listing(snap(cards=items))
        self.assertEqual(len(result["feeds"]), 20)
        self.assertEqual(result["feeds"][0]["id"], NOTE)
        self.assertEqual(result["feeds"][0]["title"], "一篇测试笔记")

    def test_challenge_and_login_override_visible_notes(self):
        for state, error in [("challenge", "verification_required"), ("login", "login_required")]:
            with self.subTest(state=state):
                with self.assertRaisesRegex(ReadUnavailable, error):
                    listing(snap(**{state: True}))

    def test_unknown_blank_is_not_empty_success(self):
        with self.assertRaisesRegex(ReadUnavailable, "listing_unavailable"):
            listing(snap(cards=[]))
        self.assertEqual(listing(snap(cards=[], empty="没有找到相关笔记"))["feeds"], [])

    def test_bad_card_is_not_empty_success(self):
        with self.assertRaises(ReadUnavailable):
            listing(snap(cards=[None, card(title="")], empty="暂无搜索结果"))

    def test_untrusted_note_destinations(self):
        for href in ["https://example.com/explore/"+NOTE,
                     "//www.xiaohongshu.com.evil/explore/"+NOTE,
                     "http://www.xiaohongshu.com/explore/"+NOTE,
                     "/explore/"+NOTE+"?xsec_token=a&xsec_token=b",
                     "/explore/"+NOTE+"#fragment",
                     "/user/profile/"+NOTE]:
            with self.subTest(href=href), self.assertRaises(ReadUnavailable):
                listing(snap(cards=[card(href=href)]))

    def test_note_link_token_preserved(self):
        result = listing(snap(cards=[card(href="/explore/"+NOTE+"?xsec_token=abc%2Bdef%3D")]))
        self.assertEqual(result["feeds"][0]["xsec_token"], "abc+def=")

    def test_detail_only_returns_readable_text(self):
        result = detail(snap(detail={"title":"测试", "desc":"真实的测试正文", "author":"作者", "raw":"secret"}), NOTE)
        self.assertEqual(result["data"]["note"]["desc"], "真实的测试正文")
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["data"]["comments"]["list"], [])

    def test_no_text_or_login_never_counts_as_read(self):
        for value in [snap(detail={"title":"仅标题","desc":""}),
                      snap(detail={"desc":"test"}, login=True),
                      snap(detail={"desc":"test"}, challenge=True)]:
            with self.assertRaises(ReadUnavailable):
                detail(value, NOTE)


class Response:
    status = 200


class FakePage:
    def __init__(self, value):
        self.value = value
        self.url = ORIGIN
        self.goto = AsyncMock(side_effect=self.navigate)
        self.evaluate = AsyncMock(side_effect=lambda _: self.value)

    async def navigate(self, url, **kwargs):
        self.url = url
        return Response()


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_discovered_note_can_be_opened(self):
        page = FakePage(snap())
        reader = PageReader(page)
        with self.assertRaises(ReadUnavailable):
            await reader.read("get-feed-detail", note_id=NOTE)
        await reader.read("list-feeds")
        with self.assertRaises(ReadUnavailable):
            await reader.read("get-feed-detail", note_id=OTHER)
        page.value = snap(detail={"title":"笔记","desc":"正文"})
        result = await reader.read("get-feed-detail", note_id=NOTE)
        self.assertEqual(result["data"]["note"]["note_id"], NOTE)
        self.assertEqual(page.goto.await_count, 2)

    async def test_keyword_is_encoded_not_interpreted_as_url(self):
        page = FakePage(snap())
        reader = PageReader(page)
        await reader.read("search", keyword="猫&x=1")
        self.assertEqual(page.url, ORIGIN+"/search_result?keyword=%E7%8C%AB%26x%3D1")

    async def test_redirect_is_rejected(self):
        page = FakePage(snap())
        async def redirect(*args, **kwargs):
            page.url = "https://example.com/explore"
            return Response()
        page.goto.side_effect = redirect
        with self.assertRaises(ReadUnavailable):
            await PageReader(page).read("list-feeds")
        page.evaluate.assert_not_awaited()

    async def test_new_listing_revokes_old_note_set(self):
        page = FakePage(snap())
        reader = PageReader(page)
        await reader.read("list-feeds")
        page.value = snap(challenge=True)
        with self.assertRaises(ReadUnavailable):
            await reader.read("list-feeds")
        with self.assertRaises(ReadUnavailable):
            await reader.read("get-feed-detail", note_id=NOTE)

    async def test_transport_failure_has_no_raw_message(self):
        page = FakePage(snap())
        page.goto.side_effect = RuntimeError("private-example")
        with self.assertRaisesRegex(ReadUnavailable, "^page_unavailable$"):
            await PageReader(page).read("list-feeds")

    async def test_no_write_operations(self):
        page = FakePage(snap())
        with self.assertRaises(ReadUnavailable):
            await PageReader(page).read("post-comment")
        page.goto.assert_not_awaited()

    async def test_preserves_discovered_path_and_query(self):
        page = FakePage(snap(cards=[card(href="/search_result/"+NOTE+"?xsec_token=abc%2Bdef%3D&xsec_source=pc_search&tracking=ignore")]))
        reader = PageReader(page)
        await reader.read("search", keyword="猫")
        page.value = snap(detail={"desc":"测试正文"})
        await reader.read("get-feed-detail", note_id=NOTE)
        self.assertEqual(page.url, ORIGIN+"/search_result/"+NOTE+"?xsec_token=abc%2Bdef%3D&xsec_source=pc_search")

    async def test_failed_detail_invalidates_previous_listing(self):
        page = FakePage(snap())
        reader = PageReader(page)
        await reader.read("list-feeds")
        page.value = snap(login=True)
        with self.assertRaisesRegex(ReadUnavailable, "login_required"):
            await reader.read("get-feed-detail", note_id=NOTE)
        with self.assertRaisesRegex(ReadUnavailable, "invalid_operation_or_note"):
            await reader.read("get-feed-detail", note_id=NOTE)

    async def test_rednote_origin_is_explicit_and_never_switches(self):
        from xhs_web_reader import REDNOTE_ORIGIN
        page=FakePage(snap(cards=[card(href=REDNOTE_ORIGIN+"/zh/discovery/item/"+NOTE)]))
        reader=PageReader(page,origin=REDNOTE_ORIGIN)
        await reader.read("list-feeds")
        self.assertEqual(page.url,REDNOTE_ORIGIN+"/explore")
        page.value=snap(detail={"desc":"测试正文"})
        await reader.read("get-feed-detail",note_id=NOTE)
        self.assertEqual(page.url,REDNOTE_ORIGIN+"/zh/discovery/item/"+NOTE)
        with self.assertRaises(ReadUnavailable):
            listing(snap(cards=[card(href=REDNOTE_ORIGIN+"/explore/"+NOTE)]))
