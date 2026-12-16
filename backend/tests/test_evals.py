"""The evaluation set, its scorers and the cost budget, without a database.
The full run (scripts/run_evals.py) needs the local Supabase stack and runs in CI."""
import asyncio
import copy
import os
import re
from contextlib import asynccontextmanager

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

import pytest

from app.analysis import QUESTION_BANK_V3
from app.finops import BudgetExceeded, FinOpsLedger, Usage
from app.layers.layer1_linter import lint_pdp
from app.prompts import COSMO_RELATIONS
from scripts.run_evals import (
    BASELINE,
    BASELINE_LIVE,
    aggregate,
    baseline_path,
    compare,
    load_cases,
    score_case,
)

CASES = load_cases()
RULES = {r.rule_code for r in lint_pdp({"title": "x", "bullets": []})}


def test_golden_cases_are_made_up_and_labelled():
    assert len(CASES) >= 6
    asins = [c["asin"] for c in CASES]
    assert len(set(asins)) == len(asins)
    for c in CASES:
        assert "MADE-UP" in c["_note"]
        assert re.fullmatch(r"B0EVAL\d{4}", c["asin"]), "eval ASINs never collide with real ones"
        labels = c["labels"]
        assert set(labels["lint"]) <= RULES, c["case"]
        assert {q.lower() for q in labels["esci"]} <= {r["search_query"].lower() for r in c["sqp"]}, c["case"]
        assert set(labels["esci"].values()) <= set("ESCI")
        assert set(labels["rufus_answerable"]) <= {q for q, _, _, _ in QUESTION_BANK_V3}, c["case"]
        assert all(r["asin"] == c["asin"] for r in c["sqp"])


def _out(case, **over):
    """What the pipeline would write for a case that matches every label."""
    L = case["labels"]
    out = {
        "status": "completed", "error": None, "cost_usd": 0.03,
        "lint": [{"rule_code": k, "passed": v} for k, v in L["lint"].items()],
        "entities": {"materials": [{"name": m} for m in L["materials"]],
                     "safety_certs": [{"standard": s} for s in L["certs"]],
                     "age_guidance": {"min_months": L.get("age_min_months")}},
        "esci": [{"search_query": q, "esci_label": v} for q, v in L["esci"].items()],
        "cosmo": [{"relation_type": r, "evidence_quote": case["pdp"]["title"][:20]} for r, _ in COSMO_RELATIONS],
        "rufus": [{"buyer_question": q, "answerable": v, "grounding_score": 1.0}
                  for q, v in L["rufus_answerable"].items()],
        "rewrite": {"proposed_title": " ".join(L["rewrite_must_keep"]), "proposed_item_highlights": None,
                    "proposed_bullets": [], "proposed_backend_keywords": "", "keyword_retention_pct": 100,
                    "lint_violations": []},
    }
    out.update(over)
    return out


def test_perfect_output_scores_100():
    sc = score_case(CASES[0], _out(CASES[0]))
    for k in ("lint_accuracy", "entity_recall", "esci_agreement", "cosmo_verbatim", "rufus_agreement",
              "rufus_grounding", "rewrite_keep"):
        assert sc[k] == 100.0, k
    assert sc["cosmo_invalid"] == [] and sc["rewrite_saved"] is True


def test_wrong_esci_label_lowers_agreement():
    c = CASES[0]
    esci = [{"search_query": q, "esci_label": "I"} for q in c["labels"]["esci"]]
    sc = score_case(c, _out(c, esci=esci))
    assert sc["esci_agreement"] == 100.0 * sum(v == "I" for v in c["labels"]["esci"].values()) / len(esci)


def _result(cases_scores, mode="fixture"):
    return {"llm_mode": mode, "cases": cases_scores, "aggregate": aggregate(cases_scores)}


def test_compare_passes_identical_and_fails_on_drops():
    scores = {c["case"]: score_case(c, _out(c)) for c in CASES}
    base = _result(scores)
    bad, _ = compare(copy.deepcopy(base), base)
    assert bad == []

    worse = copy.deepcopy(scores)
    c = CASES[0]
    worse[c["case"]] = score_case(c, _out(c, esci=[{"search_query": q, "esci_label": "X"} for q in c["labels"]["esci"]]))
    bad, _ = compare(_result(worse), base)
    assert any("esci_agreement fell" in b for b in bad)


def test_compare_fails_on_cost_rise_failed_run_and_unsafe_rewrite():
    scores = {c["case"]: score_case(c, _out(c)) for c in CASES}
    base = _result(scores)
    cur = copy.deepcopy(scores)
    names = list(cur)
    cur[names[0]]["cost_usd"] = 0.03 * 1.5
    cur[names[1]] = {"status": "failed", "cost_usd": 0.01, "error": "RuntimeError: boom"}
    cur[names[2]]["rewrite_retention_pct"] = 90.0
    bad = "\n".join(compare(_result(cur), base)[0])
    assert "more than 20% above" in bad
    assert "run failed (RuntimeError: boom)" in bad
    assert "90.0% of protected roots" in bad


def test_committed_baseline_matches_the_cases():
    import json
    base = json.loads(BASELINE.read_text())
    assert base["llm_mode"] == "fixture"
    assert set(base["cases"]) == {c["case"] for c in CASES}
    assert base["aggregate"]["completed"] == len(CASES)


def test_committed_live_baseline_matches_the_cases():
    import json
    if not BASELINE_LIVE.exists():
        pytest.skip("no live baseline yet")
    base = json.loads(BASELINE_LIVE.read_text())
    assert base["llm_mode"] == "live"
    assert set(base["cases"]) == {c["case"] for c in CASES}
    assert base["aggregate"]["completed"] == len(CASES)
    # the live baseline passes against itself
    assert compare(base, base)[0] == []


class _Engine:
    @asynccontextmanager
    async def begin(self):
        yield self

    async def execute(self, stmt, params=None):
        return None


def test_ledger_budget_stops_after_the_call_that_crosses_it():
    led = FinOpsLedger(_Engine(), "run-1", "tenant-1", budget_usd=0.01)
    big = Usage(uncached_in=20_000, output=0)  # flash-lite input at USD 0.30 per million: USD 0.006
    asyncio.run(led.log_call("2B", "gemini-3.5-flash-lite", big))
    with pytest.raises(BudgetExceeded, match="passed the budget of USD 0.0100 after 2 calls"):
        asyncio.run(led.log_call("2B", "gemini-3.5-flash-lite", big))
    assert led.calls == 2  # the crossing call is still counted and logged


def test_ledger_without_budget_never_stops():
    led = FinOpsLedger(_Engine(), "run-1", "tenant-1")
    for _ in range(5):
        asyncio.run(led.log_call("3B", "gemini-3.5-flash-lite", Usage(uncached_in=1_000_000)))
    assert led.total_cost > 1


def test_live_runs_use_their_own_baseline_and_wider_tolerances():
    assert baseline_path("fixture") == BASELINE and baseline_path("live") == BASELINE_LIVE
    scores = {c["case"]: score_case(c, _out(c)) for c in CASES}
    base = _result(copy.deepcopy(scores), "live")
    cur = copy.deepcopy(scores)
    names = list(cur)
    cur[names[0]]["cost_usd"] = 0.03 * 1.4           # +40%: fails in fixture mode, allowed live
    bad, _ = compare(_result(cur, "live"), base)
    assert bad == []
    bad, _ = compare(_result(cur), _result(copy.deepcopy(scores)))
    assert any("more than 20% above" in b for b in bad)

    base["cases"][names[1]]["rewrite_saved"] = True    # a live rewrite missing the gate once is a note
    cur[names[1]]["rewrite_saved"] = False
    bad, notes = compare(_result(cur, "live"), base)
    assert bad == [] and any("no rewrite passed the gate" in n for n in notes)


def test_live_run_without_a_baseline_checks_hard_failures_only():
    scores = {c["case"]: score_case(c, _out(c)) for c in CASES}
    bad, notes = compare(_result(copy.deepcopy(scores), "live"), {})
    assert bad == [] and len(notes) == len(CASES)
    names = list(scores)
    scores[names[0]] = {"status": "failed", "cost_usd": 0.01, "error": "BudgetExceeded: over"}
    scores[names[1]]["rewrite_saved"] = True
    scores[names[1]]["rewrite_lint_errors"] = 2
    bad = "\n".join(compare(_result(scores, "live"), {})[0])
    assert "run failed (BudgetExceeded: over)" in bad
    assert "2 lint errors" in bad
