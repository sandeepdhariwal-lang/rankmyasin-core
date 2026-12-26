"""Layer 1A: ingestion + SHA-256 hash-diff gate.

Sources (all Amazon data comes from Amazon's own SP-API; nothing is scraped):
  * INGEST_MODE=sp_api:
      - listing copy: Listings Items API 2021-08-01 (searchListingsItems by ASIN, attributes)
      - GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT (weekly, brand-wide)
      - GET_SALES_AND_TRAFFIC_REPORT (child-ASIN granularity, weekly)
  * INGEST_MODE=manual: listing copy your team submitted via POST /asins/{asin}/listing
  * INGEST_MODE=fixture: files in app/fixtures (tests only)
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import html
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from app.context import RunContext
from app.db import fetch_all, fetch_one, insert, insert_many

log = logging.getLogger(__name__)
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

# ---------------------------------------------------------------- hashing
HASH_FIELDS = ("title", "item_highlights", "bullets", "description", "backend_keywords", "a_plus_text")


def _canon(s: str | None) -> str:
    s = unicodedata.normalize("NFC", html.unescape(s or ""))
    return re.sub(r"\s+", " ", s).strip()


def content_hash(pdp: dict[str, Any]) -> str:
    """SHA-256 over canonical (title + bullets + description + backend_keywords + a_plus_text).
    Whitespace/entity differences don't change the hash; bullet order does."""
    parts = [
        _canon(pdp.get("title")),
        *([_canon(pdp["item_highlights"])] if pdp.get("item_highlights") else []),
        "\x1e".join(_canon(b) for b in pdp.get("bullets") or []),
        _canon(pdp.get("description")),
        _canon(pdp.get("backend_keywords")),
        _canon(pdp.get("a_plus_text")),
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- SP-API client
REPORT_LISTINGS = "GET_MERCHANT_LISTINGS_ALL_DATA"
REPORT_SQP = "GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT"
REPORT_SALES_TRAFFIC = "GET_SALES_AND_TRAFFIC_REPORT"


def last_full_week(today: date | None = None) -> tuple[date, date]:
    """Amazon Brand Analytics weeks run Sunday..Saturday."""
    today = today or datetime.now(timezone.utc).date()
    last_sat = today - timedelta(days=(today.weekday() + 2) % 7 or 7)
    return last_sat - timedelta(days=6), last_sat


class SPAPIClient:
    def __init__(self, settings, connection=None):
        from sp_api.base import Marketplaces
        if connection is None:
            refresh_token = settings.SP_API_REFRESH_TOKEN.get_secret_value()
            self.marketplace_id = settings.MARKETPLACE_ID
            self.seller_id = settings.SP_API_SELLER_ID.get_secret_value()
            code = "US"
        else:
            refresh_token = connection.refresh_token
            self.marketplace_id = connection.marketplace_id
            self.seller_id = connection.seller_id
            code = connection.marketplace_code
        self.credentials = dict(
            refresh_token=refresh_token,
            lwa_app_id=settings.SP_API_CLIENT_ID.get_secret_value(),
            lwa_client_secret=settings.SP_API_CLIENT_SECRET.get_secret_value(),
        )
        self.marketplace = getattr(Marketplaces, code)

    def _reports(self):
        from sp_api.api import ReportsV2
        return ReportsV2(credentials=self.credentials, marketplace=self.marketplace)

    def _run_report_sync(self, report_type: str, start: date | None, end: date | None,
                         options: dict | None, timeout_s: int = 1800) -> bytes:
        api = self._reports()
        body: dict[str, Any] = {"reportType": report_type, "marketplaceIds": [self.marketplace_id]}
        if start:
            body["dataStartTime"] = start.isoformat()
        if end:
            body["dataEndTime"] = end.isoformat()
        if options:
            body["reportOptions"] = options
        report_id = api.create_report(**body).payload["reportId"]
        import time
        waited, delay = 0, 15
        while True:
            rep = api.get_report(report_id).payload
            status = rep["processingStatus"]
            if status == "DONE":
                break
            if status in ("CANCELLED", "FATAL"):
                raise RuntimeError(f"{report_type} {report_id} ended {status}")
            if waited > timeout_s:
                raise TimeoutError(f"{report_type} {report_id} not done after {timeout_s}s")
            time.sleep(delay)
            waited += delay
            delay = min(delay * 2, 120)
        doc = api.get_report_document(rep["reportDocumentId"], download=False).payload
        raw = httpx.get(doc["url"], timeout=120).content
        if doc.get("compressionAlgorithm") == "GZIP":
            raw = gzip.decompress(raw)
        return raw

    async def run_report(self, *a, **kw) -> bytes:
        return await asyncio.to_thread(self._run_report_sync, *a, **kw)

    async def all_listings(self) -> list[dict[str, str]]:
        raw = (await self.run_report(REPORT_LISTINGS, None, None, None)).decode("utf-8", "replace")
        lines = raw.splitlines()
        header = lines[0].split("\t")
        return [dict(zip(header, ln.split("\t"))) for ln in lines[1:] if ln]

    async def sqp_week(self, asins: list[str], week: tuple[date, date]) -> list[dict]:
        # SQP accepts a space-separated ASIN list (max 200 chars).
        out: list[dict] = []
        batch: list[str] = []
        for a in asins + [None]:  # type: ignore[list-item]
            if a and len(" ".join(batch + [a])) <= 200:
                batch.append(a)
                continue
            if batch:
                raw = await self.run_report(REPORT_SQP, week[0], week[1],
                                            {"reportPeriod": "WEEK", "asin": " ".join(batch)})
                out += parse_sqp_report(json.loads(raw))
            batch = [a] if a else []
        return out

    async def sales_traffic_week(self, week: tuple[date, date]) -> list[dict]:
        raw = await self.run_report(REPORT_SALES_TRAFFIC, week[0], week[1],
                                    {"dateGranularity": "WEEK", "asinGranularity": "CHILD"})
        return parse_sales_traffic(json.loads(raw), week[0])

    def _listing_sync(self, asin: str) -> dict:
        from sp_api.api import ListingsItems
        api = ListingsItems(credentials=self.credentials, marketplace=self.marketplace, version="2021-08-01")
        res = api.search_listings_items(self.seller_id, marketplaceIds=[self.marketplace_id],
                                        identifiers=[asin], identifiersType="ASIN",
                                        includedData=["summaries", "attributes"])
        items = (res.payload or {}).get("items") or []
        if not items:
            raise LookupError(f"no listing found for ASIN {asin} under seller {self.seller_id[:4]}...")
        # Several SKUs can point at one ASIN (e.g. FBA + FBM): prefer a buyable one.
        def buyable(it):
            return any("BUYABLE" in (sm.get("status") or []) for sm in it.get("summaries") or [])
        return sorted(items, key=lambda it: not buyable(it))[0]

    async def listing(self, asin: str) -> dict[str, Any]:
        item = await asyncio.to_thread(self._listing_sync, asin)
        return parse_listing_item(item, self.marketplace_id)


def _amt(x: Any) -> float | None:
    if isinstance(x, dict):
        return x.get("amount")
    return x


def parse_sqp_report(doc: dict) -> list[dict]:
    rows = []
    for r in doc.get("dataByAsin", []):
        q, imp, clk = r.get("searchQueryData", {}), r.get("impressionData", {}), r.get("clickData", {})
        cart, pur = r.get("cartAddData", {}), r.get("purchaseData", {})
        rows.append(dict(
            asin=r["asin"], week_start_date=r["startDate"], search_query=q.get("searchQuery"),
            query_volume=q.get("searchQueryVolume"),
            total_impressions=imp.get("totalQueryImpressionCount"), asin_impressions=imp.get("asinImpressionCount"),
            impression_share=imp.get("asinImpressionShare"),
            total_clicks=clk.get("totalClickCount"), asin_clicks=clk.get("asinClickCount"),
            click_share=clk.get("asinClickShare"),
            asin_cart_adds=cart.get("asinCartAddCount"), cart_add_share=cart.get("asinCartAddShare"),
            asin_purchases=pur.get("asinPurchaseCount"), purchase_share=pur.get("asinPurchaseShare"),
            median_query_price=_amt(clk.get("totalMedianClickPrice")),
            median_asin_price=_amt(clk.get("asinMedianClickPrice")),
        ))
    return rows


def parse_sales_traffic(doc: dict, week_start: date) -> list[dict]:
    rows = []
    for r in doc.get("salesAndTrafficByAsin", []):
        s, t = r.get("salesByAsin", {}), r.get("trafficByAsin", {})
        rows.append(dict(
            asin=r.get("childAsin") or r.get("parentAsin"), week_start_date=week_start.isoformat(),
            sessions=t.get("sessions", 0), mobile_sessions=t.get("mobileAppSessions", 0),
            browser_sessions=t.get("browserSessions", 0), page_views=t.get("pageViews", 0),
            buy_box_pct=t.get("buyBoxPercentage"), units_ordered=s.get("unitsOrdered", 0),
            unit_session_pct=t.get("unitSessionPercentage"),
            ordered_product_sales=_amt(s.get("orderedProductSales")),
        ))
    return rows


# ---------------------------------------------------------------- Listings Items API
def _attr_values(attrs: dict, name: str, marketplace_id: str) -> list[str]:
    """Values of one listing attribute, preferring this marketplace and English."""
    vals = attrs.get(name) or []
    def ok(v):
        return v.get("marketplace_id") in (None, marketplace_id) and \
            str(v.get("language_tag") or "en_US").startswith("en")
    picked = [v for v in vals if ok(v)] or vals
    return [str(v["value"]).strip() for v in picked if v.get("value") not in (None, "")]


def parse_listing_item(item: dict, marketplace_id: str) -> dict[str, Any]:
    """Listings Items API item (includedData=summaries,attributes) -> PDP dict."""
    attrs = item.get("attributes") or {}
    summary = next((x for x in item.get("summaries") or [] if x.get("marketplaceId") == marketplace_id),
                   (item.get("summaries") or [{}])[0])
    title = (_attr_values(attrs, "item_name", marketplace_id) or [summary.get("itemName") or ""])[0]
    if not title:
        raise RuntimeError(f"listing {item.get('sku')} has no title (item_name)")
    price = None
    for p in attrs.get("list_price") or attrs.get("purchasable_offer") or []:
        v = p.get("value_with_tax") or p.get("value")
        if v is None and p.get("our_price"):
            v = (p["our_price"][0].get("schedule") or [{}])[0].get("value_with_tax")
        if v is not None:
            price = float(v)
            break
    keep = ("brand", "color", "material", "item_weight", "item_dimensions", "manufacturer_minimum_age",
            "manufacturer_maximum_age", "age_range_description", "target_audience_keyword", "safety_warning",
            "item_type_keyword", "care_instructions", "material_type_free", "item_package_weight",
            "item_package_dimensions", "cpsia_cautionary_statement", "special_feature", "number_of_items",
            "title_differentiation")
    raw = {k: attrs[k] for k in keep if k in attrs}
    return {
        "title": title,
        "bullets": _attr_values(attrs, "bullet_point", marketplace_id),
        "description": " ".join(_attr_values(attrs, "product_description", marketplace_id)) or None,
        "backend_keywords": " ".join(_attr_values(attrs, "generic_keyword", marketplace_id)) or None,
        "a_plus_text": None,  # A+ content needs the A+ Content API; not requested
        "item_highlights": " ".join(_attr_values(attrs, "title_differentiation", marketplace_id)) or None,
        "raw_attributes": {"sku": item.get("sku"), "asin": summary.get("asin"),
                           "status": summary.get("status"), **raw},
        "price_usd": price,
    }


# ---------------------------------------------------------------- orchestration
def load_fixture(asin: str) -> dict[str, Any]:
    path = FIXTURES / f"{asin}.json"
    if not path.exists():
        raise FileNotFoundError(f"no fixture for {asin} at {path}")
    return json.loads(path.read_text())


async def _upsert_sqp(ctx: RunContext, rows: list[dict]) -> int:
    async with ctx.engine.begin() as conn:
        asin_map = {r["asin"]: r["asin_id"] for r in await fetch_all(
            conn, "SELECT asin, asin_id FROM public.asins WHERE tenant_id = :t AND marketplace_id = :m", t=ctx.tenant_id, m=ctx.marketplace_id)}
        n = 0
        for r in rows:
            aid = asin_map.get(r["asin"])
            if not aid or not r.get("search_query"):
                continue
            row = {k: v for k, v in r.items() if k != "asin"}
            row["week_start_date"] = date.fromisoformat(str(row["week_start_date"])[:10])
            await insert(conn, "sp_api_sqp_weekly", {"tenant_id": ctx.tenant_id, "asin_id": aid, **row},
                         on_conflict="ON CONFLICT (asin_id, week_start_date, search_query) DO UPDATE SET " +
                         ", ".join(f"{c} = EXCLUDED.{c}" for c in row if c not in ("week_start_date", "search_query")))
            n += 1
    ctx.bump("sp_api_sqp_weekly", n)
    return n


async def _upsert_traffic(ctx: RunContext, rows: list[dict], asin_filter: str | None = None) -> int:
    async with ctx.engine.begin() as conn:
        asin_map = {r["asin"]: r["asin_id"] for r in await fetch_all(
            conn, "SELECT asin, asin_id FROM public.asins WHERE tenant_id = :t AND marketplace_id = :m", t=ctx.tenant_id, m=ctx.marketplace_id)}
        n = 0
        for r in rows:
            a = r.get("asin", asin_filter)
            aid = asin_map.get(a)
            if not aid:
                continue
            row = {k: v for k, v in r.items() if k != "asin"}
            row["week_start_date"] = date.fromisoformat(str(row["week_start_date"])[:10])
            await insert(conn, "sp_api_traffic_weekly", {"tenant_id": ctx.tenant_id, "asin_id": aid, **row},
                         on_conflict="ON CONFLICT (asin_id, week_start_date) DO UPDATE SET " +
                         ", ".join(f"{c} = EXCLUDED.{c}" for c in row if c != "week_start_date"))
            n += 1
    ctx.bump("sp_api_traffic_weekly", n)
    return n


async def _latest_manual_snapshot(ctx: RunContext) -> dict | None:
    async with ctx.engine.begin() as conn:
        return await fetch_one(conn, """
            SELECT s.*, EXISTS (SELECT 1 FROM public.lexical_lint_results l
                                JOIN public.pipeline_runs r USING (run_id)
                                WHERE l.snapshot_id = s.snapshot_id AND r.status = 'completed') AS already_analysed
            FROM public.pdp_snapshots s
            WHERE s.asin_id = :a AND s.source_type = 'manual'
            ORDER BY s.captured_at DESC LIMIT 1""", a=ctx.asin_id)


async def run_layer1a(ctx: RunContext) -> bool:
    """Returns False when the hash gate says the PDP is unchanged (run should stop)."""
    s = ctx.settings
    connection = None
    if s.INGEST_MODE == "sp_api":
        from app.sp_api_connections import load_sp_api_connection
        connection = await load_sp_api_connection(ctx.engine, s, ctx.tenant_id, ctx.marketplace_id)
    fixture = load_fixture(ctx.asin) if s.INGEST_MODE == "fixture" else None

    # --- 1-3 (manual): reuse the snapshot your team submitted; no new snapshot row
    if s.INGEST_MODE == "manual":
        snap = await _latest_manual_snapshot(ctx)
        if not snap:
            raise LookupError(f"no listing text submitted for {ctx.asin}; POST /asins/{ctx.asin}/listing first")
        if ctx.run_mode == "phase2_weekly_delta" and snap["already_analysed"]:
            log.info("hash gate: %s manual listing already analysed, skipping LLM layers", ctx.asin)
            return False
        ctx.snapshot_id = snap["snapshot_id"]
        pdp = {k: snap[k] for k in ("title", "bullets", "description", "backend_keywords", "a_plus_text",
                                     "raw_attributes", "price_usd")}
        pdp["price_usd"] = float(pdp["price_usd"]) if pdp["price_usd"] is not None else None
        ctx.pdp = pdp
    else:
        # --- 1. PDP copy
        if fixture:
            pdp, source = dict(fixture["pdp"]), "fixture"
        else:  # sp_api
            pdp, source = await SPAPIClient(s, connection).listing(ctx.asin), "sp_api_listings"
        pdp.setdefault("bullets", [])
        h = content_hash(pdp)

        # --- 2. hash-diff gate
        async with ctx.engine.begin() as conn:
            prev = await fetch_one(conn, """SELECT snapshot_id, content_hash FROM public.pdp_snapshots
                                            WHERE asin_id = :a ORDER BY captured_at DESC LIMIT 1""", a=ctx.asin_id)
        if ctx.run_mode == "phase2_weekly_delta" and prev and prev["content_hash"] == h:
            log.info("hash gate: %s unchanged (%s), skipping LLM layers", ctx.asin, h[:12])
            return False

        # --- 3. snapshot
        async with ctx.engine.begin() as conn:
            ctx.snapshot_id = await insert(conn, "pdp_snapshots", {
                "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id, "source_type": source, "content_hash": h,
                "title": pdp["title"], "item_highlights": pdp.get("item_highlights"),
                "bullets": list(pdp["bullets"]), "description": pdp.get("description"),
                "backend_keywords": pdp.get("backend_keywords"), "a_plus_text": pdp.get("a_plus_text"),
                "raw_attributes": pdp.get("raw_attributes") or {}, "price_usd": pdp.get("price_usd"),
                "coupon_pct": pdp.get("coupon_pct"), "star_rating": pdp.get("star_rating"),
                "review_count": pdp.get("review_count"), "bsr_rank": pdp.get("bsr_rank"),
                "bsr_category": pdp.get("bsr_category"),
            }, returning="snapshot_id")
        ctx.pdp = pdp
        ctx.bump("pdp_snapshots", 1)

    # --- 4. SQP (brand-wide), traffic, SERP, reviews
    if fixture:
        sqp_rows = json.loads((FIXTURES / "brand_sqp.json").read_text())["rows"]
        await _upsert_sqp(ctx, sqp_rows)
        await _upsert_traffic(ctx, [{"asin": ctx.asin, **t} for t in fixture.get("traffic_weekly", [])])
        serp, reviews = fixture.get("serp", []), fixture.get("reviews_qa", [])
    elif s.INGEST_MODE == "sp_api":
        client = SPAPIClient(s, connection)
        week = last_full_week()
        async with ctx.engine.begin() as conn:
            asins = [r["asin"] for r in await fetch_all(
                conn, "SELECT asin FROM public.asins WHERE tenant_id=:t AND marketplace_id=:m AND is_monitored AND NOT is_competitor",
                t=ctx.tenant_id, m=ctx.marketplace_id)]
        await _upsert_sqp(ctx, await client.sqp_week(asins, week))
        await _upsert_traffic(ctx, await client.sales_traffic_week(week))
        serp, reviews = [], []
    else:  # manual: no Amazon data pulled; earlier SP-API rows (if any) are still used below
        serp, reviews = [], []

    async with ctx.engine.begin() as conn:
        for r in serp:
            delta = None
            if pdp.get("price_usd") and r.get("serp_median_price"):
                delta = round((pdp["price_usd"] - r["serp_median_price"]) / r["serp_median_price"], 4)
            await insert(conn, "serp_snapshots", {"tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                                                  "price_delta_pct": delta, **r})
        ctx.bump("serp_snapshots", len(serp))
        n = 0
        for r in reviews:
            await insert(conn, "customer_reviews_qa", {
                "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id, **r,
                "posted_at": date.fromisoformat(r["posted_at"]) if r.get("posted_at") else None},
                on_conflict="ON CONFLICT (asin_id, source_type, external_id) DO NOTHING")
            n += 1
        ctx.bump("customer_reviews_qa", n)

        # latest week of SQP for this ASIN, used by later layers
        ctx.sqp = await fetch_all(conn, """
            SELECT * FROM public.sp_api_sqp_weekly
            WHERE asin_id = :a AND week_start_date = (SELECT max(week_start_date) FROM public.sp_api_sqp_weekly WHERE asin_id = :a)
            ORDER BY query_volume DESC NULLS LAST LIMIT :n""", a=ctx.asin_id, n=s.TOP_SQP_QUERIES)
    return True
