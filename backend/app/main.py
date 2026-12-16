"""FastAPI web service."""
from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.db import fetch_all, fetch_one, insert, make_engine
from app.finops import warn_unpriced

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
s = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.engine = make_engine()
    app.state.redis = Redis.from_url(s.REDIS_URL)
    async with app.state.engine.begin() as conn:
        t = await fetch_one(conn, "SELECT tenant_id FROM public.tenants WHERE brand_name = :b", b=s.TENANT_BRAND)
    if not t:
        raise RuntimeError(f"tenant {s.TENANT_BRAND!r} not found; run sql/002_seed_hippotoys.sql")
    app.state.tenant_id = t["tenant_id"]
    warn_unpriced(s)
    yield
    await app.state.redis.aclose()
    await app.state.engine.dispose()


app = FastAPI(title="IntentGraph AI (RankMyASIN)", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=s.CORS_ORIGINS, allow_credentials=True,
                   allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])


# HTTPBearer registers a security scheme, so /docs shows an "Authorize" button.
# (A plain `authorization` header parameter is ignored by Swagger UI per the OpenAPI spec.)
bearer = HTTPBearer(auto_error=False, description="API_TOKEN from the web service's variables")


def require_token(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    if not s.API_TOKEN:
        return  # development only; get_settings() refuses production without a token
    expected = s.API_TOKEN.get_secret_value().strip()
    given = (creds.credentials.strip() if creds else "")
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "invalid or missing bearer token", headers={"WWW-Authenticate": "Bearer"})


async def _asin_row(asin: str) -> dict:
    async with app.state.engine.begin() as conn:
        row = await fetch_one(conn, "SELECT asin_id, asin FROM public.asins WHERE tenant_id=:t AND asin=:a",
                              t=app.state.tenant_id, a=asin.upper())
    if not row:
        raise HTTPException(404, f"ASIN {asin} is not registered for {s.TENANT_BRAND}")
    return row


@app.get("/health")
async def health():
    out = {"status": "ok", "db": False, "redis": False, "llm_mode": s.LLM_MODE, "ingest_mode": s.INGEST_MODE,
           # Railway sets this on deploys from GitHub; the after-deploy check matches it to the deployed commit
           "commit": os.environ.get("RAILWAY_GIT_COMMIT_SHA") or None}
    try:
        async with app.state.engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        out["db"] = True
    except Exception as e:  # noqa: BLE001
        out["status"], out["db_error"] = "degraded", type(e).__name__
    try:
        out["redis"] = bool(await app.state.redis.ping())
    except Exception as e:  # noqa: BLE001
        out["status"], out["redis_error"] = "degraded", type(e).__name__
    return out


@app.get("/asins", dependencies=[Depends(require_token)])
async def list_asins():
    async with app.state.engine.begin() as conn:
        return await fetch_all(conn, """
            SELECT a.asin, a.asin_id, a.product_group, a.is_monitored,
                   lr.status AS last_run_status, lr.started_at AS last_run_at,
                   rp.overall_readiness, rp.created_at AS readiness_at
            FROM public.asins a
            LEFT JOIN LATERAL (SELECT status, started_at FROM public.pipeline_runs r
                               WHERE r.asin_id = a.asin_id ORDER BY started_at DESC LIMIT 1) lr ON true
            LEFT JOIN LATERAL (SELECT overall_readiness, created_at FROM public.rankformer_predictions p
                               WHERE p.asin_id = a.asin_id ORDER BY created_at DESC LIMIT 1) rp ON true
            WHERE a.tenant_id = :t ORDER BY a.asin""", t=app.state.tenant_id)


@app.post("/runs/trigger/{asin}", status_code=202, dependencies=[Depends(require_token)])
async def trigger_run(asin: str, run_mode: Literal["phase1_full_baseline", "phase2_weekly_delta"] =
                      Query("phase2_weekly_delta")):
    from app.worker import run_full_asin_pipeline
    row = await _asin_row(asin)
    task = run_full_asin_pipeline.delay(str(row["asin_id"]), run_mode, "api")
    return {"task_id": task.id, "asin": row["asin"], "asin_id": str(row["asin_id"]), "run_mode": run_mode}


@app.get("/runs/{run_id}", dependencies=[Depends(require_token)])
async def get_run(run_id: UUID):
    async with app.state.engine.begin() as conn:
        run = await fetch_one(conn, "SELECT * FROM public.pipeline_runs WHERE run_id=:r AND tenant_id=:t",
                              r=run_id, t=app.state.tenant_id)
        if not run:
            raise HTTPException(404, "run not found")
        run["llm_calls"] = await fetch_all(conn, """SELECT sub_layer, model_name, count(*) calls,
            sum(uncached_in_tokens) uncached_in, sum(cached_in_tokens) cached_in, sum(output_tokens) output,
            sum(cost_usd) cost_usd FROM public.llm_call_logs WHERE run_id=:r GROUP BY 1,2 ORDER BY 1""", r=run_id)
    return run


AUDIT_TABLES = {
    "lint": "SELECT rule_code, severity, field_name, passed, message, evidence_snippet FROM public.lexical_lint_results WHERE run_id=:r ORDER BY passed, rule_code",
    "entities": "SELECT materials, excluded_materials, dimensions_weight, age_guidance, safety_certs, functional_claims, acoustic_sensory, catalog_conflicts FROM public.extracted_entities WHERE run_id=:r",
    "review_friction": "SELECT cluster_label, theme_type, sentiment, mention_count, share_pct, severity, representative_quotes, recommended_pdp_fix FROM public.review_friction_insights WHERE run_id=:r ORDER BY mention_count DESC",
    "fapat": "SELECT attribute_type, attribute_value, converting_query_count, total_query_volume, avg_cart_add_lift, cooccurrence_score, present_in_pdp, example_queries FROM public.fapat_attribute_patterns WHERE run_id=:r ORDER BY avg_cart_add_lift DESC NULLS LAST",
    "brand_graph": "SELECT e.edge_type, t.asin AS target_asin, e.shared_query_count, e.overlap_jaccard, e.shared_queries, e.recommendation FROM public.lsgt_brand_graph_edges e JOIN public.asins t ON t.asin_id=e.target_asin_id WHERE e.run_id=:r",
    "esci": "SELECT search_query, esci_label, cosine_similarity, confidence, rationale FROM public.pecos_esci_scores WHERE run_id=:r ORDER BY esci_label, cosine_similarity DESC",
    "cosmo": "SELECT relation_type, tail_entity, score, coverage, has_concrete_spec, evidence_quote, recommended_fix FROM public.cosmo_relation_scores WHERE run_id=:r ORDER BY score",
    "rufus": "SELECT question_rank, priority, intent_category, buyer_question, simulated_answer, answer_status, answerable, grounding_score, evidence_quotes, missing_info FROM public.rufus_rag_simulations WHERE run_id=:r ORDER BY question_rank",
    "readiness": "SELECT model_version, overall_readiness, component_scores, predicted_ctr_lift_pct, predicted_cvr_lift_pct, feature_vector FROM public.rankformer_predictions WHERE run_id=:r",
    "rewrites": "SELECT rewrite_id, status, regression_check_ok, keyword_retention_pct, proposed_title, proposed_item_highlights, proposed_bullets, proposed_description, proposed_backend_keywords, protected_keywords, lint_violations, change_rationale FROM public.listing_rewrites WHERE run_id=:r",
}


@app.get("/asins/{asin}/audit-report", dependencies=[Depends(require_token)])
async def audit_report(asin: str):
    row = await _asin_row(asin)
    async with app.state.engine.begin() as conn:
        run = await fetch_one(conn, """SELECT run_id, run_mode, status, triggered_by, started_at, completed_at,
                                              total_input_tokens, cached_input_tokens, total_output_tokens, total_cost_usd
                                       FROM public.pipeline_runs WHERE asin_id=:a AND status='completed'
                                       ORDER BY started_at DESC LIMIT 1""", a=row["asin_id"])
        if not run:
            raise HTTPException(404, f"no completed run for {asin} yet")
        snap = await fetch_one(conn, """SELECT snapshot_id, source_type, content_hash, title, bullets, description,
                                               price_usd, star_rating, review_count, captured_at
                                        FROM public.pdp_snapshots WHERE asin_id=:a AND captured_at <= COALESCE(:c, now())
                                        ORDER BY captured_at DESC LIMIT 1""", a=row["asin_id"], c=run["completed_at"])
        report = {"asin": row["asin"], "run": run, "snapshot": snap}
        for key, sql in AUDIT_TABLES.items():
            report[key] = await fetch_all(conn, sql, r=run["run_id"])
    report["readiness"] = report["readiness"][0] if report["readiness"] else None
    report["entities"] = report["entities"][0] if report["entities"] else None
    return report


class ListingBody(BaseModel):
    title: str = Field(min_length=5, max_length=500)
    bullets: list[str] = Field(default_factory=list, max_length=10)
    description: str | None = Field(default=None, max_length=10000)
    backend_keywords: str | None = Field(default=None, max_length=1000)
    a_plus_text: str | None = Field(default=None, max_length=20000)
    price_usd: float | None = Field(default=None, ge=0)


@app.post("/asins/{asin}/listing", status_code=201, dependencies=[Depends(require_token)])
async def submit_listing(asin: str, body: ListingBody, trigger: bool = Query(False)):
    """Save listing text your team provides (INGEST_MODE=manual). Optionally queue a full run."""
    from app.layers.layer1_ingest import content_hash
    row = await _asin_row(asin)
    pdp = body.model_dump()
    pdp["bullets"] = [b.strip() for b in pdp["bullets"] if b and b.strip()]
    h = content_hash(pdp)
    async with app.state.engine.begin() as conn:
        same = await fetch_one(conn, """SELECT snapshot_id FROM public.pdp_snapshots WHERE asin_id=:a
                                        AND source_type='manual' ORDER BY captured_at DESC LIMIT 1""", a=row["asin_id"])
        prev_hash = await fetch_one(conn, "SELECT content_hash FROM public.pdp_snapshots WHERE snapshot_id=:s",
                                    s=same["snapshot_id"]) if same else None
        if prev_hash and prev_hash["content_hash"] == h:
            snapshot_id, created = same["snapshot_id"], False
        else:
            snapshot_id = await insert(conn, "pdp_snapshots", {
                "tenant_id": app.state.tenant_id, "asin_id": row["asin_id"], "source_type": "manual",
                "content_hash": h, "title": pdp["title"], "bullets": pdp["bullets"],
                "description": pdp["description"], "backend_keywords": pdp["backend_keywords"],
                "a_plus_text": pdp["a_plus_text"], "raw_attributes": {"entered_via": "api"},
                "price_usd": pdp["price_usd"]}, returning="snapshot_id")
            created = True
    out = {"asin": row["asin"], "snapshot_id": str(snapshot_id), "content_hash": h, "new_snapshot": created,
           "ingest_mode": s.INGEST_MODE}
    if trigger:
        from app.worker import run_full_asin_pipeline
        out["task_id"] = run_full_asin_pipeline.delay(str(row["asin_id"]), "phase1_full_baseline", "api").id
    return out


class FreeReportBody(BaseModel):
    asin: str = Field(pattern=r"^[A-Za-z0-9]{10}$")
    keywords: str | None = Field(default=None, max_length=120,
                                 description="competitor search phrase; default: product words of the title")
    marketplace_id: str = "ATVPDKIKX0DER"
    competitor_asins: list[str] | None = Field(default=None, max_length=10,
                                               description="optional: compare against these ASINs instead of searching")
    requested_by: str | None = Field(default=None, max_length=120)


@app.post("/free/reports", status_code=202, dependencies=[Depends(require_token)])
async def create_free(body: FreeReportBody):
    """Free-tier report for ANY ASIN (catalog data + top competitors). Runs on the worker; poll GET."""
    from app.free_report import create_free_report
    from app.worker import run_free_report_task
    rid = await create_free_report(app.state.engine, app.state.tenant_id, body.asin.upper(), body.marketplace_id,
                                   body.keywords, body.requested_by,
                                   [a.strip().upper() for a in body.competitor_asins or [] if a.strip()])
    task = run_free_report_task.delay(rid)
    return {"report_id": rid, "task_id": task.id, "status": "queued", "poll": f"/free/reports/{rid}"}


@app.get("/free/reports/{report_id}", dependencies=[Depends(require_token)])
async def get_free(report_id: UUID):
    async with app.state.engine.begin() as conn:
        row = await fetch_one(conn, """SELECT report_id, asin, marketplace_id, keywords, status, error, total_cost_usd,
                                              created_at, completed_at, report FROM public.free_reports
                                       WHERE report_id=:r AND tenant_id=:t""", r=report_id, t=app.state.tenant_id)
    if not row:
        raise HTTPException(404, "report not found")
    return row


@app.get("/catalog/probe", dependencies=[Depends(require_token)])
async def catalog_probe(asins: str = Query(..., description="comma-separated ASINs, max 10"),
                        keywords: str | None = Query(None, description="optional: find top competitor ASINs"),
                        limit: int = Query(5, ge=1, le=10)):
    """Read-only test: what the Catalog Items API returns for ANY ASIN (free-tier data source)."""
    if s.INGEST_MODE != "sp_api":
        raise HTTPException(409, "catalog probe needs INGEST_MODE=sp_api")
    lst = [a.strip().upper() for a in asins.split(",") if a.strip()][:10]
    from app.layers.catalog_probe import CatalogProbe
    return await CatalogProbe(s).run(lst, keywords, limit)


class ApproveBody(BaseModel):
    approved_by: str = Field(min_length=2, max_length=120)


@app.post("/rewrites/{rewrite_id}/approve", dependencies=[Depends(require_token)])
async def approve_rewrite(rewrite_id: UUID, body: ApproveBody):
    async with app.state.engine.begin() as conn:
        rw = await fetch_one(conn, "SELECT status, regression_check_ok FROM public.listing_rewrites "
                                   "WHERE rewrite_id=:r AND tenant_id=:t FOR UPDATE", r=rewrite_id, t=app.state.tenant_id)
        if not rw:
            raise HTTPException(404, "rewrite not found")
        if not rw["regression_check_ok"]:
            raise HTTPException(409, "rewrite failed the zero-regression check and cannot be approved")
        if rw["status"] != "pending_review":
            raise HTTPException(409, f"rewrite is already {rw['status']}")
        return await fetch_one(conn, """UPDATE public.listing_rewrites SET status='approved', approved_by=:b, approved_at=now()
                                        WHERE rewrite_id=:r RETURNING rewrite_id, status, approved_by, approved_at""",
                               r=rewrite_id, b=body.approved_by)
