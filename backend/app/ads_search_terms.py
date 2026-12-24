"""Amazon Ads search terms for IntentGraph: which shopper searches got paid clicks, for which ASIN.

Read-only. Two Sponsored Products reports per Sunday-Saturday week (the same weeks as Search Query
Performance): spSearchTerm (search term, ad group, clicks, cost, purchases) and spAdvertisedProduct (which
ASINs each ad group advertises). Joined through the ad group, they give paid clicks per search and ASIN. Next
to SQP's total ASIN clicks for the same search and week, that splits paid from organic, so a listing change is
not credited with a gain that came from ads (view public.ads_paid_organic_weekly).

No campaign, ad group, keyword, bid or budget is ever changed here.
"""
from __future__ import annotations

import gzip
import json
from datetime import date, timedelta
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import text

from app.ads_api import REGIONS, _required, decrypt_refresh_token, encrypt_refresh_token
from app.auth import require_token
from app.config import get_settings

router = APIRouter(prefix="/ads/search-terms", tags=["Amazon Ads"])

ADS_HOST = "https://advertising-api.amazon.com"
US_MARKETPLACE = "ATVPDKIKX0DER"
METRICS = ["impressions", "clicks", "cost", "purchases7d", "sales7d", "unitsSoldClicks7d"]
SEARCH_TERM_COLUMNS = ["searchTerm", "campaignId", "adGroupId", "keyword", "matchType", *METRICS]
ADVERTISED_COLUMNS = ["advertisedAsin", "advertisedSku", "campaignId", "adGroupId", *METRICS]


def week_window(week_start: date) -> tuple[date, date]:
    """The Sunday-Saturday week SQP uses."""
    if week_start.weekday() != 6:
        raise ValueError("week_start must be a Sunday, as in Search Query Performance")
    return week_start, week_start + timedelta(days=6)


def report_config(kind: str) -> dict[str, Any]:
    if kind == "search_terms":
        return {"adProduct": "SPONSORED_PRODUCTS", "reportTypeId": "spSearchTerm", "groupBy": ["searchTerm"],
                "columns": SEARCH_TERM_COLUMNS, "timeUnit": "SUMMARY", "format": "GZIP_JSON"}
    if kind == "advertised_products":
        return {"adProduct": "SPONSORED_PRODUCTS", "reportTypeId": "spAdvertisedProduct", "groupBy": ["advertiser"],
                "columns": ADVERTISED_COLUMNS, "timeUnit": "SUMMARY", "format": "GZIP_JSON"}
    raise ValueError(f"unknown report kind {kind}")


def parse_report(raw: bytes) -> list[dict[str, Any]]:
    if raw[:2] == bytes((31, 139)):
        raw = gzip.decompress(raw)
    rows = json.loads(raw.decode("utf-8"))
    if not isinstance(rows, list):
        raise ValueError("report file did not contain a row array")
    return rows


def _int(v: Any) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _num(v: Any) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _metrics(r: dict[str, Any]) -> dict[str, Any]:
    return {"impressions": _int(r.get("impressions")), "clicks": _int(r.get("clicks")), "cost": _num(r.get("cost")),
            "purchases_7d": _int(r.get("purchases7d")), "sales_7d": _num(r.get("sales7d")),
            "units_7d": _int(r.get("unitsSoldClicks7d"))}


def search_term_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        term = str(r.get("searchTerm") or "").strip().lower()
        if not term:
            continue
        out.append({"search_term": term, "campaign_id": str(r.get("campaignId") or ""),
                    "ad_group_id": str(r.get("adGroupId") or ""), "keyword": str(r.get("keyword") or ""),
                    "match_type": str(r.get("matchType") or ""), **_metrics(r)})
    return out


def advertised_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        asin = str(r.get("advertisedAsin") or "").strip().upper()
        if not asin:
            continue
        out.append({"advertised_asin": asin, "advertised_sku": str(r.get("advertisedSku") or ""),
                    "campaign_id": str(r.get("campaignId") or ""), "ad_group_id": str(r.get("adGroupId") or ""),
                    **_metrics(r)})
    return out


async def _access(request: Request, profile_id: int) -> tuple[str, str]:
    """(client_id, access_token) for the saved US profile, rotating the stored refresh token if Amazon does."""
    s = get_settings()
    client_id = _required(s.ADS_API_CLIENT_ID, "ADS_API_CLIENT_ID")
    client_secret = _required(s.ADS_API_CLIENT_SECRET, "ADS_API_CLIENT_SECRET")
    key = _required(s.ADS_TOKEN_ENCRYPTION_KEY, "ADS_TOKEN_ENCRYPTION_KEY")
    async with request.app.state.engine.begin() as conn:
        conn_row = (await conn.execute(text("""SELECT refresh_token_ciphertext, profiles FROM public.amazon_ads_connections
                                               WHERE tenant_id=:t AND region='na'"""),
                                       {"t": request.app.state.tenant_id})).mappings().first()
    if not conn_row:
        raise HTTPException(404, "No North America Amazon Ads connection exists")
    profiles = conn_row["profiles"] or []
    if isinstance(profiles, str):
        profiles = json.loads(profiles)
    p = next((x for x in profiles if int(x.get("profileId", 0)) == profile_id), None)
    if not p or p.get("countryCode") != "US" or (p.get("accountInfo") or {}).get("marketplaceStringId") != US_MARKETPLACE:
        raise HTTPException(400, "Reporting is restricted to the saved US marketplace profile")
    try:
        refresh = decrypt_refresh_token(conn_row["refresh_token_ciphertext"], key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "The stored Amazon Ads refresh token could not be decrypted") from exc
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
        r = await client.post(REGIONS["na"]["token"], data={"grant_type": "refresh_token", "refresh_token": refresh,
                                                             "client_id": client_id, "client_secret": client_secret},
                              headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    if r.status_code != 200 or not r.json().get("access_token"):
        raise HTTPException(502, f"Amazon refresh-token exchange failed (HTTP {r.status_code})")
    data = r.json()
    if data.get("refresh_token"):
        async with request.app.state.engine.begin() as conn:
            await conn.execute(text("""UPDATE public.amazon_ads_connections SET refresh_token_ciphertext=:c, updated_at=now()
                                       WHERE tenant_id=:t AND region='na'"""),
                               {"c": encrypt_refresh_token(data["refresh_token"], key), "t": request.app.state.tenant_id})
    return client_id, data["access_token"]


def _headers(client_id: str, token: str, profile_id: int) -> dict[str, str]:
    return {"Authorization": "Bearer " + token, "Amazon-Advertising-API-ClientId": client_id,
            "Amazon-Advertising-API-Scope": str(profile_id)}


@router.post("/reports", dependencies=[Depends(require_token)])
async def create_week_reports(request: Request, profile_id: int = Query(..., gt=0), week_start: date = Query(...)):
    """Ask Amazon for one week's search term and advertised product reports. Read-only."""
    try:
        start, end = week_window(week_start)
    except ValueError as e:
        raise HTTPException(422, str(e))
    client_id, token = await _access(request, profile_id)
    ids = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
        for kind in ("search_terms", "advertised_products"):
            r = await client.post(f"{ADS_HOST}/reporting/reports", headers={
                **_headers(client_id, token, profile_id),
                "Accept": "application/vnd.createasyncreportresponse.v3+json",
                "Content-Type": "application/vnd.createasyncreportrequest.v3+json"},
                json={"name": f"rankmyasin_{kind}_{start}", "startDate": start.isoformat(), "endDate": end.isoformat(),
                      "configuration": report_config(kind)})
            if r.status_code not in (200, 202):
                raise HTTPException(502, f"Amazon Ads {kind} report creation failed (HTTP {r.status_code}): {r.text[:300]}")
            ids[kind] = r.json().get("reportId")
    return {"week_start": start.isoformat(), "week_end": end.isoformat(), "profile_id": profile_id,
            "search_terms_report_id": ids.get("search_terms"),
            "advertised_products_report_id": ids.get("advertised_products"), "read_only": True,
            "next_step": "POST /ads/search-terms/ingest with both report ids once Amazon completes them"}


async def _download(client: httpx.AsyncClient, client_id: str, token: str, profile_id: int,
                    report_id: str) -> tuple[str, list[dict[str, Any]] | None]:
    r = await client.get(f"{ADS_HOST}/reporting/reports/{report_id}", headers={
        **_headers(client_id, token, profile_id), "Accept": "application/vnd.getasyncreportresponse.v3+json"})
    if r.status_code != 200:
        raise HTTPException(502, f"Amazon Ads report status failed (HTTP {r.status_code})")
    p = r.json()
    if p.get("status") != "COMPLETED":
        return p.get("status") or "UNKNOWN", None
    f = await client.get(p["url"])
    f.raise_for_status()
    return "COMPLETED", parse_report(f.content)


@router.post("/ingest", dependencies=[Depends(require_token)])
async def ingest_week(request: Request, profile_id: int = Query(..., gt=0), week_start: date = Query(...),
                      search_terms_report_id: str = Query(...), advertised_products_report_id: str = Query(...)):
    """Store one week's two reports once both are complete. Replaces that week's rows for this profile."""
    try:
        week_window(week_start)
    except ValueError as e:
        raise HTTPException(422, str(e))
    client_id, token = await _access(request, profile_id)
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=8.0), follow_redirects=True) as client:
        st_status, st_rows = await _download(client, client_id, token, profile_id, search_terms_report_id)
        ap_status, ap_rows = await _download(client, client_id, token, profile_id, advertised_products_report_id)
    if st_rows is None or ap_rows is None:
        return {"stored": False, "search_terms_status": st_status, "advertised_products_status": ap_status,
                "message": "Amazon has not finished both reports; try again in a few minutes."}
    terms, products = search_term_records(st_rows), advertised_records(ap_rows)
    t = request.app.state.tenant_id
    base = {"t": t, "p": profile_id, "w": week_start}
    async with request.app.state.engine.begin() as conn:
        await conn.execute(text("DELETE FROM public.ads_search_term_weekly WHERE tenant_id=:t AND profile_id=:p "
                                "AND week_start_date=:w"), base)
        await conn.execute(text("DELETE FROM public.ads_advertised_product_weekly WHERE tenant_id=:t AND profile_id=:p "
                                "AND week_start_date=:w"), base)
        if terms:
            await conn.execute(text("""INSERT INTO public.ads_search_term_weekly
                (tenant_id, profile_id, week_start_date, search_term, campaign_id, ad_group_id, keyword, match_type,
                 impressions, clicks, cost, purchases_7d, sales_7d, units_7d, report_id)
                VALUES (:t, :p, :w, :search_term, :campaign_id, :ad_group_id, :keyword, :match_type,
                        :impressions, :clicks, :cost, :purchases_7d, :sales_7d, :units_7d, :rid)"""),
                [{**base, **r, "rid": search_terms_report_id} for r in terms])
        if products:
            await conn.execute(text("""INSERT INTO public.ads_advertised_product_weekly
                (tenant_id, profile_id, week_start_date, advertised_asin, advertised_sku, campaign_id, ad_group_id,
                 impressions, clicks, cost, purchases_7d, sales_7d, units_7d, report_id)
                VALUES (:t, :p, :w, :advertised_asin, :advertised_sku, :campaign_id, :ad_group_id,
                        :impressions, :clicks, :cost, :purchases_7d, :sales_7d, :units_7d, :rid)"""),
                [{**base, **r, "rid": advertised_products_report_id} for r in products])
    return {"stored": True, "week_start": week_start.isoformat(), "search_term_rows": len(terms),
            "advertised_product_rows": len(products),
            "paid_clicks": sum(r["clicks"] for r in terms), "spend": round(sum(r["cost"] for r in terms), 2),
            "read_only_on_amazon": True}


@router.get("/paid-organic", dependencies=[Depends(require_token)])
async def paid_organic(request: Request, asin: str = Query(..., min_length=10, max_length=10),
                       week_start: date = Query(...), limit: int = Query(50, ge=1, le=500)):
    """Per search: SQP's total clicks on this ASIN, paid clicks from Sponsored Products, and the organic remainder."""
    async with request.app.state.engine.begin() as conn:
        rows = (await conn.execute(text("""SELECT * FROM public.ads_paid_organic_weekly
                                           WHERE tenant_id=:t AND asin=:a AND week_start_date=:w
                                           ORDER BY sqp_clicks DESC NULLS LAST LIMIT :n"""),
                                   {"t": request.app.state.tenant_id, "a": asin.upper(), "w": week_start,
                                    "n": limit})).mappings().all()
    out = [dict(r) for r in rows]
    for r in out:
        for k, v in list(r.items()):
            if isinstance(v, date):
                r[k] = v.isoformat()
            elif hasattr(v, "is_finite"):  # Decimal
                r[k] = float(v)
            elif k == "tenant_id":
                r[k] = str(v)
    tot = {k: sum((r.get(k) or 0) for r in out) for k in ("sqp_clicks", "paid_clicks", "organic_clicks_est",
                                                          "shared_ad_group_clicks")}
    return {"asin": asin.upper(), "week_start": week_start.isoformat(), "totals": tot, "rows": out,
            "notes": ["sqp_clicks: all clicks on this ASIN for the search (paid + organic), from Search Query Performance.",
                      "paid_clicks: Sponsored Products clicks on this search from ad groups that advertise only this ASIN.",
                      "shared_ad_group_clicks: clicks from ad groups advertising several ASINs, which can't be split.",
                      "organic_clicks_est = sqp_clicks - paid_clicks, floored at 0; an upper bound if shared clicks exist."]}
