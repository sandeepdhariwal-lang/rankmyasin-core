"""Free tier: a report for ANY ASIN from public catalog data (official SP-API), benchmarked
against the top competitors for its main keyword.

Flow: catalog (target + competitors + prices) -> one shared Rufus question set built from the target ->
per-ASIN analysis (lint, entities, catalog cross-checks, COSMO, Rufus; cached 7 days by content hash) ->
target-only extras (75/125 title fix, image review) -> report JSON stored on free_reports.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import statistics
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app import analysis as A
from app.config import get_settings
from app.db import fetch_one, insert
from app.finops import FinOpsLedger
from app.layers.catalog import (CatalogClient, find_competitors, keywords_from_title, parse_catalog_item)
from app.layers.layer1_ingest import content_hash
from app.layers.layer1_linter import STOPWORDS
from app.llm import LLMGateway

log = logging.getLogger(__name__)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "catalog"


# ------------------------------------------------------------------ data source
class FixtureCatalogClient:
    """INGEST_MODE=fixture: catalog payloads from app/fixtures/catalog (no network)."""

    def __init__(self, marketplace_id: str):
        self.marketplace_id, self.calls = marketplace_id, 0

    def get_item(self, asin: str) -> dict:
        self.calls += 1
        return parse_catalog_item(json.loads((FIXTURES / f"{asin}.json").read_text()), self.marketplace_id)

    def search(self, keywords: str, limit: int = 20) -> list[dict]:
        self.calls += 1
        return json.loads((FIXTURES / "_search.json").read_text())[:limit]

    def offers(self, asins: list[str]) -> dict[str, dict]:
        self.calls += 1
        p = json.loads((FIXTURES / "_offers.json").read_text())
        return {a: p[a] for a in asins if a in p}


def _client(s, marketplace_id: str, connection=None):
    if s.INGEST_MODE == "fixture":
        return FixtureCatalogClient(marketplace_id)
    return CatalogClient(s, marketplace_id, connection=connection)


# ------------------------------------------------------------------ helpers
def analysis_key(item: dict) -> str:
    facts = {k: v for k, v in item["facts"].items() if k not in ("sales_ranks", "list_price", "image_count")}
    return hashlib.sha256((content_hash(item["pdp"]) + json.dumps(facts, sort_keys=True, default=str))
                          .encode()).hexdigest()


def market_vocabulary(target: dict, comps: list[dict], min_titles: int = 2) -> list[str]:
    """Words the target shares with >= min_titles competitor titles: the category's own language,
    used as protected words for the title fix when no search-query data exists (free tier)."""
    def words(t: str) -> set[str]:
        return {w for w in re.findall(r"[a-z]+", (t or "").lower()) if len(w) > 2 and w not in STOPWORDS}
    tw = words(target["pdp"]["title"])
    c = Counter(w for it in comps for w in words(it["pdp"]["title"]))
    return sorted(w for w in tw if c[w] >= min_titles)


async def _cached(engine: AsyncEngine, s, item: dict, qsid: str) -> dict | None:
    async with engine.begin() as conn:
        row = await fetch_one(conn, """SELECT analysis FROM public.free_asin_analyses
            WHERE asin=:a AND marketplace_id=:m AND content_hash=:h AND analyzer_version=:v AND question_set_id=:q
              AND created_at > now() - make_interval(days => :d)""",
                              a=item["asin"], m=item["marketplace_id"], h=analysis_key(item),
                              v=s.ANALYZER_VERSION, q=qsid, d=s.FREE_CACHE_DAYS)
    return row["analysis"] if row else None


def _child(llm: LLMGateway) -> LLMGateway:
    """Same client and concurrency limit, separate cost counter (for per-ASIN cost under asyncio.gather)."""
    p = llm.ledger
    g = LLMGateway.__new__(LLMGateway)
    g.__dict__.update(llm.__dict__)
    g.ledger = FinOpsLedger(p.engine, p.run_id, p.tenant_id, free_report_id=p.free_report_id)
    return g


async def analyze_asin(engine: AsyncEngine, s, llm: LLMGateway, item: dict, questions: list[dict], qsid: str,
                       ents: dict | None = None) -> dict:
    """lint + entities + cross-checks + COSMO + Rufus for one ASIN, with a 7-day content-hash cache."""
    if (hit := await _cached(engine, s, item, qsid)) is not None:
        return {**hit, "cache_hit": True, "cost_usd": 0.0}
    pdp, facts = item["pdp"], item["facts"]
    llm = _child(llm)
    before = 0.0
    lint = A.lint_dicts(pdp)
    ents = ents or await A.extract_entities(llm, s, pdp, facts, sub_layer="F1C")
    checks = A.catalog_crosschecks(pdp, facts, ents)
    cosmo, rufus = await asyncio.gather(
        A.cosmo_critic(llm, s, pdp, facts, [], [], sub_layer="F3B", model=s.FLASH_MODEL),
        A.rufus_answers(llm, s, pdp, facts, questions, sub_layer="F4B"))
    feats = {"lint_compliance": A.lint_score(lint), "entity_completeness": A.entity_score(ents),
             "cosmo_coverage": A.cosmo_score(cosmo), "rufus_answerability": A.rufus_coverage(rufus),
             "catalog_consistency": A.consistency_score(checks), "image_coverage": None}
    out = {"asin": item["asin"], "lint": lint, "entities": ents, "crosschecks": checks, "cosmo": cosmo,
           "rufus": rufus, "features": feats, "text_score": A.readiness(feats, lint)}
    cost = round(llm.ledger.total_cost - before, 6)
    async with engine.begin() as conn:
        await insert(conn, "free_asin_analyses", {
            "asin": item["asin"], "marketplace_id": item["marketplace_id"], "content_hash": analysis_key(item),
            "analyzer_version": s.ANALYZER_VERSION, "question_set_id": qsid,
            "catalog": {"pdp": pdp, "facts": facts}, "analysis": out, "cost_usd": cost},
            on_conflict="ON CONFLICT (asin, marketplace_id, content_hash, analyzer_version, question_set_id) DO NOTHING")
    return {**out, "cache_hit": False, "cost_usd": cost}


def _bench_row(item: dict, an: dict, price: dict | None, cat_q: set[str]) -> dict:
    rufus = [r for r in an["rufus"] if r["buyer_question"] in cat_q]
    must = [r for r in rufus if r["priority"] == "MUST"]
    ranks = item["facts"].get("sales_ranks") or []
    return {
        "asin": item["asin"], "brand": item["facts"].get("brand"), "title": item["pdp"]["title"],
        "title_len": len(item["pdp"]["title"]), "title_within_75": len(item["pdp"]["title"]) <= A.TITLE_MAX,
        "bullets": len(item["pdp"]["bullets"]), "images": item["facts"].get("image_count"),
        "best_rank": ranks[0] if ranks else None,
        "price": (price or {}).get("price") or item["facts"].get("list_price"),
        "price_source": (price or {}).get("source") or ("list_price" if item["facts"].get("list_price") else None),
        "listing_score": an["text_score"]["overall"],
        "cosmo_avg": round(100 * (an["features"]["cosmo_coverage"] or 0), 1),
        "rufus_full": sum(r["answer_status"] == "full" for r in rufus),
        "rufus_must_full": sum(r["answer_status"] == "full" for r in must), "rufus_must_total": len(must),
        "rufus_total": len(rufus),
        "issues": [f["code"] for f in an["crosschecks"] if f["severity"] in ("critical", "high")] +
                  [l["rule_code"] for l in an["lint"] if not l["passed"] and l["severity"] == "error"],
    }


def _headline_findings(item: dict, an: dict, bench: list[dict], price_pos: dict | None) -> list[dict]:
    """The few findings a seller should act on first, most severe first."""
    out = [f for f in an["crosschecks"] if f["severity"] in ("critical", "high")]
    for l in an["lint"]:
        if not l["passed"] and l["severity"] == "error":
            out.append({"code": l["rule_code"], "severity": "high", "message": l["message"],
                        "evidence": l["evidence"], "fix": None})
    gaps = [r for r in an["rufus"] if r["priority"] == "MUST" and r["answer_status"] != "full"]
    if gaps:
        answered_by = {}
        comp_rows = [b for b in bench if b["asin"] != item["asin"]]
        out.append({"code": "RUFUS_MUST_GAPS", "severity": "high",
                    "message": f"{len(gaps)} of {sum(r['priority'] == 'MUST' for r in an['rufus'])} purchase-blocking "
                               "questions are not fully answered by the listing.",
                    "evidence": "; ".join(r["buyer_question"] for r in gaps[:5]), "fix": None,
                    "competitor_context": answered_by or None, "competitors_compared": len(comp_rows)})
    if price_pos and price_pos.get("delta_pct") is not None and price_pos["delta_pct"] > 0.25:
        out.append({"code": "PRICE_ABOVE_PEERS", "severity": "medium",
                    "message": f"Price is {price_pos['delta_pct']:.0%} above the competitor median "
                               f"(${price_pos['target']:.2f} vs ${price_pos['median_competitors']:.2f}).",
                    "evidence": None, "fix": "Make the premium visible (material, safety, gift-ready) or revisit price."})
    order = {"critical": 0, "high": 1, "medium": 2, "info": 3}
    return sorted(out, key=lambda x: order.get(x["severity"], 9))


# ------------------------------------------------------------------ orchestration
async def run_free_report(engine: AsyncEngine, report_id: UUID | str) -> dict:
    s = get_settings()
    async with engine.begin() as conn:
        row = await fetch_one(conn, "SELECT * FROM public.free_reports WHERE report_id=:r", r=str(report_id))
        if not row:
            raise LookupError(f"free report {report_id} not found")
        await conn.execute(text("UPDATE public.free_reports SET status='running' WHERE report_id=:r"),
                           {"r": str(report_id)})
    ledger = FinOpsLedger(engine, None, row["tenant_id"], free_report_id=row["report_id"])
    llm = LLMGateway(ledger)
    try:
        report = await _build(engine, s, llm, row)
        status, err = "completed", None
    except Exception as e:
        log.exception("free report %s failed", report_id)
        report, status, err = None, "failed", f"{type(e).__name__}: {str(e)[:500]}"
    async with engine.begin() as conn:
        cost = float((await fetch_one(conn, "SELECT COALESCE(sum(cost_usd),0) c FROM public.llm_call_logs "
                                            "WHERE free_report_id=:r", r=str(report_id)))["c"])
        if report is not None:
            report["cost_usd"] = round(cost, 6)
        await conn.execute(text("""UPDATE public.free_reports SET status=:st, error=:e, report=CAST(:rep AS jsonb),
                                   total_cost_usd=:c, completed_at=now() WHERE report_id=:r"""),
                           {"st": status, "e": err, "rep": json.dumps(report, default=str) if report else None,
                            "c": round(cost, 6), "r": str(report_id)})
    return {"report_id": str(report_id), "status": status, "error": err, "cost_usd": round(cost, 6)}


async def _build(engine: AsyncEngine, s, llm: LLMGateway, row: dict) -> dict:
    mp, asin = row["marketplace_id"], row["asin"]
    connection = None
    if s.INGEST_MODE == "sp_api":
        from app.sp_api_connections import load_sp_api_connection
        connection = await load_sp_api_connection(engine, s, row["tenant_id"], mp)
    client = _client(s, mp, connection)
    target = await asyncio.to_thread(client.get_item, asin)
    target["marketplace_id"] = mp
    if not target["pdp"]["title"]:
        raise LookupError(f"{asin}: no catalog title in marketplace {mp}")
    kw = row["keywords"] or keywords_from_title(target["pdp"]["title"])
    if row.get("competitor_asins"):   # chosen by the requester (benchmarking), search skipped
        hits = [{"asin": a} for a in row["competitor_asins"] if a != asin][:10]
        own_hits = []
    else:
        hits, own_hits = await find_competitors(client, kw, asin, target["facts"].get("product_type"),
                                                s.FREE_COMPETITORS, own_brand=target["facts"].get("brand"))
    comps = []
    for h in hits:
        try:
            it = await asyncio.to_thread(client.get_item, h["asin"])
            if it["pdp"]["title"] and it["pdp"]["bullets"]:
                comps.append({**it, "marketplace_id": mp})
        except Exception as e:  # one unreadable competitor doesn't sink the report
            log.warning("competitor %s skipped: %s", h["asin"], str(e)[:200])
    prices = await asyncio.to_thread(client.offers, [asin] + [c["asin"] for c in comps])

    # One question set for every ASIN, generated from the target, so the benchmark is like-for-like.
    # Cached with the target's content hash: an unchanged listing gets the same questions on a re-run,
    # which keeps scores comparable over time and lets competitor analyses come from the cache.
    async with engine.begin() as conn:
        qrow = await fetch_one(conn, """SELECT analysis FROM public.free_asin_analyses WHERE asin=:a AND marketplace_id=:m
            AND content_hash=:h AND analyzer_version=:v AND question_set_id='__questions__'
            AND created_at > now() - make_interval(days => :d)""", a=asin, m=mp, h=analysis_key(target),
                               v=s.ANALYZER_VERSION, d=s.FREE_CACHE_DAYS)
    if qrow:
        t_ents, questions = qrow["analysis"]["entities"], qrow["analysis"]["questions"]
    else:
        t_ents = await A.extract_entities(llm, s, target["pdp"], target["facts"], sub_layer="F1C")
        questions = await A.rufus_questions(llm, s, target["pdp"], target["facts"], t_ents, [], [], [],
                                            s.RUFUS_QUESTION_COUNT, sub_layer="F4Q")
        async with engine.begin() as conn:
            await insert(conn, "free_asin_analyses", {
                "asin": asin, "marketplace_id": mp, "content_hash": analysis_key(target),
                "analyzer_version": s.ANALYZER_VERSION, "question_set_id": "__questions__",
                "catalog": {"pdp": target["pdp"], "facts": target["facts"]},
                "analysis": {"entities": t_ents, "questions": questions}},
                on_conflict="ON CONFLICT (asin, marketplace_id, content_hash, analyzer_version, question_set_id) DO NOTHING")
    qsid = A.question_set_id(questions)
    cat_qs = A.category_questions(questions)          # compared across listings
    cat_id = A.question_set_id(cat_qs)

    t_an = await analyze_asin(engine, s, llm, target, questions, qsid, ents=t_ents)
    c_ans = await asyncio.gather(*(analyze_asin(engine, s, llm, c, cat_qs, cat_id) for c in comps))

    protected = market_vocabulary(target, comps)
    th, img = await asyncio.gather(
        A.title_and_highlights(llm, s, target["pdp"], target["facts"], protected, sub_layer="F4T"),
        A.image_review(llm, s, target["images"], target["facts"], sub_layer="FIMG"))
    img_checks = A.image_crosschecks(img, target["facts"])
    if img is not None and any(c["code"] == "IMAGE_RESTRICTED_WORDING" for c in img_checks):
        img["_restricted_text"] = True
    t_an = {**t_an, "crosschecks": sorted(t_an["crosschecks"] + img_checks,
                                          key=lambda x: {"critical": 0, "high": 1, "medium": 2, "info": 3}[x["severity"]])}
    feats = {**t_an["features"], "catalog_consistency": A.consistency_score(t_an["crosschecks"]),
             "image_coverage": A.image_score(img)}
    overall = A.readiness(feats, t_an["lint"])

    cq = {q["question"] for q in cat_qs}
    bench = [_bench_row(target, t_an, prices.get(asin), cq)] + \
            [_bench_row(c, a, prices.get(c["asin"]), cq) for c, a in zip(comps, c_ans)]
    comp_prices = [b["price"] for b in bench[1:] if b["price"]]
    tp = bench[0]["price"]
    price_pos = ({"target": tp, "median_competitors": statistics.median(comp_prices),
                  "delta_pct": round((tp - statistics.median(comp_prices)) / statistics.median(comp_prices), 4),
                  "source": bench[0]["price_source"]} if tp and comp_prices else None)
    comp_scores = [b["listing_score"] for b in bench[1:]]
    # Questions competitors answer fully that the target doesn't: the most persuasive gap list.
    gap_vs_comp = []
    comp_status = [{r["buyer_question"]: r["answer_status"] for r in a["rufus"]} for a in c_ans]
    for r in t_an["rufus"]:
        if r["buyer_question"] in cq and r["answer_status"] != "full":
            who = [c["asin"] for c, st in zip(comps, comp_status) if st.get(r["buyer_question"]) == "full"]
            if who:
                gap_vs_comp.append({"question": r["buyer_question"], "priority": r["priority"],
                                    "your_status": r["answer_status"], "answered_fully_by": who})
    return {
        "asin": asin, "marketplace_id": mp, "analyzer_version": s.ANALYZER_VERSION, "keywords": kw,
        "listing": {"title": target["pdp"]["title"], "title_len": len(target["pdp"]["title"]),
                    "bullets": target["pdp"]["bullets"], "has_description": bool(target["pdp"]["description"]),
                    "images": target["facts"].get("image_count"), "brand": target["facts"].get("brand"),
                    "product_type": target["facts"].get("product_type"),
                    "sales_ranks": target["facts"].get("sales_ranks")},
        "score": overall,
        "listing_score_vs_competitors": {
            "yours": t_an["text_score"]["overall"],
            "competitor_median": round(statistics.median(comp_scores), 1) if comp_scores else None,
            "rank_among": f"{1 + sum(x > t_an['text_score']['overall'] for x in comp_scores)} of {1 + len(comp_scores)}",
            "note": "Text-and-catalog score, same checks and same question set for every ASIN."},
        "headline_findings": _headline_findings(target, t_an, bench, price_pos),
        "catalog_crosschecks": t_an["crosschecks"],
        "title_policy": {"current_len": len(target["pdp"]["title"]), "limit": A.TITLE_MAX,
                         "suggested": th, "protected_category_words": protected},
        "cosmo": t_an["cosmo"],
        "rufus": {"questions": len(questions), "category_questions": len(cat_qs),
                  "coverage_pct": round(100 * (A.rufus_coverage(t_an["rufus"]) or 0), 1),
                  "answers": t_an["rufus"], "gaps_competitors_answer": gap_vs_comp},
        "images": img,
        "lint": [l for l in t_an["lint"] if not l["passed"]],
        "entities": t_an["entities"],
        "price_position": price_pos,
        "competitors": bench,
        "your_other_listings_in_results": [{"asin": h["asin"], "title": h["title"], "best_rank": h["best_rank"]}
                                           for h in own_hits],
        "sales_rank_note": "Sales rank reflects price, reviews, ads and history as well as the listing; "
                           "a high listing score does not guarantee a better rank.",
        "data_sources": {"catalog": "SP-API Catalog Items 2022-04-01",
                         "prices": "SP-API Product Pricing getItemOffersBatch" if prices else "list_price (Pricing role not granted)",
                         "sp_api_calls": client.calls,
                         "cache_hits": sum(a.get("cache_hit", False) for a in [t_an, *c_ans])},
        "not_included_in_free_tier": ["search-query performance (SQP)", "conversion and traffic",
                                      "brand cannibalization", "measured lift after changes", "reviews"],
    }


async def create_free_report(engine: AsyncEngine, tenant_id: UUID, asin: str, marketplace_id: str,
                             keywords: str | None, requested_by: str | None,
                             competitor_asins: list[str] | None = None) -> str:
    async with engine.begin() as conn:
        rid = await insert(conn, "free_reports", {"tenant_id": tenant_id, "asin": asin, "marketplace_id": marketplace_id,
                                                  "keywords": keywords, "requested_by": requested_by,
                                                  "competitor_asins": competitor_asins or None},
                           returning="report_id")
    return str(rid)
