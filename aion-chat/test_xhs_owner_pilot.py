import unittest
from unittest.mock import AsyncMock
from xhs_owner_pilot import OwnerPilot, PILOT_ACTOR
from xhs_web_reader import ReadUnavailable
from test_xhs_web_reader import NOTE

class PilotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.life=AsyncMock()
        self.life.status.return_value={"pending":True,"expires_in":30}
        self.frame=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfixture")
        self.pilot=OwnerPilot(self.life,self.frame)

    async def call(self,op,body=None,owner=True):
        return await self.pilot.dispatch(op,{} if body is None else body,owner_authenticated=owner)

    async def test_untrusted_call_never_reaches_service(self):
        for op in ("status","start","candidate","confirm","cancel","frame","list","read"):
            with self.assertRaisesRegex(ReadUnavailable,"owner_required"):
                await self.call(op,owner=False)
        self.assertEqual(self.life.mock_calls,[])
        self.frame.assert_not_awaited()

    async def test_fixed_read_actor_and_only_selected_note(self):
        await self.call("list")
        self.life.list_notes.assert_awaited_once_with(PILOT_ACTOR)
        await self.call("read",{"handle":"a"*32,"note_id":NOTE})
        self.life.read_note.assert_awaited_once_with(PILOT_ACTOR,"a"*32,NOTE)

    async def test_reject_arbitrary_urls_commands_and_actor_override(self):
        for op,body in [("list",{"url":"https://example.com"}),("list",{"actor":"aion"}),("exec",{}),("post-comment",{}),("read",{"handle":"x","note_id":NOTE}),("read",{"handle":"a"*32,"note_id":"../other"}),("confirm",{"account_id":"a","confirmation":"x"}),([],{}),("status",[])]:
            with self.assertRaises(ReadUnavailable):
                await self.call(op,body)
        self.assertEqual(self.life.mock_calls,[])

    async def test_only_pending_login_can_return_frame(self):
        self.assertTrue((await self.call("frame")).startswith(b"\x89PNG"))
        self.life.status.return_value={"pending":False,"expires_in":0}
        with self.assertRaisesRegex(ReadUnavailable,"login_not_started"):
            await self.call("frame")
        self.frame.assert_awaited_once()

    async def test_expired_or_invalid_frame_rejected(self):
        self.life.status.return_value={"pending":True,"expires_in":0}
        with self.assertRaises(ReadUnavailable):
            await self.call("frame")
        self.frame.assert_not_awaited()
        self.life.status.return_value={"pending":True,"expires_in":1}
        self.frame.return_value=b"not an image"
        with self.assertRaisesRegex(ReadUnavailable,"invalid_frame"):
            await self.call("frame")

    async def test_explicit_confirmation(self):
        await self.call("confirm",{"account_id":"account","confirmation":"a"*32})
        self.life.confirm.assert_awaited_once_with("account","a"*32)
