"""Build one saved IntentGraph run for an ASIN: the intents, their gaps, and the ratios we can ground.

Pure function over data the caller loads (SQP rows, product-type schema, live attributes, listing text),
so the same inputs always give the same JSON. Ratios that need data we don't have yet (fact-to-schema
mapping, node baseline, PPC drag) are returned as None, never estimated.
"""
from __future__ import annotations

from dataclasses import asdict

from app.attribute_gaps import Query, analyse

ENGINE_RELEASE = "v0.2.0-dev"


def _share_totals(rows: list[dict]) -> tuple[float, float, float, float]:
    """Sum ASIN and market clicks and purchases. Market purchases come from purchase_share = asin / market.
    SQP stores shares as percentages (0-100)."""
    ac = sum(float(r.get("asin_clicks") or 0) for r in rows)
    tc = sum(float(r.get("total_clicks") or 0) for r in rows)
    ap = sum(float(r.get("asin_purchases") or 0) for r in rows)
    tp = 0.0
    for r in rows:
        share = float(r.get("purchase_share") or 0)
        if share > 0:
            tp += float(r.get("asin_purchases") or 0) / (share / 100)
    return ac, tc, ap, tp


def funnel_yield(rows: list[dict]) -> float | None:
    """Purchase share divided by click share over a group of queries (1.0 = converts at market rate)."""
    ac, tc, ap, tp = _share_totals(rows)
    if tc <= 0 or tp <= 0 or ac <= 0:
        return None
    return round((ap / tp) / (ac / tc), 4)


def build_run(sqp_rows: list[dict], schema_props: dict, attrs: dict, text: str) -> dict:
    """sqp_rows: every loaded SQP row for the ASIN (all weeks). The graph uses the latest week."""
    weeks = sorted({str(r["week_start_date"]) for r in sqp_rows})
    latest = [r for r in sqp_rows if weeks and str(r["week_start_date"]) == weeks[-1]]
    queries = [Query(r["search_query"], int(r.get("query_volume") or 0), int(r.get("asin_impressions") or 0),
                     int(r.get("asin_purchases") or 0)) for r in latest]
    result = analyse(queries, schema_props, attrs, text)
    intents = [asdict(r) for r in result["intents"]]

    fix_q = {q for r in intents if r["action"] == "fix" for q in r["queries"]}
    ok_q = {q for r in intents if r["action"] == "ok" for q in r["queries"]} - fix_q
    grounded = [r for r in latest if r["search_query"] in ok_q]
    ungrounded = [r for r in latest if r["search_query"] in fix_q]

    payload = {
        "engine_release": ENGINE_RELEASE,
        "sqp_week": weeks[-1] if weeks else None,
        "queries": len(latest),
        "total_volume": result["total_volume"],
        "intents": intents,
        "hygiene": result["hygiene"],
        "grounded_queries": sorted(ok_q),
        "ungrounded_queries": sorted(fix_q),
        "not_computed": {
            "fact_to_schema": "needs each fact line mapped to an attribute (next step)",
            "node_baseline": "browse-node baseline not built yet",
            "preventable_ppc_drag": "needs ad data the product does not have",
        },
    }
    return {
        "payload": payload,
        "sqp_weeks_loaded": len(weeks),
        "sqp_first_week": weeks[0] if weeks else None,
        "sqp_last_week": weeks[-1] if weeks else None,
        "grounded_funnel_yield": funnel_yield(grounded),
        "ungrounded_funnel_yield": funnel_yield(ungrounded),
    }
