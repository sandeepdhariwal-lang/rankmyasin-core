"""Layer 1A: ingestion + SHA-256 hash-diff gate.

Sources:
  * SP-API reports (python-amazon-sp-api, run in threads since the SDK is sync):
      GET_MERCHANT_LISTINGS_ALL_DATA, GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT,
      GET_SALES_AND_TRAFFIC_REPORT (child-ASIN granularity, weekly)
  * Public PDP fetch (fallback for listing copy the reports don't carry)
  * Fixture files in app/fixtures (INGEST_MODE=fixture)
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
HASH_FIELDS = ("title", "bullets", "description", "backend_keywords", "a_plus_text")


def _canon(s: str | None) -> str:
    s = unicodedata.normalize("NFC", html.unescape(s or ""))
    return re.sub(r"\s+", " ", s).strip()


def content_hash(pdp: dict[str, Any]) -> str:
    """SHA-256 over canonical (title + bullets + description + backend_keywords + a_plus_text).
    Whitespace/entity differences don't change the hash; bullet order does."""
    parts = [
        _canon(pdp.get("title")),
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
    def __init__(self, settings):
        from sp_api.base import Marketplaces
        self.credentials = dict(
            refresh_token=settings.SP_API_REFRESH_TOKEN.get_secret_value(),
            lwa_app_id=settings.SP_API_CLIENT_ID.get_secret_value(),
            lwa_client_secret=settings.SP_API_CLIENT_SECRET.get_secret_value(),
        )
        self.marketplace = Marketplaces.US
        self.marketplace_id = settings.MARKETPLACE_ID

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


# ---------------------------------------------------------------- public PDP fetch
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _strip_tags(s: str) -> str:
    return _canon(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", s)))


def parse_public_pdp(page: str) -> dict[str, Any]:
    def grab(pattern: str) -> str | None:
        m = re.search(pattern, page, re.S | re.I)
        return _strip_tags(m.group(1)) if m else None

    if "validateCaptcha" in page or "Robot Check" in page:
        raise RuntimeError("Amazon returned a bot check; public fetch unavailable for this request")
    title = grab(r'id="productTitle"[^>]*>(.*?)</span>')
    if not title:
        raise RuntimeError("could not find productTitle on PDP")
    bullets_block = re.search(r'id="feature-bullets".*?<ul[^>]*>(.*?)</ul>', page, re.S | re.I)
    bullets = [b for b in (_strip_tags(x) for x in re.findall(r"<li[^>]*>(.*?)</li>", bullets_block.group(1), re.S))
               if b] if bullets_block else []
    rating = grab(r'id="acrPopover"[^>]*title="([\d.]+)')
    reviews = grab(r'id="acrCustomerReviewText"[^>]*>([\d,]+)')
    price = grab(r'class="a-offscreen">\$([\d.,]+)<')
    return {
        "title": title, "bullets": bullets,
        "description": grab(r'id="productDescription"[^>]*>(.*?)</div>'),
        "backend_keywords": None,  # not public; comes from Seller Central / listings API
        "a_plus_text": grab(r'id="aplus"[^>]*>(.*?)<div id="aplus_feature_div_end'),
        "raw_attributes": {},
        "price_usd": float(price.replace(",", "")) if price else None,
        "star_rating": float(rating) if rating else None,
        "review_count": int(reviews.replace(",", "")) if reviews else None,
    }


async def fetch_public_pdp(asin: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                 headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"}) as http:
        r = await http.get(f"https://www.amazon.com/dp/{asin}")
        r.raise_for_status()
        return parse_public_pdp(r.text)


# ---------------------------------------------------------------- orchestration
def load_fixture(asin: str) -> dict[str, Any]:
    path = FIXTURES / f"{asin}.json"
    if not path.exists():
        raise FileNotFoundError(f"no fixture for {asin} at {path}")
    return json.loads(path.read_text())


async def _upsert_sqp(ctx: RunContext, rows: list[dict]) -> int:
    async with ctx.engine.begin() as conn:
        asin_map = {r["asin"]: r["asin_id"] for r in await fetch_all(
            conn, "SELECT asin, asin_id FROM public.asins WHERE tenant_id = :t", t=ctx.tenant_id)}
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
            conn, "SELECT asin, asin_id FROM public.asins WHERE tenant_id = :t", t=ctx.tenant_id)}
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


async def run_layer1a(ctx: RunContext) -> bool:
    """Returns False when the hash gate says the PDP is unchanged (run should stop)."""
    s = ctx.settings
    fixture = load_fixture(ctx.asin) if s.INGEST_MODE == "fixture" else None

    # --- 1. PDP copy
    if fixture:
        pdp, source = dict(fixture["pdp"]), "fixture"
    else:
        pdp, source = await fetch_public_pdp(ctx.asin), "public_pdp"
        if s.INGEST_MODE == "sp_api":
            source = "sp_api+public_pdp"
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
            "title": pdp["title"], "bullets": list(pdp["bullets"]), "description": pdp.get("description"),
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
        client = SPAPIClient(s)
        week = last_full_week()
        async with ctx.engine.begin() as conn:
            asins = [r["asin"] for r in await fetch_all(
                conn, "SELECT asin FROM public.asins WHERE tenant_id=:t AND is_monitored AND NOT is_competitor",
                t=ctx.tenant_id)]
        await _upsert_sqp(ctx, await client.sqp_week(asins, week))
        await _upsert_traffic(ctx, await client.sales_traffic_week(week))
        serp, reviews = [], []
    else:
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
