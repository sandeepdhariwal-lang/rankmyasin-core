"""Gold-set check: how often does the engine agree with the brand owner about which searches fit a product?

The owner judges real search queries (from Search Query Performance) as E (exact), S (substitute) or
N (not relevant), plus what the buyer needs to see. The engine labels the same queries with its ESCI
labeller (Layer 3A). Engine labels map to the owner's scale: E->E, S->S, C/I->N, and a material mismatch -> N.

The check reads only: it does not write pecos_esci_scores and never calls Amazon. It records one
gold_eval_runs row so agreement can be tracked release by release.
"""
from __future__ import annotations

import logging
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import get_settings
from app.context import RunContext
from app.db import fetch_all, fetch_one, insert
from app.finops import FinOpsLedger
from app.llm import LLMGateway, cosine

log = logging.getLogger(__name__)

FIT_FROM_ESCI = {"E": "E", "S": "S", "C": "N", "I": "N"}


def owner_fit(esci: str, material_conflict: bool) -> str:
    """ESCI follows Amazon's definition, where another material is a Substitute. The owner's fit is stricter:
    a product in another material is not relevant to this buyer (gold set, 19 Dec 2026)."""
    if material_conflict and esci in ("E", "S"):
        return "N"
    return FIT_FROM_ESCI[esci]


def score(gold: list[dict], labels: dict[str, dict]) -> dict[str, Any]:
    """gold: [{search_query, fit, need}], labels: query -> {esci_label, material_conflict, confidence, rationale}."""
    rows, confusion = [], {}
    agree = scored = 0
    for g in gold:
        lab = labels.get(g["search_query"])
        if not lab:
            engine_fit = None
        elif lab.get("fit"):
            engine_fit = lab["fit"]  # owner-scale fit from app.intent_fit
        else:
            engine_fit = owner_fit(lab["esci_label"], bool(lab.get("material_conflict")))
        if engine_fit is not None:
            scored += 1
            agree += engine_fit == g["fit"]
            key = f"{g['fit']}>{engine_fit}"
            confusion[key] = confusion.get(key, 0) + 1
        rows.append({"search_query": g["search_query"], "gold_fit": g["fit"], "gold_need": g.get("need"),
                     "engine_esci": lab["esci_label"] if lab else None, "engine_fit": engine_fit,
                     "agree": engine_fit == g["fit"] if engine_fit else None,
                     "confidence": lab.get("confidence") if lab else None,
                     "rationale": lab.get("rationale") if lab else None,
                     "fit_reason": lab.get("fit_reason") if lab else None})
    return {"n": len(gold), "scored": scored, "agree": agree,
            "agreement": round(agree / scored, 3) if scored else None,
            "confusion": dict(sorted(confusion.items())), "rows": rows}


async def label_queries(engine: AsyncEngine, redis: Redis, a: dict, live: dict, queries: list[str],
                        run_mode: str = "gold_eval", budget_usd: float | None = None) -> dict[str, Any]:
    """Label queries as the engine would today on the live listing: entities (1C), intents (2B), ESCI (3A), owner fit.

    a: {asin_id, tenant_id, asin, brand_name}. live: {"current": {title, bullets, description, ...},
    "attributes": raw listing attributes} from SP-API. Returns {run_id, labels, intents, entities}."""
    from app.analysis import extract_entities
    from app.intent_fit import intent_fit
    from app.layers.layer1_ner import facts_from_raw
    from app.layers.layer2_mining import run_layer2b
    from app.layers.layer3_semantics import SIM_THRESHOLDS, _conflicts, _embed_with_cache, esci_label

    s = get_settings()
    async with engine.begin() as conn:
        fact_rows = await fetch_all(conn, """SELECT l.claim_text FROM public.seller_fact_lines l
                                             JOIN public.seller_fact_sheets s USING (fact_sheet_id)
                                             WHERE s.asin_id=:a AND s.tenant_id=:t AND s.is_current""",
                                    a=a["asin_id"], t=a["tenant_id"])
        run_id = await insert(conn, "pipeline_runs", {"tenant_id": a["tenant_id"], "asin_id": a["asin_id"],
                                                      "run_mode": run_mode, "status": "running",
                                                      "triggered_by": run_mode}, returning="run_id")
    ledger = FinOpsLedger(engine, run_id, a["tenant_id"], budget_usd=budget_usd)
    ctx = RunContext(engine=engine, settings=s, redis=redis, ledger=ledger, llm=LLMGateway(ledger),
                     tenant_id=a["tenant_id"], asin_id=a["asin_id"], asin=a["asin"], run_id=run_id,
                     run_mode=run_mode)
    cur = live.get("current") or {}
    ctx.pdp = {"title": cur.get("title") or "", "bullets": list(cur.get("bullets") or []),
               "item_highlights": cur.get("item_highlights"), "description": cur.get("description"),
               "backend_keywords": cur.get("backend_keywords"), "a_plus_text": None,
               "raw_attributes": live.get("attributes") or {}, "price_usd": None}
    facts_low = "\n".join(r["claim_text"] or "" for r in fact_rows).lower()
    coo = (live.get("attributes") or {}).get("country_of_origin") or []
    country = coo[0].get("value") if coo and isinstance(coo[0], dict) else None
    ctx.sqp = [{"search_query": q, "week_start_date": None} for q in queries]
    status = "failed"
    try:
        facts = facts_from_raw(ctx.pdp["raw_attributes"], s.MARKETPLACE_ID)
        ctx.entities = await extract_entities(ctx.llm, s, ctx.pdp, facts or None)
        await run_layer2b(ctx)  # intent facets: Redis, then Postgres cache, then the model
        pdp_doc = ctx.pdp["title"] + "\n" + "\n".join(ctx.pdp["bullets"])
        vecs = await _embed_with_cache(ctx, [("pdp", f"{ctx.asin}:pdp", pdp_doc)]
                                       + [("search_query", q.lower(), q.lower()) for q in queries])
        pv = vecs[f"{ctx.asin}:pdp"]
        th = SIM_THRESHOLDS["live" if ctx.llm.live else "fixture"]
        pdp_low = ctx.pdp_text().lower()
        labels = {}
        for q in queries:
            sim = cosine(vecs[q.lower()], pv)
            intent = ctx.intents.get(q, {})
            label, conf, why = esci_label(sim, intent, ctx.entities, pdp_low, th)
            labels[q] = {"esci_label": label, "confidence": round(conf, 3), "rationale": why,
                         "cosine_similarity": round(sim, 4),
                         "material_conflict": any(c.startswith("material:")
                                                  for c in _conflicts(intent, ctx.entities, pdp_low))}
            labels[q]["fit"], labels[q]["fit_reason"] = intent_fit(intent, label, ctx.entities, pdp_low,
                                                                   own_brand=a["brand_name"], country_of_origin=country,
                                                                   facts_low=facts_low)
        status = "completed"
        return {"run_id": run_id, "labels": labels, "intents": ctx.intents, "entities": ctx.entities}
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE public.pipeline_runs SET status=:s, completed_at=now() WHERE run_id=:r"),
                               {"s": status, "r": run_id})
        await ledger.rollup()


async def asin_with_brand(engine: AsyncEngine, asin: str) -> dict[str, Any]:
    async with engine.begin() as conn:
        a = await fetch_one(conn, """SELECT a.asin_id, a.tenant_id, a.asin, t.brand_name FROM public.asins a
                                     JOIN public.tenants t USING (tenant_id) WHERE a.asin=:a""", a=asin)
    if not a:
        raise LookupError(f"ASIN {asin} not found")
    return a


async def run_gold_eval(engine: AsyncEngine, redis: Redis, asin: str, live: dict,
                        budget_usd: float | None = None) -> dict[str, Any]:
    """Score today's engine on every query the owner has judged for this ASIN, and record the run."""
    from app.intentgraph_run import ENGINE_RELEASE

    a = await asin_with_brand(engine, asin)
    async with engine.begin() as conn:
        gold = await fetch_all(conn, """SELECT search_query, fit, need FROM public.gold_judgments
                                         WHERE asin_id=:a ORDER BY batch, search_query""", a=a["asin_id"])
    if not gold:
        raise LookupError(f"no gold judgments for {asin}")
    out = await label_queries(engine, redis, a, live, [g["search_query"] for g in gold], budget_usd=budget_usd)
    result = score([dict(g) for g in gold], out["labels"])
    for r in result["rows"]:
        r["intent"] = out["intents"].get(r["search_query"], {})
    result["entities"] = {k: out["entities"].get(k) for k in ("materials", "excluded_materials", "age_guidance")}
    async with engine.begin() as conn:
        eval_id = await insert(conn, "gold_eval_runs", {
            "tenant_id": a["tenant_id"], "asin_id": a["asin_id"], "pipeline_run_id": out["run_id"],
            "engine_release": ENGINE_RELEASE, "n_judged": result["n"], "n_scored": result["scored"],
            "n_agree": result["agree"], "agreement": result["agreement"], "result": result},
            returning="eval_id")
    return {"eval_id": str(eval_id), "asin": asin, "engine_release": ENGINE_RELEASE, **result}
