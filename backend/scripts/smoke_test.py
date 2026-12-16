"""End-to-end smoke test in fixture mode for one ASIN (default B0DH4KZMP5).

  python -m scripts.smoke_test [ASIN]

Checks:
  1. phase1_full_baseline completes and writes rows in every Layer 1-4 table
  2. FinOps: llm_call_logs rows exist and roll up into pipeline_runs
  3. phase2_weekly_delta on unchanged content -> skipped_unchanged, zero LLM calls
  4. a second full run reuses the 2B intent cache (Redis) and 3A embedding cache
  5. a run that fails records error and failed_layer in pipeline_runs
Runs are tagged triggered_by='smoke_test'.
"""
from __future__ import annotations

import asyncio
import json
import sys

from redis.asyncio import Redis

from app.config import get_settings
from app.db import fetch_all, fetch_one, make_engine
from app import pipeline
from app.pipeline import run_full_asin_pipeline

TABLES = {
    "1A": ["pdp_snapshots", "sp_api_sqp_weekly", "sp_api_traffic_weekly", "serp_snapshots", "customer_reviews_qa"],
    "1B": ["lexical_lint_results"], "1C": ["extracted_entities"],
    "2A": ["review_friction_insights"], "2B": ["query_intent_cache"], "2C": ["fapat_attribute_patterns"],
    "2D": ["lsgt_brand_graph_edges"], "3A": ["semantic_embeddings", "pecos_esci_scores"],
    "3B": ["cosmo_relation_scores"], "4A": ["rankformer_predictions"], "4B": ["rufus_rag_simulations"],
    "4C": ["listing_rewrites"], "FinOps": ["llm_call_logs"],
}
RUN_SCOPED = {"lexical_lint_results", "extracted_entities", "review_friction_insights", "fapat_attribute_patterns",
              "lsgt_brand_graph_edges", "pecos_esci_scores", "cosmo_relation_scores", "rankformer_predictions",
              "rufus_rag_simulations", "listing_rewrites", "llm_call_logs"}


async def main(asin: str) -> int:
    s = get_settings()
    assert s.LLM_MODE == "fixture" and s.INGEST_MODE == "fixture", "smoke test runs in fixture mode"
    engine, redis = make_engine(null_pool=True), Redis.from_url(s.REDIS_URL)
    failures: list[str] = []
    try:
        async with engine.begin() as conn:
            a = await fetch_one(conn, "SELECT a.asin_id FROM public.asins a JOIN public.tenants t USING (tenant_id) "
                                      "WHERE t.brand_name=:b AND a.asin=:a", b=s.TENANT_BRAND, a=asin)
        assert a, f"{asin} not seeded"
        aid = a["asin_id"]

        r1 = await run_full_asin_pipeline(engine, redis, aid, "phase1_full_baseline", "smoke_test")
        print("RUN 1 (phase1_full_baseline):", json.dumps(r1, indent=1, default=str))
        rid = r1["run_id"]
        print("\nRows per layer:")
        async with engine.begin() as conn:
            for layer, tables in TABLES.items():
                for t in tables:
                    if t in RUN_SCOPED:
                        n = (await fetch_one(conn, f"SELECT count(*) n FROM public.{t} WHERE run_id=:r", r=rid))["n"]
                    elif t == "query_intent_cache":
                        n = (await fetch_one(conn, f"SELECT count(*) n FROM public.{t}"))["n"]
                    elif t == "semantic_embeddings":
                        n = (await fetch_one(conn, f"SELECT count(*) n FROM public.{t} WHERE tenant_id="
                                                   "(SELECT tenant_id FROM public.asins WHERE asin_id=:a)", a=aid))["n"]
                    else:
                        n = (await fetch_one(conn, f"SELECT count(*) n FROM public.{t} WHERE asin_id=:a", a=aid))["n"]
                    print(f"  {layer:6} {t:28} {n:4}  {'OK' if n else 'EMPTY'}")
                    if not n:
                        failures.append(f"{layer}:{t} empty")
            run = await fetch_one(conn, "SELECT status, total_input_tokens, total_output_tokens, total_cost_usd "
                                        "FROM public.pipeline_runs WHERE run_id=:r", r=rid)
            print("  pipeline_runs:", run)
            if run["status"] != "completed" or not run["total_input_tokens"]:
                failures.append("pipeline_runs rollup")

        r2 = await run_full_asin_pipeline(engine, redis, aid, "phase2_weekly_delta", "smoke_test")
        async with engine.begin() as conn:
            calls = (await fetch_one(conn, "SELECT count(*) n FROM public.llm_call_logs WHERE run_id=:r",
                                     r=r2["run_id"]))["n"]
        print(f"\nRUN 2 (phase2_weekly_delta, unchanged PDP): status={r2['status']} llm_calls={calls}")
        if r2["status"] != "skipped_unchanged" or calls:
            failures.append("hash-diff gate")

        r3 = await run_full_asin_pipeline(engine, redis, aid, "phase1_full_baseline", "smoke_test")
        c = r3["counts"]
        print(f"RUN 3 (phase1 again): redis_hits={c.get('2b_redis_hits')} 2b_llm_queries={c.get('2b_llm_queries')} "
              f"embedding_cache_hits={c.get('3a_embedding_cache_hits')} status={r3['status']}")
        if c.get("2b_llm_queries") or not c.get("2b_redis_hits") or not c.get("3a_embedding_cache_hits"):
            failures.append("2B/3A caches")

        # 5. a run that fails records why and where in pipeline_runs
        async def _boom(ctx):
            raise RuntimeError("smoke test: forced failure in 2C")

        saved = list(pipeline.LAYERS)
        pipeline.LAYERS[:] = [(n, _boom if n == "2C" else fn) for n, fn in saved]
        try:
            await pipeline.run_full_asin_pipeline(engine, redis, aid, "phase1_full_baseline", "smoke_test")
            failures.append("forced failure did not raise")
        except RuntimeError:
            pass
        finally:
            pipeline.LAYERS[:] = saved
        async with engine.begin() as conn:
            r4 = await fetch_one(conn, "SELECT status, error, failed_layer, completed_at FROM public.pipeline_runs "
                                       "WHERE asin_id=:a ORDER BY started_at DESC LIMIT 1", a=aid)
        print(f"RUN 4 (forced failure): status={r4['status']} failed_layer={r4['failed_layer']} error={r4['error']!r}")
        if (r4["status"] != "failed" or r4["failed_layer"] != "2C" or not r4["completed_at"]
                or r4["error"] != "RuntimeError: smoke test: forced failure in 2C"):
            failures.append("failed run reason")
    finally:
        await redis.aclose()
        await engine.dispose()
    print("\nRESULT:", "PASS" if not failures else f"FAIL {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "B0DH4KZMP5")))
