"""Amazon Ads API OAuth onboarding and secure connection storage.

Only the OAuth callback is public. Starting an authorization grant and reading
connection metadata require the existing IntentGraph API bearer token.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import secrets
from html import escape
from datetime import date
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
    all_pages: bool = Query(True),
    max_pages: int = Query(50, ge=1, le=50),
):
    """Read-only campaign inventory probe with bounded nextToken pagination."""
    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    client_secret = _required(s.ADS_API_CLIENT_SECRET, "ADS_API_CLIENT_SECRET")
    encryption_key = _required(s.ADS_TOKEN_ENCRYPTION_KEY, "ADS_TOKEN_ENCRYPTION_KEY")
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT refresh_token_ciphertext, profiles, scopes
            FROM public.amazon_ads_connections
            WHERE tenant_id=:tenant_id AND region=:region
        """), {"tenant_id": request.app.state.tenant_id, "region": region})
        connection = result.mappings().first()
    if not connection:
        raise HTTPException(404, "No Amazon Ads connection exists for this region")
    if "advertising::campaign_management" not in (connection["scopes"] or []):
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

    campaigns_by_id: dict[str, dict[str, Any]] = {}
    next_token: str | None = None
    pages_fetched = 0
    total_results: int | None = None
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=8.0)) as client:
            token_response = await client.post(REGIONS[region]["token"], data={
                "grant_type": "refresh_token", "refresh_token": refresh_token,
                "client_id": client_id, "client_secret": client_secret,
            }, headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
            if token_response.status_code != 200:
                raise HTTPException(502, f"Amazon refresh-token exchange failed (HTTP {token_response.status_code}); reconnect if this persists")
            token_data = token_response.json()
            access_token = token_data.get("access_token")
            if not access_token:
                raise HTTPException(502, "Amazon refresh response did not include an access token")
            rotated = token_data.get("refresh_token")
            if rotated:
                async with request.app.state.engine.begin() as conn:
                    await conn.execute(text("""
                        UPDATE public.amazon_ads_connections SET refresh_token_ciphertext=:ciphertext, updated_at=now()
                        WHERE tenant_id=:tenant_id AND region=:region
                    """), {"ciphertext": encrypt_refresh_token(rotated, encryption_key),
                           "tenant_id": request.app.state.tenant_id, "region": region})
            while pages_fetched < max_pages:
                body: dict[str, Any] = {
                    "stateFilter": {"include": ["ENABLED", "PAUSED"]},
                    "maxResults": 100,
                }
                if next_token:
                    body["nextToken"] = next_token
                response = await client.post(
                    "https://advertising-api.amazon.com/sp/campaigns/list",
                    headers={
                        "Authorization": "Bearer " + access_token,
                        "Amazon-Advertising-API-ClientId": client_id,
                        "Amazon-Advertising-API-Scope": str(profile_id),
                        "Accept": "application/vnd.spCampaign.v3+json",
                        "Content-Type": "application/vnd.spCampaign.v3+json",
                    },
                    json=body,
                )
                if response.status_code == 429:
                    raise HTTPException(429, "Amazon Ads throttled campaign pagination; retry shortly")
                if response.status_code != 200:
                    raise HTTPException(502, f"Amazon Ads campaign request failed (HTTP {response.status_code})")
                try:
                    page = response.json()
                except ValueError as exc:
                    raise HTTPException(502, "Amazon Ads returned an unreadable campaign response") from exc
                if not isinstance(page, dict) or not isinstance(page.get("campaigns"), list):
                    raise HTTPException(502, "Amazon Ads returned an unexpected campaign response")
                total_results = page.get("totalResults", total_results)
                for campaign in page["campaigns"]:
                    if isinstance(campaign, dict) and campaign.get("campaignId") is not None:
                        campaigns_by_id[str(campaign["campaignId"])] = campaign
                pages_fetched += 1
                next_token = page.get("nextToken")
                if not all_pages or not next_token:
                    break
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not reach Amazon Ads; retry the read-only campaign probe") from exc

    safe_campaigns = [
        {key: campaign.get(key) for key in
         ("campaignId", "name", "state", "targetingType", "startDate", "endDate") if key in campaign}
        for campaign in campaigns_by_id.values()
    ]
    has_more = bool(next_token)
    return {
        "status": "success", "region": region, "marketplace": "US",
        "profile_id": profile_id, "api": "Sponsored Products v3 campaign list",
        "campaign_count_returned": len(safe_campaigns), "total_results": total_results,
        "pages_fetched": pages_fetched, "pagination_complete": not has_more,
        "has_more": has_more, "campaigns": safe_campaigns, "read_only": True,
    }


@router.post("/reports/campaigns", dependencies=[Depends(require_token)])
async def create_campaign_performance_report(
    request: Request,
    profile_id: int = Query(..., gt=0),
    start_date: date = Query(...),
    end_date: date = Query(...),
    time_unit: str = Query("DAILY", pattern="^(DAILY|SUMMARY)$"),
):
    """Create a read-only Sponsored Products campaign performance report."""
    if end_date < start_date:
        raise HTTPException(400, "end_date must be on or after start_date")
    if (end_date - start_date).days > 30:
        raise HTTPException(400, "Campaign report range is limited to 31 calendar days per request")

    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    client_secret = _required(s.ADS_API_CLIENT_SECRET, "ADS_API_CLIENT_SECRET")
    encryption_key = _required(s.ADS_TOKEN_ENCRYPTION_KEY, "ADS_TOKEN_ENCRYPTION_KEY")
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT refresh_token_ciphertext, profiles, scopes FROM public.amazon_ads_connections
            WHERE tenant_id=:tenant_id AND region='na'
        """), {"tenant_id": request.app.state.tenant_id})
        connection = result.mappings().first()
    if not connection:
        raise HTTPException(404, "No North America Amazon Ads connection exists")
    if "advertising::campaign_management" not in (connection["scopes"] or []):
        raise HTTPException(403, "Stored Amazon Ads connection lacks campaign-management scope")
    profiles = connection["profiles"] or []
    if isinstance(profiles, str):
        try:
            profiles = json.loads(profiles)
        except json.JSONDecodeError as exc:
            raise HTTPException(503, "Stored Amazon Ads profiles are unreadable") from exc
    selected = next((p for p in profiles if int(p.get("profileId", 0)) == profile_id), None)
    if not selected or selected.get("countryCode") != "US" or selected.get("accountInfo", {}).get("marketplaceStringId") != "ATVPDKIKX0DER":
        raise HTTPException(400, "Reporting is restricted to the saved US HippoToys marketplace profile")
    try:
        refresh_token = decrypt_refresh_token(connection["refresh_token_ciphertext"], encryption_key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "The stored Amazon Ads refresh token could not be decrypted") from exc

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
            token_response = await client.post(REGIONS["na"]["token"], data={
                "grant_type": "refresh_token", "refresh_token": refresh_token,
                "client_id": client_id, "client_secret": client_secret,
            }, headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
            if token_response.status_code != 200:
                raise HTTPException(502, f"Amazon refresh-token exchange failed (HTTP {token_response.status_code})")
            token_data = token_response.json()
            access_token = token_data.get("access_token")
            if not access_token:
                raise HTTPException(502, "Amazon refresh response did not include an access token")
            if token_data.get("refresh_token"):
                async with request.app.state.engine.begin() as conn:
                    await conn.execute(text("""
                        UPDATE public.amazon_ads_connections SET refresh_token_ciphertext=:ciphertext, updated_at=now()
                        WHERE tenant_id=:tenant_id AND region='na'
                    """), {"ciphertext": encrypt_refresh_token(token_data["refresh_token"], encryption_key),
                           "tenant_id": request.app.state.tenant_id})
            response = await client.post("https://advertising-api.amazon.com/reporting/reports", headers={
                "Authorization": "Bearer " + access_token,
                "Amazon-Advertising-API-ClientId": client_id,
                "Amazon-Advertising-API-Scope": str(profile_id),
                "Accept": "application/vnd.createasyncreportresponse.v3+json",
                "Content-Type": "application/vnd.createasyncreportrequest.v3+json",
            }, json={
                "name": f"rankmyasin_sp_campaigns_{start_date.isoformat()}_{end_date.isoformat()}",
                "startDate": start_date.isoformat(), "endDate": end_date.isoformat(),
                "configuration": {
                    "adProduct": "SPONSORED_PRODUCTS", "groupBy": ["campaign"],
                    "columns": ["date", "campaignId", "campaignName", "campaignStatus",
                                "impressions", "clicks", "cost", "sales7d", "purchases7d",
                                "unitsSoldClicks7d", "campaignBudgetAmount", "campaignBudgetCurrencyCode"],
                    "timeUnit": time_unit, "format": "GZIP_JSON",
                },
            })
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not reach Amazon Ads reporting") from exc
    if response.status_code == 403:
        raise HTTPException(403, "Amazon denied report access. This profile may also need Amazon Ads Reports view permission (nemo_report_view). No campaign settings were changed.")
    if response.status_code == 429:
        raise HTTPException(429, "Amazon Ads reporting is rate-limited; wait before creating another report")
    if response.status_code not in (200, 202):
        raise HTTPException(502, f"Amazon Ads report creation failed (HTTP {response.status_code})")
    payload = response.json()
    report_id = payload.get("reportId") if isinstance(payload, dict) else None
    if not report_id:
        raise HTTPException(502, "Amazon Ads returned no report ID")
    return {
        "status": payload.get("status", "PENDING"), "report_id": report_id,
        "profile_id": profile_id, "marketplace": "US",
        "report_type": "Sponsored Products campaign performance",
        "start_date": start_date.isoformat(), "end_date": end_date.isoformat(),
        "time_unit": time_unit,
        "next_step": f"Poll /ads/reports/{report_id}?profile_id={profile_id} until COMPLETED, then request /ads/reports/{report_id}/insights?profile_id={profile_id}",
        "read_only": True,
    }


async def _report_status_payload(request: Request, report_id: str, profile_id: int) -> tuple[dict[str, Any], str]:
    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    client_secret = _required(s.ADS_API_CLIENT_SECRET, "ADS_API_CLIENT_SECRET")
    encryption_key = _required(s.ADS_TOKEN_ENCRYPTION_KEY, "ADS_TOKEN_ENCRYPTION_KEY")
    async with request.app.state.engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT refresh_token_ciphertext, profiles FROM public.amazon_ads_connections
            WHERE tenant_id=:tenant_id AND region='na'
        """), {"tenant_id": request.app.state.tenant_id})
        connection = result.mappings().first()
    if not connection:
        raise HTTPException(404, "No North America Amazon Ads connection exists")
    profiles = connection["profiles"] or []
    if isinstance(profiles, str):
        try:
            profiles = json.loads(profiles)
        except json.JSONDecodeError as exc:
            raise HTTPException(503, "Stored Amazon Ads profiles are unreadable") from exc
    selected = next((p for p in profiles if int(p.get("profileId", 0)) == profile_id), None)
    if not selected or selected.get("countryCode") != "US" or selected.get("accountInfo", {}).get("marketplaceStringId") != "ATVPDKIKX0DER":
        raise HTTPException(400, "Reporting is restricted to the saved US HippoToys marketplace profile")
    try:
        refresh_token = decrypt_refresh_token(connection["refresh_token_ciphertext"], encryption_key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "The stored Amazon Ads refresh token could not be decrypted") from exc
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=8.0), follow_redirects=True) as client:
            token_response = await client.post(REGIONS["na"]["token"], data={
                "grant_type": "refresh_token", "refresh_token": refresh_token,
                "client_id": client_id, "client_secret": client_secret,
            }, headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
            if token_response.status_code != 200:
                raise HTTPException(502, f"Amazon refresh-token exchange failed (HTTP {token_response.status_code})")
            token_data = token_response.json()
            access_token = token_data.get("access_token")
            if not access_token:
                raise HTTPException(502, "Amazon refresh response did not include an access token")
            rotated = token_data.get("refresh_token")
            if rotated:
                async with request.app.state.engine.begin() as conn:
                    await conn.execute(text("""
                        UPDATE public.amazon_ads_connections SET refresh_token_ciphertext=:ciphertext, updated_at=now()
                        WHERE tenant_id=:tenant_id AND region='na'
                    """), {"ciphertext": encrypt_refresh_token(rotated, encryption_key),
                           "tenant_id": request.app.state.tenant_id})
            response = await client.get(f"https://advertising-api.amazon.com/reporting/reports/{report_id}", headers={
                "Authorization": "Bearer " + access_token,
                "Amazon-Advertising-API-ClientId": client_id,
                "Amazon-Advertising-API-Scope": str(profile_id),
                "Accept": "application/vnd.getasyncreportresponse.v3+json",
            })
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not reach Amazon Ads report status endpoint") from exc
    if response.status_code == 403:
        raise HTTPException(403, "Amazon denied report access; confirm Reports view permission for this advertiser")
    if response.status_code == 429:
        raise HTTPException(429, "Amazon Ads report polling is rate-limited; wait before polling again")
    if response.status_code != 200:
        raise HTTPException(502, f"Amazon Ads report status failed (HTTP {response.status_code})")
    return response.json(), client_id


@router.get("/reports/{report_id}", dependencies=[Depends(require_token)])
async def get_campaign_report_status(request: Request, report_id: str, profile_id: int = Query(..., gt=0)):
    payload, _ = await _report_status_payload(request, report_id, profile_id)
    return {
        "report_id": report_id, "status": payload.get("status"),
        "url_available": bool(payload.get("url")),
        "url_expiration": payload.get("urlExpirationTime"),
        "failure_reason": payload.get("failureReason"), "read_only": True,
    }


@router.get("/reports/{report_id}/insights", dependencies=[Depends(require_token)])
async def get_campaign_report_insights(request: Request, report_id: str, profile_id: int = Query(..., gt=0)):
    payload, _ = await _report_status_payload(request, report_id, profile_id)
    if payload.get("status") != "COMPLETED":
        return {
            "report_id": report_id, "status": payload.get("status"),
            "failure_reason": payload.get("failureReason"),
            "message": "Report is not ready; poll status and retry after Amazon completes processing.",
            "read_only": True,
        }
    download_url = payload.get("url")
    if not download_url:
        raise HTTPException(502, "Amazon marked the report complete but returned no download URL")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=8.0), follow_redirects=True) as client:
            downloaded = await client.get(download_url)
            downloaded.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not download the completed Amazon Ads report") from exc
    raw = downloaded.content
    try:
        if raw[:2] == bytes((31, 139)):
            raw = gzip.decompress(raw)
        rows = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, "Amazon report file was not valid GZIP_JSON") from exc
    if not isinstance(rows, list):
        raise HTTPException(502, "Amazon report file did not contain a row array")

    def number(row: dict[str, Any], key: str) -> float:
        try:
            return float(row.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    totals = {
        "impressions": sum(number(row, "impressions") for row in rows),
        "clicks": sum(number(row, "clicks") for row in rows),
        "spend": sum(number(row, "cost") for row in rows),
        "attributed_sales_7d": sum(number(row, "sales7d") for row in rows),
        "attributed_orders_7d": sum(number(row, "purchases7d") for row in rows),
        "units_sold_7d": sum(number(row, "unitsSoldClicks7d") for row in rows),
    }
    spend, sales = totals["spend"], totals["attributed_sales_7d"]
    clicks, impressions = totals["clicks"], totals["impressions"]
    totals["acos_pct"] = round(spend / sales * 100, 2) if sales > 0 else None
    totals["roas"] = round(sales / spend, 3) if spend > 0 else None
    totals["ctr_pct"] = round(clicks / impressions * 100, 3) if impressions > 0 else None
    totals["cpc"] = round(spend / clicks, 2) if clicks > 0 else None
    totals["click_to_order_pct"] = round(totals["attributed_orders_7d"] / clicks * 100, 2) if clicks > 0 else None

    by_campaign: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = str(row.get("campaignId") or "unknown")
        item = by_campaign.setdefault(cid, {
            "campaign_id": cid, "campaign_name": row.get("campaignName"),
            "currency": row.get("campaignBudgetCurrencyCode"),
            "impressions": 0, "clicks": 0, "spend": 0.0, "sales_7d": 0.0, "orders_7d": 0,
        })
        item["impressions"] += number(row, "impressions")
        item["clicks"] += number(row, "clicks")
        item["spend"] += number(row, "cost")
        item["sales_7d"] += number(row, "sales7d")
        item["orders_7d"] += number(row, "purchases7d")
    campaigns = []
    for item in by_campaign.values():
        item["acos_pct"] = round(item["spend"] / item["sales_7d"] * 100, 2) if item["sales_7d"] > 0 else None
        item["roas"] = round(item["sales_7d"] / item["spend"], 3) if item["spend"] > 0 else None
        item["click_to_order_pct"] = round(item["orders_7d"] / item["clicks"] * 100, 2) if item["clicks"] > 0 else None
        campaigns.append(item)
    campaigns.sort(key=lambda item: item["spend"], reverse=True)
    currencies = sorted({str(row.get("campaignBudgetCurrencyCode")) for row in rows if row.get("campaignBudgetCurrencyCode")})
    return {
        "report_id": report_id, "status": "COMPLETED", "row_count": len(rows),
        "currencies_present": currencies,
        "totals_are_comparable": len(currencies) <= 1,
        "totals": totals if len(currencies) <= 1 else None,
        "campaigns_by_spend": campaigns,
        "interpretation_notes": [
            "ACoS = ad spend / attributed sales; ROAS = attributed sales / ad spend.",
            "Sponsored Products seller attribution in this report uses the 7-day click window.",
            "Attributed sales are not total business sales; Seller Central total sales are required to calculate TACoS.",
            "Amazon conversion attribution can be revised after the reporting date; refresh mature historical periods before making decisions.",
        ],
        "read_only": True,
    }
