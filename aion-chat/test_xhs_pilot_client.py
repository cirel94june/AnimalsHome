import unittest
from types import SimpleNamespace
from unittest.mock import patch,AsyncMock
from xhs_pilot_client import owner_allowed

class AuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_human_signed_claim_and_origin(self):
        base={"host":"example.org","origin":"https://example.org","x-requested-with":"AnimalsHome","sec-fetch-site":"same-origin","cf-access-jwt-assertion":"fixture"}
        cfg={"host":"example.org"}
        with patch("xhs_pilot_client.cf_access.settings",return_value=cfg),patch("xhs_pilot_client.cf_access.verify_claims",new_callable=AsyncMock) as verify:
            verify.return_value={"email":"owner@example.org"}
            self.assertTrue(await owner_allowed(SimpleNamespace(headers=base)))
            for changes in ({"origin":"https://evil.org"},{"host":"evil.org"},{"sec-fetch-site":"cross-site"},{"x-requested-with":""},{"cf-access-jwt-assertion":""}):
                self.assertFalse(await owner_allowed(SimpleNamespace(headers={**base,**changes})))
            verify.return_value={"common_name":"bot"}
            self.assertFalse(await owner_allowed(SimpleNamespace(headers=base)))
            verify.return_value=None
            self.assertFalse(await owner_allowed(SimpleNamespace(headers=base)))

    async def test_no_access_configuration_denies(self):
        with patch("xhs_pilot_client.cf_access.settings",return_value=None):
            self.assertFalse(await owner_allowed(SimpleNamespace(headers={})))
