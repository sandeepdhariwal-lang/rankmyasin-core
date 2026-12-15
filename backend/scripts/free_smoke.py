"""Free-report smoke test (fixture mode): python -m scripts.free_smoke [ASIN]
Runs twice: the second run must reuse every per-ASIN analysis from the cache."""
from __future__ import annotations

import asyncio
import json
import sys

from app.config import get_settings
from app.db import fetch_one, make_engine
from app.free_report import create_free_report, run_free_report


async def main(asin: str) -> int:
    s = get_settings()
    engine = make_engine(null_pool=True)
    ok = True
    try:
        async with engine.begin() as conn:
            tid = (await fetch_one(conn, "SELECT tenant_id FROM public.tenants WHERE brand_name=:b", b=s.TENANT_BRAND))["tenant_id"]
        for n in (1, 2):
            rid = await create_free_report(engine, tid, asin, s.MARKETPLACE_ID, None, "smoke_test")
            res = await run_free_report(engine, rid)
            async with engine.begin() as conn:
                row = await fetch_one(conn, "SELECT status, error, report FROM public.free_reports WHERE report_id=:r", r=rid)
            rep = row["report"] or {}
            print(f"RUN {n}: {res} cache_hits={rep.get('data_sources', {}).get('cache_hits')}")
            if row["status"] != "completed":
                print(row["error"]); return 1
            if n == 1:
                print(json.dumps({k: rep[k] for k in ("score", "listing_score_vs_competitors", "price_position")},
                                 indent=1, default=str)[:2500])
                print("HEADLINE:", [(f["code"], f["severity"]) for f in rep["headline_findings"]])
                print("TITLE FIX:", {k: rep["title_policy"]["suggested"].get(k) for k in ("title", "title_len", "item_highlights", "highlights_len", "valid")})
                print("PROTECTED:", rep["title_policy"]["protected_category_words"])
                print("RUFUS:", rep["rufus"]["coverage_pct"], "% | gaps competitors answer:", len(rep["rufus"]["gaps_competitors_answer"]))
                for b in rep["competitors"]:
                    print("  ", b["asin"], b["listing_score"], b["title_len"], b["rufus_must_full"], "/", b["rufus_must_total"], b["issues"])
                ok &= len(rep["competitors"]) >= 3 and rep["title_policy"]["suggested"]["title_len"] <= 75
            else:
                ok &= rep["data_sources"]["cache_hits"] == len(rep["competitors"])
    finally:
        await engine.dispose()
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "B0DH4KZMP5")))
