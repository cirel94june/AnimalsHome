import ast
from pathlib import Path
import unittest

from studio_remote_auth import OAuthPolicy, SCOPE


class OAuthPolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy = OAuthPolicy("https://identity.example", "https://studio.example/mcp",
                                  "owner-id", "registered-client")
        self.claims = dict(active=True, iss=self.policy.issuer, aud=[self.policy.resource],
                           sub=self.policy.subject, client_id=self.policy.client_id,
                           scope=SCOPE, exp=1100)

    def test_exact_authorized_identity(self):
        self.assertTrue(self.policy.accepts(self.claims, now=1000))

    def test_fail_closed(self):
        for key, wrong in (
            ("active", 1), ("iss", "https://wrong.example"), ("sub", "other"),
            ("client_id", "other"), ("aud", ["https://else.example/mcp"]),
            ("scope", "studio:read"), ("exp", 1000), ("exp", float("nan")),
            ("exp", True), ("exp", "1100"), ("nbf", 1001),
        ):
            with self.subTest(key=key, wrong=wrong):
                self.assertFalse(self.policy.accepts({**self.claims, key: wrong}, now=1000))
        for key in self.claims:
            with self.subTest(missing=key):
                self.assertFalse(self.policy.accepts({k:v for k,v in self.claims.items() if k!=key}, now=1000))

    def test_resource_and_issuer_must_be_https(self):
        for resource in ("http://studio.example/mcp", "https://user:pass@studio.example/mcp",
                         "https://studio.example/mcp?token=abc", "https://studio.example/"):
            with self.assertRaises(ValueError):
                OAuthPolicy(self.policy.issuer, resource, "owner", "client")


class PairingPathTest(unittest.TestCase):
    def test_all_studio_routes_are_under_existing_cookie_path(self):
        root = Path(__file__).parent
        repair = ast.parse((root / "repair_routes.py").read_text(encoding="utf-8"))
        paths = [kw.value.value for n in ast.walk(repair) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "set_cookie"
                 for kw in n.keywords if kw.arg == "path" and isinstance(kw.value, ast.Constant)]
        self.assertIn("/api/repair", paths)
        routes = ast.parse((root / "studio_routes.py").read_text(encoding="utf-8"))
        api_paths = [n.args[0].value for n in ast.walk(routes) if isinstance(n, ast.Call)
                     and isinstance(n.func, ast.Attribute) and n.func.attr in ("get","post","patch","put")
                     and n.args and isinstance(n.args[0], ast.Constant)
                     and isinstance(n.args[0].value, str) and n.args[0].value.startswith("/api/")]
        self.assertEqual(len(api_paths), 10)
        self.assertTrue(all(p.startswith("/api/repair/studio/") for p in api_paths))
        script = (root / "static" / "family-studio.js").read_text(encoding="utf-8")
        self.assertIn('fetch("/api/repair/studio"+path', script)
