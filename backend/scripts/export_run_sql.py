"""Export one pipeline run (and the inputs it used) as idempotent SQL, to replay on another database.

  python -m scripts.export_run_sql <run_id> [--trim] > run.sql

--trim keeps every run-scoped row but only the latest SQP week for the run's ASIN
and two embeddings (PDP + one query), to keep the script small.

Used by the smoke test to verify fixture-run rows against the production schema
(types, CHECK constraints, FKs, halfvec) through the Supabase SQL editor or MCP.
"""
from __future__ import annotations

import asyncio
import json
import sys

from app.db import fetch_all, fetch_one, make_engine

ORDER = [  # FK-safe insert order: (table, where-clause)
    ("pipeline_runs", "run_id = :r"),
    ("pdp_snapshots", "snapshot_id = :snap"),
    ("sp_api_sqp_weekly", "tenant_id = :t"),
    ("sp_api_traffic_weekly", "asin_id = :a"),
    ("serp_snapshots", "asin_id = :a AND captured_at <= :done"),
    ("customer_reviews_qa", "asin_id = :a"),
    ("llm_call_logs", "run_id = :r"),
    ("lexical_lint_results", "run_id = :r"),
    ("extracted_entities", "run_id = :r"),
    ("review_friction_insights", "run_id = :r"),
    ("query_intent_cache", "true"),
    ("fapat_attribute_patterns", "run_id = :r"),
    ("lsgt_brand_graph_edges", "run_id = :r"),
    ("semantic_embeddings", "tenant_id = :t"),
    ("pecos_esci_scores", "run_id = :r"),
    ("cosmo_relation_scores", "run_id = :r"),
    ("rankformer_predictions", "run_id = :r"),
    ("rufus_rag_simulations", "run_id = :r"),
    ("listing_rewrites", "run_id = :r"),
]


def _compact_vec(txt: str) -> str:
    vals = json.loads(txt)
    return "[" + ",".join("0" if v == 0 else f"{v:.4g}" for v in vals) + "]"


TRIM = {
    "sp_api_sqp_weekly": "asin_id = :a AND week_start_date = (SELECT max(week_start_date) FROM public.sp_api_sqp_weekly WHERE asin_id = :a)",
    "semantic_embeddings": "tenant_id = :t AND (object_type = 'pdp' OR object_ref = (SELECT min(object_ref) FROM public.semantic_embeddings WHERE object_type = 'search_query'))",
}


async def main(run_id: str, trim: bool = False) -> None:
    engine = make_engine(null_pool=True)
    out = ["BEGIN;"]
    async with engine.begin() as conn:
        run = await fetch_one(conn, "SELECT * FROM public.pipeline_runs WHERE run_id = :r", r=run_id)
        snap = await fetch_one(conn, "SELECT snapshot_id FROM public.lexical_lint_results WHERE run_id=:r LIMIT 1", r=run_id)
        params = {"r": run_id, "t": run["tenant_id"], "a": run["asin_id"], "snap": snap["snapshot_id"],
                  "done": run["completed_at"]}
        for table, where in ORDER:
            if trim and table in TRIM:
                where = TRIM[table]
            cols = "*, embedding::text AS embedding" if table == "semantic_embeddings" else "*"
            used = {k: v for k, v in params.items() if f":{k}" in where}
            rows = await fetch_all(conn, f"SELECT {cols} FROM public.{table} WHERE {where}", **used)
            if not rows:
                continue
            for row in rows:
                if table == "semantic_embeddings":
                    row["embedding"] = _compact_vec(row["embedding"])
            payload = json.dumps(rows, default=str, ensure_ascii=False, separators=(",", ":")).replace("'", "''")
            out.append(f"INSERT INTO public.{table} SELECT * FROM jsonb_populate_recordset(NULL::public.{table}, "
                       f"'{payload}'::jsonb) ON CONFLICT DO NOTHING;")
    out.append("COMMIT;")
    await engine.dispose()
    print("\n".join(out))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], "--trim" in sys.argv))
