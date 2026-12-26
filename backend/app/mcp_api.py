"""Read-only RankMyASIN MCP tools for the authenticated HippoToys tenant."""
from __future__ import annotations

from datetime import date
from typing import Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import text

mcp_server = FastMCP("RankMyASIN", stateless_http=True, json_response=True, host="0.0.0.0")

_engine = None
_tenant_id = None

MARKETPLACES = {
    "US": {"marketplace_id": "ATVPDKIKX0DER", "region": "na", "currency": "USD"},
    "UK": {"marketplace_id": "A1F83G8C2ARO7P", "region": "eu", "currency": "GBP"},
    "DE": {"marketplace_id": "A1PA6795UKMFR9", "region": "eu", "currency": "EUR"},
    "AU": {"marketplace_id": "A39IBJ37TRP1C6", "region": "fe", "currency": "AUD"},
}


def configure_runtime(engine: Any, tenant_id: Any) -> None:
    """Bind the process-local database and tenant after the API lifespan starts."""
    global _engine, _tenant_id
    _engine, _tenant_id = engine, tenant_id


def _marketplace(code: str) -> dict[str, str]:
    code = code.strip().upper()
    if code not in MARKETPLACES:
        raise ValueError("marketplace must be one of US, UK, DE, AU")
    return MARKETPLACES[code]


def _ready() -> None:
    if _engine is None or _tenant_id is None:
        raise RuntimeError("RankMyASIN MCP runtime is not ready")


@mcp_server.tool()
async def get_marketplaces() -> dict[str, Any]:
    """List the four supported marketplaces and whether this tenant has an active SP-API connection."""
    _ready()
    async with _engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT marketplace_code, status, authorized_at, last_verified_at
            FROM public.sp_api_connections
            WHERE tenant_id = :tenant_id
            ORDER BY marketplace_code
        """), {"tenant_id": _tenant_id})
        rows = {r["marketplace_code"]: dict(r) for r in result.mappings().all()}
    return {
        "marketplaces": [
            {
                "code": code,
                **meta,
                "connection_status": rows.get(code, {}).get("status", "not_connected"),
                "authorized_at": rows.get(code, {}).get("authorized_at"),
                "last_verified_at": rows.get(code, {}).get("last_verified_at"),
            }
            for code, meta in MARKETPLACES.items()
        ]
    }


@mcp_server.tool()
async def list_asins(marketplace: str = "US", monitored_only: bool = True) -> dict[str, Any]:
    """List this tenant's ASINs for one marketplace. Does not expose seller credentials."""
    _ready()
    mp = _marketplace(marketplace)
    async with _engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT asin, parent_asin, sku, product_group, is_competitor, is_monitored
            FROM public.asins
            WHERE tenant_id = :tenant_id AND marketplace_id = :marketplace_id
              AND (:monitored_only = false OR is_monitored = true)
            ORDER BY is_competitor, asin
        """), {"tenant_id": _tenant_id, "marketplace_id": mp["marketplace_id"],
               "monitored_only": monitored_only})
        rows = [dict(r) for r in result.mappings().all()]
    return {"marketplace": marketplace.upper(), "count": len(rows), "asins": rows}


@mcp_server.tool()
async def get_sales_traffic_summary(
    marketplace: str = "US",
    start_date: str | None = None,
    end_date: str | None = None,
    asin: str | None = None,
) -> dict[str, Any]:
    """Summarize weekly Seller Central sales and traffic for this tenant and marketplace."""
    _ready()
    mp = _marketplace(marketplace)
    start = date.fromisoformat(start_date) if start_date else None
    end = date.fromisoformat(end_date) if end_date else None
    if start and end and start > end:
        raise ValueError("start_date must be on or before end_date")
    async with _engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT a.asin, t.week_start_date,
                   SUM(t.sessions) AS sessions,
                   SUM(t.page_views) AS page_views,
                   SUM(t.units_ordered) AS units_ordered,
                   SUM(t.ordered_product_sales) AS ordered_product_sales,
                   AVG(t.unit_session_pct) AS unit_session_pct,
                   AVG(t.buy_box_pct) AS buy_box_pct
            FROM public.sp_api_traffic_weekly t
            JOIN public.asins a ON a.asin_id = t.asin_id
            WHERE t.tenant_id = :tenant_id AND a.marketplace_id = :marketplace_id
              AND (CAST(:start_date AS date) IS NULL OR t.week_start_date >= CAST(:start_date AS date))
              AND (CAST(:end_date AS date) IS NULL OR t.week_start_date <= CAST(:end_date AS date))
              AND (CAST(:asin AS text) IS NULL OR a.asin = CAST(:asin AS text))
            GROUP BY a.asin, t.week_start_date
            ORDER BY t.week_start_date DESC, a.asin
            LIMIT 500
        """), {"tenant_id": _tenant_id, "marketplace_id": mp["marketplace_id"],
               "start_date": start, "end_date": end, "asin": asin.upper() if asin else None})
        rows = [dict(r) for r in result.mappings().all()]
    return {"marketplace": marketplace.upper(), "currency": mp["currency"],
            "rows_returned": len(rows), "weekly_data": rows}


@mcp_server.tool()
async def get_search_query_performance(
    marketplace: str = "US",
    asin: str | None = None,
    week_start_date: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Return Brand Analytics Search Query Performance rows for a marketplace and optional ASIN/week."""
    _ready()
    mp = _marketplace(marketplace)
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    week = date.fromisoformat(week_start_date) if week_start_date else None
    async with _engine.begin() as conn:
        result = await conn.execute(text("""
            SELECT a.asin, q.week_start_date, q.search_query, q.query_volume,
                   q.total_impressions, q.asin_impressions, q.impression_share,
                   q.total_clicks, q.asin_clicks, q.click_share,
                   q.asin_cart_adds, q.cart_add_share, q.asin_purchases,
                   q.purchase_share, q.median_query_price, q.median_asin_price
            FROM public.sp_api_sqp_weekly q
            JOIN public.asins a ON a.asin_id = q.asin_id
            WHERE q.tenant_id = :tenant_id AND a.marketplace_id = :marketplace_id
              AND (CAST(:asin AS text) IS NULL OR a.asin = CAST(:asin AS text))
              AND (CAST(:week AS date) IS NULL OR q.week_start_date = CAST(:week AS date))
            ORDER BY q.week_start_date DESC, q.query_volume DESC NULLS LAST
            LIMIT :limit
        """), {"tenant_id": _tenant_id, "marketplace_id": mp["marketplace_id"],
               "asin": asin.upper() if asin else None, "week": week, "limit": limit})
        rows = [dict(r) for r in result.mappings().all()]
    return {"marketplace": marketplace.upper(), "rows_returned": len(rows), "search_queries": rows}
