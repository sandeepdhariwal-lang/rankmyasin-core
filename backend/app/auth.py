"""Bearer-token checks for the two kinds of API caller.

- ``require_token``: IntentGraph and operations routes (listing changes, approvals,
  pipeline runs, fact sheets, gold set, ops). Only ``API_TOKEN`` opens them.
- ``require_tracker_token``: RankMyASIN rank tracker routes (``/track/...``).
  ``CORE_GATEWAY_TOKEN`` (the Cloudflare Worker's server-to-server token) opens
  these and nothing else; ``API_TOKEN`` opens them too.

Decision D-016 guardrail: the gateway token must never unlock IntentGraph routes
such as ``/listing-changes/{id}/approve``.
"""
from __future__ import annotations

import hmac

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr

from app.config import get_settings

# HTTPBearer registers a security scheme, so /docs shows an "Authorize" button.
# (A plain `authorization` header parameter is ignored by Swagger UI per the OpenAPI spec.)
bearer = HTTPBearer(auto_error=False, description="API_TOKEN (all routes) or CORE_GATEWAY_TOKEN (/track routes only)")


def _clean(token: SecretStr | None) -> str:
    return token.get_secret_value().strip() if token else ""


def _check(creds: HTTPAuthorizationCredentials | None, accepted: list[str], any_configured: bool) -> None:
    if not any_configured:
        return  # development only; get_settings() refuses production without a token
    given = creds.credentials.strip() if creds else ""
    valid = bool(given) and any(
        hmac.compare_digest(given.encode(), expected.encode()) for expected in accepted if expected
    )
    if not valid:
        raise HTTPException(401, "invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"})


def require_token(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    """IntentGraph / operations routes: API_TOKEN only."""
    s = get_settings()
    api, gateway = _clean(s.API_TOKEN), _clean(s.CORE_GATEWAY_TOKEN)
    # If only the gateway token is configured, these routes stay closed rather than open.
    _check(creds, [api], any_configured=bool(api or gateway))


def require_tracker_token(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    """Rank tracker routes: CORE_GATEWAY_TOKEN or API_TOKEN."""
    s = get_settings()
    api, gateway = _clean(s.API_TOKEN), _clean(s.CORE_GATEWAY_TOKEN)
    _check(creds, [api, gateway], any_configured=bool(api or gateway))


def require_gateway_token(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    """Rank tracker service (SERVICE_ROLE=tracker): CORE_GATEWAY_TOKEN only.

    The tracker service does not hold the IntentGraph API_TOKEN, so it does not accept it.
    """
    gateway = _clean(get_settings().CORE_GATEWAY_TOKEN)
    _check(creds, [gateway], any_configured=bool(gateway))
