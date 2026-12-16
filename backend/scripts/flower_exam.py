"""Fact-sheet exam for the Flower teether (see app/exam.py for the method).

  python -m scripts.flower_exam                      # fixture stand-in, offline (CI)
  LLM_MODE=live GEMINI_API_KEY=... python -m scripts.flower_exam --repeats 3 --report exam.json

For each listing version (before = the live listing on 15 Dec 2026, after = the proposed edits) the
exam runs under closed_book, listing and fact_sheet, `--repeats` times with different option orders.
A question's result is the most common class across repeats. No database, no Amazon call; a live run
sends only the exam text to Gemini and stops once its cost passes --budget.

Exit status 1 when the exam file is invalid, or when --check is given and a run breaks one of the
expectations a fair exam must meet (fact_sheet accuracy at least 90%).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

from app import exam as E  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.finops import BudgetExceeded, compute_cost_usd  # noqa: E402
from app.llm import LLMGateway  # noqa: E402

EXAM = Path(__file__).resolve().parent.parent / "tests" / "evals" / "flower_exam" / "flower_B0DH4KZMP5.json"


class MemoryLedger:
    """FinOpsLedger's interface without the database: totals only."""
    def __init__(self, budget_usd: float):
        self.budget_usd, self.total_cost, self.calls = budget_usd, 0.0, 0

    async def log_call(self, sub_layer, model, usage) -> float:
        cost = compute_cost_usd(model, usage.uncached_in, usage.cached_in, usage.output)
        self.total_cost += cost
        self.calls += 1
        if self.total_cost > self.budget_usd:
            raise BudgetExceeded(f"exam cost USD {self.total_cost:.4f} passed USD {self.budget_usd}")
        return cost


def majority(runs: list[list[dict]]) -> list[dict]:
    out = []
    for i, first in enumerate(runs[0]):
        results = [r[i]["result"] for r in runs]
        top, n = Counter(results).most_common(1)[0]
        out.append({**first, "result": top, "agreement": f"{n}/{len(runs)}",
                    "answers": [r[i]["answer"] for r in runs]})
    return out


async def run(exam: dict, repeats: int, budget: float) -> dict:
    s = get_settings()
    llm = LLMGateway(MemoryLedger(budget))
    result: dict = {"llm_mode": s.LLM_MODE, "model": s.FLASH_MODEL, "asin": exam["asin"], "versions": {}}
    for version in ("before", "after"):
        listing = exam["listings"][version]
        conds = {}
        for cond in E.CONDITIONS:
            if cond != "listing" and version == "after":
                continue  # closed book and fact sheet don't depend on the listing version
            runs = [await E.run_condition(llm, s, exam, cond, listing, seed) for seed in range(repeats)]
            rows = majority(runs)
            conds[cond] = {"summary": E.summarise(exam, rows), "rows": rows}
            if cond == "listing":
                conds[cond]["vs_amazon_2026_12_15"] = E.compare_with_amazon(exam, rows)
        result["versions"][version] = conds
    result["cost_usd"] = round(llm.ledger.total_cost, 6)
    result["calls"] = llm.ledger.calls
    return result


def markdown(exam: dict, r: dict) -> str:
    qs = {q["id"]: q for q in exam["questions"]}
    b, a = r["versions"]["before"], r["versions"]["after"]
    lines = [f"### Fact-sheet exam: {r['asin']} (LLM_MODE={r['llm_mode']}, {r['model']}, "
             f"{r['calls']} calls, USD {r['cost_usd']:.4f})", "",
             "| Condition | Correct | Not sure | Wrong | Accuracy |", "| --- | --- | --- | --- | --- |"]
    for label, c in (("Closed book", b["closed_book"]), ("Listing before", b["listing"]),
                     ("Listing after (proposed)", a["listing"]), ("Fact sheet", b["fact_sheet"])):
        s = c["summary"]
        lines.append(f"| {label} | {s['correct']} | {s['not_sure']} | {s['wrong']} | {s['accuracy_pct']}% |")
    vs = b["listing"]["vs_amazon_2026_12_15"]
    lines += ["", f"Listing-before results agree with what Amazon's assistant said on 15 Dec on "
                  f"{vs['agree']} of {vs['compared']} questions ({vs['agreement_pct']}%).", "",
              "| # | Question | Amazon 15 Dec | Before | After |", "| --- | --- | --- | --- | --- |"]
    after = {x["id"]: x for x in a["listing"]["rows"]}
    for row in b["listing"]["rows"]:
        q = qs[row["id"]]
        amz = (q.get("amazon_2026_12_15") or {}).get("verdict", "not asked")
        mark = "" if q.get("scored", True) else " (not scored)"
        lines.append(f"| {q['number']} | {q['question']}{mark} | {amz} | {row['result']} ({row['agreement']}) | "
                     f"{after[row['id']]['result']} ({after[row['id']]['agreement']}) |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exam", type=Path, default=EXAM)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--budget", type=float, default=0.25, help="stop once the logged cost passes this (USD)")
    ap.add_argument("--report", type=Path, help="save the full result as JSON")
    ap.add_argument("--check", action="store_true", help="fail if the fact-sheet condition scores under 90%%")
    args = ap.parse_args()

    exam = E.load(args.exam)
    problems = E.validate(exam)
    if problems:
        print("\n".join(problems))
        return 1
    r = asyncio.run(run(exam, args.repeats, args.budget))
    md = markdown(exam, r)
    print(md)
    if args.report:
        args.report.write_text(json.dumps(r, indent=1) + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(md + "\n")
    if args.check and r["llm_mode"] == "live":
        acc = r["versions"]["before"]["fact_sheet"]["summary"]["accuracy_pct"] or 0
        if acc < 90:
            print(f"FAIL: fact-sheet accuracy {acc}% is under 90%: the questions or the model need a look")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
