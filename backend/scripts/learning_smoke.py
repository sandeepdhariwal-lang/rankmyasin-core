"""End-to-end check of the learning loop in fixture mode, on a local database only.

  python -m scripts.learning_smoke [ASIN]

Opens a batch, checks it can't pile up, judges it with one deliberate disagreement, scores it, breaks a stored
answer to see a regression reported, then reads a made-up listing change. Removes the rows it made.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.db import fetch_one, insert, make_engine
from app.learning_loop import enrolled_asins, live_listing, report, run_step
from app.pipeline import run_full_asin_pipeline


async def judge(engine, a: dict, batch: int, fits: dict[str, str]) -> None:
    async with engine.begin() as conn:
        for q, fit in fits.items():
            await insert(conn, "gold_judgments", {
                "tenant_id": a["tenant_id"], "asin_id": a["asin_id"], "batch": batch, "search_query": q, "fit": fit,
                "judged_by": "learning_smoke", "judged_at": datetime.now(timezone.utc)})


async def main(asin: str) -> int:
    s = get_settings()
    assert s.LLM_MODE == "fixture" and s.INGEST_MODE == "fixture", "runs in fixture mode only"
    host = urlparse(s.DATABASE_URL.get_secret_value()).hostname
    assert host in ("127.0.0.1", "localhost"), f"refusing to run against {host}"
    s.LEARNING_BATCH_SIZE = 6
    engine, redis = make_engine(null_pool=True), Redis.from_url(s.REDIS_URL)
    failures: list[str] = []

    def check(name: str, ok: bool) -> None:
        print(f"  {'OK  ' if ok else 'FAIL'} {name}")
        if not ok:
            failures.append(name)

    async def step(open_new: bool) -> dict:
        return await run_step(engine, redis, asin, lambda: live_listing(s, asin), open_new=open_new)

    a = None
    try:
        async with engine.begin() as conn:
            a = await fetch_one(conn, """SELECT a.asin_id, a.tenant_id FROM public.asins a
                                         JOIN public.tenants t USING (tenant_id)
                                         WHERE a.asin=:a AND t.brand_name=:b""", a=asin, b=s.TENANT_BRAND)
            used = await fetch_one(conn, """SELECT (SELECT count(*) FROM public.gold_judgments WHERE asin_id=:a)
                                              + (SELECT count(*) FROM public.learning_cycles WHERE asin_id=:a) AS n""",
                                   a=a["asin_id"])
        assert not used["n"], "this ASIN already has judgments or learning cycles; use a fresh local database"
        await run_full_asin_pipeline(engine, redis, a["asin_id"], "phase1_full_baseline", "learning_smoke")

        r1 = await step(True)
        check("first batch opens with 6 searches", r1["opened"]["status"] == "opened"
              and len(r1["opened"]["searches"]) == 6)
        check("the ASIN is enrolled", asin in await enrolled_asins(engine, s.TENANT_BRAND))
        rep = await report(engine, a["asin_id"], asin)
        check("the report hides the engine's answers", "engine_fit" not in json.dumps(rep, default=str))
        r2 = await step(True)
        check("an unjudged batch blocks a new one", r2.get("waiting") == {"batch": 1, "judged": 0, "of": 6}
              and r2["opened"] is None)

        async with engine.begin() as conn:
            items = (await fetch_one(conn, "SELECT items FROM public.learning_cycles WHERE asin_id=:a",
                                     a=a["asin_id"]))["items"]
        fits = {i["search_query"]: i["engine_fit"] for i in items}
        wrong = items[0]["search_query"]
        fits[wrong] = next(f for f in "ESN" if f != fits[wrong])
        await judge(engine, a, 1, fits)
        r3 = await step(False)
        got = r3["scored"]["test"]
        check("the batch scores 5 of 6", got["random"]["agree"] + got["hard"]["agree"] == 5
              and [m["search_query"] for m in got["misses"]] == [wrong])
        check("the miss is on the to-fix list", [g["searches"] for g in r3["scored"]["to_fix"]] == [[wrong]])
        check("saving judgments does not open a batch", r3["opened"] is None)

        r4 = await step(True)
        check("the next batch is new searches", r4["opened"]["status"] == "opened" and r4["opened"]["batch"] == 2
              and not set(r4["opened"]["searches"]) & set(fits))

        # Pretend the engine used to get the miss right, and that a listing change finished its window.
        async with engine.begin() as conn:
            await conn.execute(text("""
                UPDATE public.gold_eval_runs SET result = jsonb_set(result, '{rows}', (
                  SELECT jsonb_agg(CASE WHEN r->>'search_query'=:q THEN r || '{"agree": true}' ELSE r END)
                  FROM jsonb_array_elements(result->'rows') r)) WHERE asin_id=:a"""), {"q": wrong, "a": a["asin_id"]})
            await insert(conn, "listing_changes", {
                "tenant_id": a["tenant_id"], "asin_id": a["asin_id"], "status": "verified", "proposed": {},
                "patches": [], "approved_by": "learning_smoke", "approved_at": datetime(2026, 12, 2, tzinfo=timezone.utc),
                "applied_at": datetime(2026, 12, 2, tzinfo=timezone.utc), "experiment_status": "ACTIVE_MEASURING",
                "freeze_until": datetime(2026, 12, 16, tzinfo=timezone.utc), "note": "learning_smoke"})
        await judge(engine, a, 2, {q: "E" for q in r4["opened"]["searches"]})
        r5 = await step(False)
        check("a newly broken search is reported", [x["search_query"] for x in r5["scored"]["regressions"]] == [wrong])
        check("the finished change is read, and too little data gives no lift",
              len(r5["scored"]["outcomes"]) == 1 and r5["scored"]["outcomes"][0]["readable"] is False)
        check("the fair test adds up over batches",
              r5["scored"]["fair_test_all_batches"]["n"] == got["random"]["n"] + r5["scored"]["test"]["random"]["n"])
        rep = await report(engine, a["asin_id"], asin)
        check("the report lists both scored batches", [x["batch"] for x in rep["scored"]] == [2, 1])
    finally:
        if a:
            async with engine.begin() as conn:
                for sql in ("DELETE FROM public.learning_cycles WHERE asin_id=:a",
                            "DELETE FROM public.gold_eval_runs WHERE asin_id=:a",
                            "DELETE FROM public.gold_judgments WHERE asin_id=:a AND judged_by='learning_smoke'",
                            "DELETE FROM public.listing_changes WHERE asin_id=:a AND note='learning_smoke'"):
                    await conn.execute(text(sql), {"a": a["asin_id"]})
        await redis.aclose()
        await engine.dispose()
    print("LEARNING LOOP:", "PASS" if not failures else f"FAIL {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "B0DH4KZMP5")))
