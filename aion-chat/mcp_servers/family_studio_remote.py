"""Optional OAuth-protected HTTP MCP, not mounted in the home application.

Run only behind a reviewed HTTPS reverse proxy. OAuth issuer must implement
authorization-code/PKCE and introspection, and return the claims required by
OAuthPolicy. No public route, OAuth account, or credential is created here.
"""
import os
from pathlib import Path
from urllib.parse import urlsplit

from family_studio_server import build_server
from studio_projects import ProjectLedger
from studio_service import Principal, StudioService
from studio_tools import StudioTools
from studio_remote_auth import OAuthPolicy, SCOPE, https_url


def required(name):
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError("missing setting: " + name)
    return value


class IntrospectionVerifier:
    def __init__(self, policy, endpoint, username, password):
        self.policy = policy
        self.endpoint = https_url(endpoint)
        self.username = username
        self.password = password

    async def verify_token(self, token):
        import httpx
        from mcp.server.auth.provider import AccessToken

        if not isinstance(token, str) or not 1 <= len(token) <= 8192:
            return None
        try:
            async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
                async with client.stream("POST", self.endpoint,
                    auth=(self.username, self.password),
                    data={"token": token, "token_type_hint": "access_token"},
                    headers={"Accept": "application/json"}) as response:
                    if response.status_code != 200:
                        return None
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 16384:
                            return None
            import json
            claims = json.loads(body)
            if not self.policy.accepts(claims):
                return None
            return AccessToken(token=token, client_id=self.policy.client_id,
                               scopes=[SCOPE], expires_at=int(claims["exp"]),
                               resource=self.policy.resource)
        except (httpx.HTTPError, ValueError, TypeError, OverflowError):
            return None


def make_server():
    from mcp.server.auth.settings import AuthSettings
    from mcp.server.transport_security import TransportSecuritySettings

    policy = OAuthPolicy(required("STUDIO_OAUTH_ISSUER"), required("STUDIO_RESOURCE_URL"),
                         required("STUDIO_OAUTH_SUBJECT"), required("STUDIO_OAUTH_CLIENT_ID"))
    verifier = IntrospectionVerifier(policy, required("STUDIO_INTROSPECTION_URL"),
                                      required("STUDIO_INTROSPECTION_USER"), required("STUDIO_INTROSPECTION_SECRET"))
    db = Path(required("STUDIO_DB"))
    members = required("STUDIO_MEMBERS").split(",")
    actor = required("STUDIO_ACTOR")
    if actor not in members or actor == "user":
        raise ValueError("remote manager must be a configured animal, not owner")
    tools = StudioTools(StudioService(ProjectLedger(db), Principal(actor, True)), members)
    public = urlsplit(policy.resource)
    return build_server(tools, notebook=os.environ.get("STUDIO_NOTEBOOK", "") == "1", host="127.0.0.1", port=8878,
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        auth=AuthSettings(issuer_url=policy.issuer, resource_server_url=policy.resource,
                          required_scopes=[SCOPE]), token_verifier=verifier,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
            allowed_hosts=[public.netloc, "127.0.0.1:8878"],
            allowed_origins=[f"https://{public.netloc}"]))


if __name__ == "__main__":
    make_server().run(transport="streamable-http")
