"""Evaluation run: the made-up cases in tests/evals/golden/ through the full pipeline,
scored against their hand labels and compared with tests/evals/baseline.json.

  python -m scripts.run_evals                    # compare with the baseline; exit 1 on a regression
  python -m scripts.run_evals --write-baseline   # accept the current scores as the new baseline
  python -m scripts.run_evals --report out.json  # also save this run's scores (same format as a baseline)

Runs only against a local database (127.0.0.1 or localhost) with INGEST_MODE=fixture. In
LLM_MODE=fixture nothing leaves the machine and the scores are deterministic. Each case is a
pipeline_runs row with triggered_by='ci_eval' under a fresh tenant, and the whole run stops
once its logged LLM cost passes EVAL_BUDGET_USD.

LLM_MODE=live sends the made-up cases to Gemini (the weekly live-evals workflow). It is
compared with tests/evals/baseline_live.json, with wider tolerances because live answers
vary from run to run. Until that file exists, a live run only checks the hard failures
(a failed run, an unknown COSMO relation, an unsafe saved rewrite) and reports its scores.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from redis.asyncio import Redis
from sqlalchemy import text

from app.analysis import pdp_text
from app.config import get_settings
from app.db import fetch_all, fetch_one, insert, make_engine
from app.layers import layer1_ingest
from app.layers.layer2_mining import query_hash
from app.pipeline import run_full_asin_pipeline
from app.prompts import COSMO_RELATIONS

EVALS = Path(__file__).resolve().parent.parent / "tests" / "evals"
GOLDEN, BASELINE, BASELINE_LIVE = EVALS / "golden", EVALS / "baseline.json", EVALS / "baseline_live.json"

# Aggregate scores (0-100) and how far each may fall below the baseline before the run fails.
TOLERANCE_POINTS = {
    "lint_accuracy": 0.0,     # the linter is deterministic, so any drop is a regression
    "entity_recall": 5.0,
    "esci_agreement": 3.0,
    "cosmo_verbatim": 5.0,
    "rufus_agreement": 5.0,
    "rufus_grounding": 5.0,
    "rewrite_keep": 5.0,
}
COST_TOLERANCE = 0.20  # cost per case may rise at most 20% above its baseline

# Live Gemini answers vary between runs, so a live run gets more room before it fails.
LIVE_TOLERANCE_POINTS = {k: (0.0 if k == "lint_accuracy" else max(10.0, 2 * v))
                         for k, v in TOLERANCE_POINTS.items()}
LIVE_COST_TOLERANCE = 0.50


def baseline_path(llm_mode: str) -> Path:
    return BASELINE_LIVE if llm_mode == "live" else BASELINE


def load_cases(only: list[str] | None = None) -> list[dict]:
    cases = [json.loads(p.read_text()) for p in sorted(GOLDEN.glob("*.json"))]
    return [c for c in cases if not only or c["case"] in only]


def _pct(hits: int, total: int) -> float | None:
    return round(100.0 * hits / total, 2) if total else None


def score_case(case: dict, out: dict) -> dict[str, Any]:
    """Scores one case from what the pipeline wrote. `out` holds rows read back for its run_id:
    lint, entities, esci, cosmo, rufus, rewrite (or None), status, cost_usd."""
    labels = case["labels"]
    sc: dict[str, Any] = {"status": out["status"], "cost_usd": round(float(out.get("cost_usd") or 0), 6)}
    if out["status"] != "completed":
        sc["error"] = out.get("error")
        return sc

    # 1B lint: labelled rules whose pass/fail matches the label
    lint = {r["rule_code"]: r["passed"] for r in out["lint"]}
    want = labels.get("lint", {})
    sc["lint_accuracy"] = _pct(sum(lint.get(k) == v for k, v in want.items()), len(want))

    # 1C entities: labelled materials and certifications found, plus the minimum age
    ents = out["entities"] or {}
    mats = {m["name"].lower() for m in ents.get("materials") or []}
    certs = {c["standard"].lower() for c in ents.get("safety_certs") or []}
    got_age = (ents.get("age_guidance") or {}).get("min_months")
    items = [m.lower() in mats for m in labels.get("materials", [])]
    items += [c.lower() in certs for c in labels.get("certs", [])]
    if "age_min_months" in labels:
        items.append(got_age == labels["age_min_months"])
    sc["entity_recall"] = _pct(sum(items), len(items))

    # 2B + 3A ESCI: agreement with hand labels on the case's queries
    got = {r["search_query"].lower(): r["esci_label"] for r in out["esci"]}
    want = {q.lower(): v for q, v in labels.get("esci", {}).items()}
    sc["esci_agreement"] = _pct(sum(got.get(q) == v for q, v in want.items()), len(want))
    sc["esci_missing"] = sorted(q for q in want if q not in got)

    # 3B COSMO: every relation present and valid, evidence quoted verbatim from the listing
    rel_types = {r for r, _ in COSMO_RELATIONS}
    seen = [r["relation_type"] for r in out["cosmo"]]
    sc["cosmo_invalid"] = sorted(set(seen) - rel_types) + sorted(rel_types - set(seen))
    text_ = pdp_text(case["pdp"])
    quotes = [r["evidence_quote"] for r in out["cosmo"] if r.get("evidence_quote")]
    sc["cosmo_verbatim"] = _pct(sum(q in text_ for q in quotes), len(quotes))

    # 4B Rufus: answerable or not, against the hand label for each labelled question asked
    want = labels.get("rufus_answerable", {})
    asked = [r for r in out["rufus"] if r["buyer_question"] in want]
    sc["rufus_agreement"] = _pct(sum(bool(r["answerable"]) == want[r["buyer_question"]] for r in asked), len(asked))
    g = [float(r["grounding_score"]) for r in out["rufus"] if r.get("grounding_score") is not None]
    sc["rufus_grounding"] = round(100.0 * sum(g) / len(g), 2) if g else None

    # 4C rewrite: saved only when it keeps every protected root with no lint error (the code's own gate)
    rw = out["rewrite"]
    sc["rewrite_saved"] = rw is not None
    if rw:
        rw_text = " ".join([rw["proposed_title"] or "", rw.get("proposed_item_highlights") or "",
                            *(rw["proposed_bullets"] or []), rw.get("proposed_backend_keywords") or ""]).lower()
        keep = labels.get("rewrite_must_keep", [])
        sc["rewrite_keep"] = _pct(sum(k.lower() in rw_text for k in keep), len(keep))
        sc["rewrite_retention_pct"] = float(rw["keyword_retention_pct"])
        sc["rewrite_lint_errors"] = sum(1 for v in rw["lint_violations"] or [] if v.get("severity") == "error")
    return sc


def aggregate(per_case: dict[str, dict]) -> dict[str, Any]:
    agg: dict[str, Any] = {}
    for k in TOLERANCE_POINTS:
        vals = [c[k] for c in per_case.values() if c.get(k) is not None]
        agg[k] = round(sum(vals) / len(vals), 2) if vals else None
    agg["completed"] = sum(c["status"] == "completed" for c in per_case.values())
    agg["rewrites_saved"] = sum(bool(c.get("rewrite_saved")) for c in per_case.values())
    agg["cost_usd"] = round(sum(c["cost_usd"] for c in per_case.values()), 6)
    return agg


def compare(current: dict, baseline: dict) -> tuple[list[str], list[str]]:
    """Returns (regressions, notes). Any regression fails the run. An empty baseline checks
    only the hard failures: a failed run, an unknown COSMO relation, an unsafe saved rewrite."""
    live = current.get("llm_mode") == "live"
    tolerance = LIVE_TOLERANCE_POINTS if live else TOLERANCE_POINTS
    cost_tolerance = LIVE_COST_TOLERANCE if live else COST_TOLERANCE
    bad, notes = [], []
    cur_cases, base_cases = current["cases"], baseline.get("cases", {})
    for name, c in cur_cases.items():
        if c["status"] != "completed":
            bad.append(f"{name}: run {c['status']} ({c.get('error') or 'no error recorded'})")
            continue
        if c.get("cosmo_invalid"):
            bad.append(f"{name}: COSMO relations missing or unknown: {', '.join(c['cosmo_invalid'])}")
        if c.get("rewrite_saved") and (c.get("rewrite_retention_pct", 0) < 100 or c.get("rewrite_lint_errors")):
            bad.append(f"{name}: saved rewrite keeps {c.get('rewrite_retention_pct')}% of protected roots "
                       f"with {c.get('rewrite_lint_errors')} lint errors")
        b = base_cases.get(name)
        if b is None:
            notes.append(f"{name}: new case, not in the baseline")
            continue
        if b.get("rewrite_saved") and not c.get("rewrite_saved"):
            # a live rewrite can miss the gate on one run and pass on the next
            (notes if live else bad).append(f"{name}: no rewrite passed the gate (the baseline saved one)")
        if b.get("cost_usd") and c["cost_usd"] > b["cost_usd"] * (1 + cost_tolerance):
            bad.append(f"{name}: cost USD {c['cost_usd']:.6f} is more than {cost_tolerance:.0%} above "
                       f"the baseline's USD {b['cost_usd']:.6f}")
        for k in tolerance:
            if c.get(k) is not None and b.get(k) is not None and c[k] != b[k]:
                notes.append(f"{name}: {k} {b[k]} -> {c[k]}")
    for name in base_cases:
        if name not in cur_cases:
            notes.append(f"{name}: in the baseline but not run")
    cur, base = current["aggregate"], baseline.get("aggregate", {})
    for k, tol in tolerance.items():
        if cur.get(k) is None or base.get(k) is None:
            continue
        if cur[k] < base[k] - tol:
            bad.append(f"{k} fell from {base[k]} to {cur[k]} (allowed drop: {tol} points)")
        elif cur[k] > base[k]:
            notes.append(f"{k} rose from {base[k]} to {cur[k]}; run with --write-baseline to keep it")
    return bad, notes


def _check_local(url: str) -> None:
    host = urlparse(url.replace("+psycopg", "").replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost"):
        sys.exit(f"run_evals only runs against a local database; DATABASE_URL points at {host}")


async def _read_back(engine, run: dict) -> dict:
    rid = run["run_id"]
    async with engine.begin() as conn:
        pr = await fetch_one(conn, "SELECT status, error, total_cost_usd FROM public.pipeline_runs "
                                   "WHERE run_id=:r", r=rid)
        out = {"status": pr["status"], "error": pr["error"], "cost_usd": pr["total_cost_usd"]}
        out["lint"] = await fetch_all(conn, "SELECT rule_code, passed FROM public.lexical_lint_results "
                                            "WHERE run_id=:r", r=rid)
        out["entities"] = await fetch_one(conn, "SELECT materials, safety_certs, age_guidance "
                                                "FROM public.extracted_entities WHERE run_id=:r", r=rid)
        out["esci"] = await fetch_all(conn, "SELECT search_query, esci_label FROM public.pecos_esci_scores "
                                            "WHERE run_id=:r", r=rid)
        out["cosmo"] = await fetch_all(conn, "SELECT relation_type, evidence_quote FROM public.cosmo_relation_scores "
                                             "WHERE run_id=:r", r=rid)
        out["rufus"] = await fetch_all(conn, "SELECT buyer_question, answerable, grounding_score "
                                             "FROM public.rufus_rag_simulations WHERE run_id=:r", r=rid)
        out["rewrite"] = await fetch_one(conn, "SELECT * FROM public.listing_rewrites WHERE run_id=:r "
                                               "ORDER BY created_at DESC LIMIT 1", r=rid)
    return out


async def run(cases: list[dict]) -> dict:
    s = get_settings()
    _check_local(s.DATABASE_URL.get_secret_value())
    if s.INGEST_MODE != "fixture":
        sys.exit("run_evals needs INGEST_MODE=fixture: the cases are made-up listings, not Amazon data")
    engine, redis = make_engine(null_pool=True), Redis.from_url(s.REDIS_URL)
    per_case: dict[str, dict] = {}
    spent = 0.0
    saved_dir = layer1_ingest.FIXTURES
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # the ingest layer reads <ASIN>.json and brand_sqp.json from its fixtures folder
            fx = Path(tmp)
            for c in cases:
                (fx / f"{c['asin']}.json").write_text(json.dumps(
                    {k: c[k] for k in ("pdp", "reviews_qa", "traffic_weekly", "serp")}))
            (fx / "brand_sqp.json").write_text(json.dumps({"rows": [r for c in cases for r in c["sqp"]]}))
            layer1_ingest.FIXTURES = fx

            queries = sorted({r["search_query"] for c in cases for r in c["sqp"]})
            hashes = [query_hash(q) for q in queries]
            async with engine.begin() as conn:
                # fresh tenant per run, so no snapshot, embedding or review from an earlier run is reused
                tid = await insert(conn, "tenants", {"brand_name": f"EvalSet {int(time.time())}",
                                                     "plan_tier": "internal_pro"}, returning="tenant_id")
                ids = {}
                for c in cases:
                    ids[c["case"]] = await insert(conn, "asins", {
                        "tenant_id": tid, "asin": c["asin"], "marketplace_id": s.MARKETPLACE_ID,
                        "product_group": "Evaluation", "is_monitored": False}, returning="asin_id")
                # query intents are cached across tenants: clear the eval queries so 2B runs every time
                await conn.execute(text(
                    "DELETE FROM public.query_intent_cache WHERE query_hash = ANY(:hs)"), {"hs": hashes})
            if hashes:
                await redis.delete(*[f"qi:{h}" for h in hashes])

            for c in cases:
                remaining = s.EVAL_BUDGET_USD - spent
                if remaining <= 0:
                    per_case[c["case"]] = {"status": "skipped_budget", "cost_usd": 0.0,
                                           "error": f"evaluation budget of USD {s.EVAL_BUDGET_USD} used up"}
                    continue
                try:
                    r = await run_full_asin_pipeline(engine, redis, ids[c["case"]], "phase1_full_baseline",
                                                     "ci_eval", budget_usd=remaining)
                    run_id = r["run_id"]
                except Exception:  # noqa: BLE001 - the run row already holds the error
                    async with engine.begin() as conn:
                        run_id = (await fetch_one(conn, "SELECT run_id FROM public.pipeline_runs WHERE asin_id=:a "
                                                        "ORDER BY started_at DESC LIMIT 1", a=ids[c["case"]]))["run_id"]
                out = await _read_back(engine, {"run_id": run_id})
                per_case[c["case"]] = score_case(c, out)
                spent += per_case[c["case"]]["cost_usd"]
    finally:
        layer1_ingest.FIXTURES = saved_dir
        await redis.aclose()
        await engine.dispose()
    return {"llm_mode": s.LLM_MODE, "cases": per_case, "aggregate": aggregate(per_case)}


def write_summary(result: dict, bad: list[str], notes: list[str], heading: str) -> None:
    """Appends a short markdown report to the GitHub Actions job summary, when there is one."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    agg = result["aggregate"]
    status = (f"LLM_MODE={result['llm_mode']}, {agg['completed']} of {len(result['cases'])} cases "
              f"completed, estimated cost USD {agg['cost_usd']:.4f}")
    lines = [f"### {heading}", "", status, "", "| Score | Value |", "| --- | --- |"]
    lines += [f"| {k} | {agg.get(k)} |" for k in TOLERANCE_POINTS]
    lines += [f"| rewrites_saved | {agg.get('rewrites_saved')} |", ""]
    lines += [f"- REGRESSION: {b}" for b in bad] + [f"- note: {n}" for n in notes] + [""]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write-baseline", action="store_true",
                    help="save these scores as the baseline for this LLM_MODE")
    ap.add_argument("--case", action="append", help="run only this case (repeatable)")
    ap.add_argument("--report", type=Path, help="also save this run's scores to this file")
    args = ap.parse_args()

    result = asyncio.run(run(load_cases(args.case)))
    print(json.dumps(result["aggregate"], indent=1))
    for name, c in result["cases"].items():
        print(f"  {name:38} {c['status']:10} " + " ".join(
            f"{k}={c.get(k)}" for k in ("lint_accuracy", "entity_recall", "esci_agreement", "rufus_agreement")))
    if args.report:
        args.report.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")

    target = baseline_path(result["llm_mode"])
    if args.write_baseline:
        if args.case:
            sys.exit("write the baseline from a full run, without --case")
        if result["aggregate"]["completed"] != len(result["cases"]):
            sys.exit("not every case completed; baseline not written")
        target.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
        print(f"baseline written to {target.relative_to(EVALS.parent.parent)}")
        return 0

    if target.exists():
        baseline = json.loads(target.read_text())
        if baseline.get("llm_mode") != result["llm_mode"]:
            print(f"baseline was recorded with LLM_MODE={baseline.get('llm_mode')}, this run is {result['llm_mode']}")
            return 1
    elif result["llm_mode"] == "live":
        print(f"no {target.name} yet: checking hard failures only")
        baseline = {}
    else:
        print("no baseline yet: run with --write-baseline")
        return 1
    bad, notes = compare(result, baseline)
    for n in notes:
        print("note:", n)
    for b in bad:
        print("REGRESSION:", b)
    write_summary(result, bad, notes, f"Evaluation set ({result['llm_mode']})")
    print("\nRESULT:", "FAIL" if bad else "PASS")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
