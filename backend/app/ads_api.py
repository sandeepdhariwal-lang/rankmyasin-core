"""Amazon Ads API OAuth onboarding and secure connection storage.

Only the OAuth callback is public. Starting an authorization grant and reading
connection metadata require the existing IntentGraph API bearer token.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
from html import escape
from typing import Any
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import SecretStr
from sqlalchemy import text

from app.auth import require_token
from app.config import get_settings

router = APIRouter(prefix="/ads", tags=["Amazon Ads"])

REGIONS: dict[str, dict[str, str]] = {
    "na": {
        "consent": "https://www.amazon.com/ap/oa",
        "token": "https://api.amazon.com/auth/o2/token",
        "profiles": "https://advertising-api.amazon.com/v2/profiles",
    },
    "eu": {
        "consent": "https://eu.account.amazon.com/ap/oa",
        "token": "https://api.amazon.co.uk/auth/o2/token",
        "profiles": "https://advertising-api-eu.amazon.com/v2/profiles",
    },
    "fe": {
        "consent": "https://apac.account.amazon.com/ap/oa",
        "token": "https://api.amazon.co.jp/auth/o2/token",
        "profiles": "https://advertising-api-fe.amazon.com/v2/profiles",
    },
}
STATE_TTL_SECONDS = 600
OAUTH_SCOPES = "advertising::campaign_management profile:user_id"
TOKEN_AAD = b"rankmyasin.amazon-ads.refresh-token.v1"


def _required(value: Any, name: str) -> str:
    if isinstance(value, SecretStr):
        result = value.get_secret_value().strip()
    else:
        result = str(value or "").strip()
    if not result:
        raise HTTPException(503, f"{name} is not configured on the API service")
    return result


def _encryption_key(value: str) -> bytes:
    try:
        padded = value + "=" * (-len(value) % 4)
        key = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise HTTPException(503, "ADS_TOKEN_ENCRYPTION_KEY must be URL-safe base64") from exc
    if len(key) != 32:
        raise HTTPException(503, "ADS_TOKEN_ENCRYPTION_KEY must decode to exactly 32 bytes")
    return key


def encrypt_refresh_token(token: str, encoded_key: str) -> str:
    """AES-256-GCM authenticated encryption; ciphertext is safe to persist in Postgres."""
    key = _encryption_key(encoded_key)
    nonce = os.urandom(12)
    encrypted = AESGCM(key).encrypt(nonce, token.encode("utf-8"), TOKEN_AAD)
    return "v1:" + base64.urlsafe_b64encode(nonce + encrypted).decode("ascii").rstrip("=")

def decrypt_refresh_token(ciphertext: str, encoded_key: str) -> str:
    """Decrypt a stored v1 refresh token; authentication failures are never ignored."""
    if not ciphertext.startswith("v1:"):
        raise ValueError("Unsupported Amazon Ads token ciphertext version")
    packed_text = ciphertext[3:]
    packed_text += "=" * (-len(packed_text) % 4)
    packed = base64.urlsafe_b64decode(packed_text.encode("ascii"))
    if len(packed) < 29:
        raise ValueError("Invalid Amazon Ads token ciphertext")
    nonce, encrypted = packed[:12], packed[12:]
    return AESGCM(_encryption_key(encoded_key)).decrypt(nonce, encrypted, TOKEN_AAD).decode("utf-8")


def _page(title: str, message: str, status: int = 200) -> HTMLResponse:
    safe_title, safe_message = escape(title), escape(message)
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>{safe_title}</title>
<style>body{{font:16px/1.6 system-ui,sans-serif;background:#f7f7f4;color:#20211f;
max-width:680px;margin:12vh auto;padding:24px}}main{{border:1px solid #ddd;padding:32px}}
h1{{font-size:26px}}p{{color:#555}}</style></head><body><main>
<h1>{safe_title}</h1><p>{safe_message}</p></main>
<script>history.replaceState(null,"",location.pathname);</script></body></html>"""
    return HTMLResponse(
        html,
        status_code=status,
        headers={"Cache-Control": "no-store, max-age=0", "Referrer-Policy": "no-referrer"},
    )


@router.get("/oauth/start", dependencies=[Depends(require_token)])
async def start_oauth(request: Request, region: str = Query("na", pattern="^(na|eu|fe)$")):
    """Create a short-lived, one-use CSRF state and return the Amazon consent URL."""
    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    redirect_uri = _required(s.ADS_API_REDIRECT_URI, "ADS_API_REDIRECT_URI")
    state = secrets.token_urlsafe(32)
    stored = await request.app.state.redis.set(
        f"amazon_ads_oauth_state:{state}", region, ex=STATE_TTL_SECONDS, nx=True
    )
    if not stored:
        raise HTTPException(503, "Could not create OAuth state; retry")
    params = {
        "client_id": client_id,
        "scope": OAUTH_SCOPES,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return {
        "authorization_url": REGIONS[region]["consent"] + "?" + urlencode(params),
        "region": region,
        "state_expires_in_seconds": STATE_TTL_SECONDS,
        "note": "Open authorization_url in a browser and approve access to your own advertising account.",
    }


@router.get("/oauth/callback", response_class=HTMLResponse)
async def oauth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Validate one-use state, exchange the code, fetch profiles, and encrypt the refresh token."""
    if not state:
        return _page("Amazon Ads connection not completed", "The required OAuth state is missing.", 400)

    region = await request.app.state.redis.getdel(f"amazon_ads_oauth_state:{state}")
    if isinstance(region, bytes):
        region = region.decode("utf-8")
    if not region or region not in REGIONS:
        return _page("Amazon Ads connection not completed", "The state is invalid, expired, or already used. Start again.", 400)

    if error:
        return _page("Amazon Ads access declined", "Amazon returned an authorization error. Start again if you want to grant access.", 400)
    if not code:
        return _page("Amazon Ads connection not completed", "Amazon did not return an authorization code. Start again.", 400)

    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    client_secret = _required(s.ADS_API_CLIENT_SECRET, "ADS_API_CLIENT_SECRET")
    redirect_uri = _required(s.ADS_API_REDIRECT_URI, "ADS_API_REDIRECT_URI")
    encryption_key = _required(s.ADS_TOKEN_ENCRYPTION_KEY, "ADS_TOKEN_ENCRYPTION_KEY")
    regional = REGIONS[region]

    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0)) as client:
        token_response = await client.post(
            regional["token"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
        )
        if token_response.status_code != 200:
            return _page(
                "Amazon token exchange failed",
                f"Amazon rejected the authorization code (HTTP {token_response.status_code}). The code may have expired; start again.",
                502,
            )
        token_data = token_response.json()
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")
        if not access_token or not refresh_token:
            return _page("Amazon token exchange failed", "Amazon did not return the required tokens. Start again.", 502)

        profile_response = await client.get(
            "https://api.amazon.com/user/profile",
            headers={"Authorization": "Bearer " + access_token},
        )
        if profile_response.status_code != 200:
            return _page("Amazon account verification failed", "Could not verify the authorised Amazon user. Start again.", 502)
        user_data = profile_response.json()
        user_id = str(user_data.get("user_id") or "")
        if not user_id:
            return _page("Amazon account verification failed", "Amazon did not return a user ID. Start again.", 502)

        ads_response = await client.get(
            regional["profiles"],
            headers={
                "Authorization": "Bearer " + access_token,
                "Amazon-Advertising-API-ClientId": client_id,
                "Accept": "application/json",
            },
        )
        if ads_response.status_code != 200:
            return _page(
                "Amazon Ads profile retrieval failed",
                f"Tokens were issued, but Amazon Ads profiles could not be retrieved (HTTP {ads_response.status_code}). Check the advertising account and regional login, then reconnect.",
                502,
            )
        profiles = ads_response.json()
        if not isinstance(profiles, list):
            return _page("Amazon Ads profile retrieval failed", "Amazon returned an unexpected profiles response.", 502)

    encrypted_refresh_token = encrypt_refresh_token(refresh_token, encryption_key)
    async with request.app.state.engine.begin() as conn:
        await conn.execute(
            text("""
                INSERT INTO public.amazon_ads_connections
                    (tenant_id, region, advertiser_user_id, refresh_token_ciphertext, profiles, scopes, authorized_at, updated_at)
                VALUES
                    (:tenant_id, :region, :user_id, :refresh_token, CAST(:profiles AS jsonb),
                     CAST(:scopes AS text[]), now(), now())
                ON CONFLICT (tenant_id, region) DO UPDATE SET
                    advertiser_user_id = EXCLUDED.advertiser_user_id,
                    refresh_token_ciphertext = EXCLUDED.refresh_token_ciphertext,
                    profiles = EXCLUDED.profiles,
                    scopes = EXCLUDED.scopes,
                    authorized_at = now(),
                    updated_at = now()
            """),
            {
                "tenant_id": request.app.state.tenant_id,
                "region": region,
                "user_id": user_id,
                "refresh_token": encrypted_refresh_token,
                "profiles": json.dumps(profiles, separators=(",", ":")),
                "scopes": OAUTH_SCOPES.split(),
            },
        )

    return _page(
        "Amazon Ads connected",
        f"Authorisation succeeded for the {region.upper()} region. {len(profiles)} advertising profile(s) were retrieved and the refresh token was encrypted before storage. You can close this page.",
    )


@router.get("/connections", dependencies=[Depends(require_token)])
async def list_connections(request: Request):
    """Return safe connection metadata only; never return tokens or ciphertext."""
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(
            text("""
                SELECT region, advertiser_user_id, profiles, scopes, authorized_at, updated_at
                FROM public.amazon_ads_connections
                WHERE tenant_id = :tenant_id
                ORDER BY region
            """),
            {"tenant_id": request.app.state.tenant_id},
        )
        rows = [dict(row._mapping) for row in result]
    return {"connections": rows}



@router.get("/campaigns/probe", dependencies=[Depends(require_token)])
async def probe_campaigns(
    request: Request,
    region: str = Query("na", pattern="^(na)$"),
    profile_id: int = Query(..., gt=0),
):
    """Read-only live connectivity probe: refresh the stored grant and list SP campaigns.

    This endpoint is intentionally limited to a stored US marketplace profile and
    returns only a small safe subset of campaign metadata. It never mutates ads.
    """
    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    client_secret = _required(s.ADS_API_CLIENT_SECRET, "ADS_API_CLIENT_SECRET")
    encryption_key = _required(s.ADS_TOKEN_ENCRYPTION_KEY, "ADS_TOKEN_ENCRYPTION_KEY")

    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(
            text("""
                SELECT refresh_token_ciphertext, profiles, scopes
                FROM public.amazon_ads_connections
                WHERE tenant_id = :tenant_id AND region = :region
            """),
            {"tenant_id": request.app.state.tenant_id, "region": region},
        )
        connection = result.mappings().first()

    if not connection:
        raise HTTPException(404, "No Amazon Ads connection exists for this region")
    scopes = connection["scopes"] or []
    if "advertising::campaign_management" not in scopes:
        raise HTTPException(403, "Stored Amazon Ads connection lacks campaign-management scope")

    profiles = connection["profiles"] or []
    if isinstance(profiles, str):
        try:
            profiles = json.loads(profiles)
        except json.JSONDecodeError as exc:
            raise HTTPException(503, "Stored Amazon Ads profiles are unreadable") from exc
    selected = next((p for p in profiles if int(p.get("profileId", 0)) == profile_id), None)
    if not selected:
        raise HTTPException(404, "The requested profile is not part of this saved connection")
    if selected.get("countryCode") != "US" or selected.get("accountInfo", {}).get("marketplaceStringId") != "ATVPDKIKX0DER":
        raise HTTPException(400, "This probe is restricted to the US HippoToys marketplace profile")

    try:
        refresh_token = decrypt_refresh_token(connection["refresh_token_ciphertext"], encryption_key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "The stored Amazon Ads refresh token could not be decrypted") from exc

    regional = REGIONS[region]
    timeout = httpx.Timeout(25.0, connect=8.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            token_response = await client.post(
                regional["token"],
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            )
            if token_response.status_code != 200:
                raise HTTPException(
                    502,
                    f"Amazon refresh-token exchange failed (HTTP {token_response.status_code}); reconnect the account if this persists",
                )
            token_data = token_response.json()
            access_token = token_data.get("access_token")
            if not access_token:
                raise HTTPException(502, "Amazon refresh response did not include an access token")

            # Amazon may rotate refresh tokens. Persist a replacement encrypted before
            # making the Ads API call so a rotated token is never lost.
            rotated_refresh = token_data.get("refresh_token")
            if rotated_refresh:
                encrypted = encrypt_refresh_token(rotated_refresh, encryption_key)
                async with request.app.state.engine.begin() as conn:
                    await conn.execute(
                        text("""
                            UPDATE public.amazon_ads_connections
                            SET refresh_token_ciphertext = :ciphertext, updated_at = now()
                            WHERE tenant_id = :tenant_id AND region = :region
                        """),
                        {"ciphertext": encrypted, "tenant_id": request.app.state.tenant_id, "region": region},
                    )

            ads_response = await client.post(
                "https://advertising-api.amazon.com/sp/campaigns/list",
                headers={
                    "Authorization": "Bearer " + access_token,
                    "Amazon-Advertising-API-ClientId": client_id,
                    "Amazon-Advertising-API-Scope": str(profile_id),
                    "Accept": "application/vnd.spCampaign.v3+json",
                    "Content-Type": "application/vnd.spCampaign.v3+json",
                },
                json={
                    "stateFilter": {"include": ["ENABLED", "PAUSED"]},
                    "maxResults": 100,
                },
            )
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not reach Amazon Ads; retry the read-only campaign probe") from exc

    if ads_response.status_code != 200:
        raise HTTPException(
            502,
            f"Amazon Ads campaign request failed (HTTP {ads_response.status_code}); verify profile permissions and retry",
        )
    try:
        payload = ads_response.json()
    except ValueError as exc:
        raise HTTPException(502, "Amazon Ads returned an unreadable campaign response") from exc

    campaigns = payload.get("campaigns") if isinstance(payload, dict) else None
    if not isinstance(campaigns, list):
        raise HTTPException(502, "Amazon Ads returned an unexpected campaign response")
    safe_campaigns = [
        {
            key: campaign.get(key)
            for key in ("campaignId", "name", "state", "targetingType", "startDate", "endDate")
            if key in campaign
        }
        for campaign in campaigns
        if isinstance(campaign, dict)
    ]
    return {
        "status": "success",
        "region": region,
        "marketplace": "US",
        "profile_id": profile_id,
        "api": "Sponsored Products v3 campaign list",
        "campaign_count_returned": len(safe_campaigns),
        "total_results": payload.get("totalResults"),
        "has_more": bool(payload.get("nextToken")),
        "campaigns": safe_campaigns,
        "read_only": True,
    }
