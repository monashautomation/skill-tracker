"""Tokens another Monash Automation app sends on behalf of a signed-in person.

Accepts Authentik access tokens (JWTs) issued to the configured providers, e.g. the Automation
Dashboard's, checked against the provider's published keys. The token says who the person is
(`sub`); what they may do is decided here, as for the website.
Config: PERSON_TOKEN_ISSUERS, PERSON_TOKEN_AUDIENCES (comma-separated; unset = off).
Standard: central-platform-argocd docs/standards/cross-app-api.md.
"""
from __future__ import annotations

import jwt
from django.conf import settings

ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512"]
_clients: dict[str, jwt.PyJWKClient] = {}


def configured() -> bool:
    return bool(settings.PERSON_TOKEN_ISSUERS and settings.PERSON_TOKEN_AUDIENCES)


def bearer(header: str) -> str | None:
    scheme, _, token = (header or "").partition(" ")
    return token if scheme.lower() == "bearer" and token else None


def _keys_for(issuer: str) -> jwt.PyJWKClient:
    if issuer not in _clients:
        base = issuer if issuer.endswith("/") else issuer + "/"
        _clients[issuer] = jwt.PyJWKClient(base + "jwks/", cache_keys=True, lifespan=300, timeout=3)
    return _clients[issuer]


def verify(token: str, keys_for=None) -> str | None:
    """The person's Authentik `sub`, or None if the token isn't valid for this app."""
    try:
        unverified_issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError:
        return None
    if unverified_issuer not in settings.PERSON_TOKEN_ISSUERS:
        return None
    try:
        key = (keys_for or _keys_for)(unverified_issuer).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=ALGORITHMS,
            audience=settings.PERSON_TOKEN_AUDIENCES,
            issuer=unverified_issuer,
            leeway=30,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except (jwt.PyJWTError, jwt.PyJWKClientError):
        return None
    sub = claims.get("sub")
    return sub if isinstance(sub, str) and sub else None
