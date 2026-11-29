"""Fail-closed validation for an external OAuth resource server.

No authorization server is implemented here. Claims must come from the
configured authenticated introspection endpoint, never from the MCP client.
"""
from dataclasses import dataclass
import math
import time
from urllib.parse import urlsplit


SCOPE = "studio:manage"


def https_url(value, *, resource=False):
    if not isinstance(value, str):
        raise ValueError("HTTPS URL required")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.fragment or url.query):
        raise ValueError("HTTPS URL without credentials, query or fragment required")
    if resource and url.path != "/mcp":
        raise ValueError("resource must be the exact /mcp URL")
    return value


@dataclass(frozen=True)
class OAuthPolicy:
    issuer: str
    resource: str
    subject: str
    client_id: str

    def __post_init__(self):
        https_url(self.issuer)
        https_url(self.resource, resource=True)
        if not self.subject or not self.client_id:
            raise ValueError("explicit subject and OAuth client required")

    def accepts(self, claims, now=None):
        if not isinstance(claims, dict) or claims.get("active") is not True:
            return False
        if (claims.get("iss") != self.issuer or claims.get("sub") != self.subject
                or claims.get("client_id") != self.client_id):
            return False
        audience = claims.get("aud")
        if isinstance(audience, str):
            audience = [audience]
        if not isinstance(audience, list) or self.resource not in audience:
            return False
        scope = claims.get("scope")
        if not isinstance(scope, str) or SCOPE not in scope.split():
            return False
        expires = claims.get("exp")
        if type(expires) not in (int, float) or not math.isfinite(expires):
            return False
        now = time.time() if now is None else now
        if expires <= now:
            return False
        if "nbf" in claims:
            start = claims["nbf"]
            if type(start) not in (int, float) or not math.isfinite(start) or start > now:
                return False
        return True
