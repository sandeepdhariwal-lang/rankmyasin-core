"""FastAPI web service."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
import logging
import os
from contextlib import asynccontextmanager, AsyncExitStack
import hmac
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.auth import require_token, require_tracker_token  # scoped auth, see app/auth.py (D-016)
from app.config import get_settings
from app.db import fetch_all, fetch_one, insert, make_engine
from app.push_gates import Claim, FactLine, fact_sheet_hash, push_gates, truth_gate
from app.finops import warn_unpriced
from app.mcp_api import configure_runtime, mcp_server

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


class _RedactAdsOAuthCallbackQuery(logging.Filter):
    """Prevent Uvicorn access logs from recording one-time OAuth codes and state values."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            request_path = args[2]
            if isinstance(request_path, str) and "/ads/oauth/callback" in request_path:
                record.args = (*args[:2], "/ads/oauth/callback", *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactAdsOAuthCallbackQuery())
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
    configure_runtime(app.state.engine, app.state.tenant_id)
    warn_unpriced(s)
    if s.crawler_configured and s.sp_api_credentials_present():
        # D-016: crawler credentials and jobs belong on the separate tracker service
        # (SERVICE_ROLE=tracker), not in the process that holds the SP-API app's credentials.
        logging.getLogger("app.main").error(
            "CRAWLBASE_TOKEN is set alongside SP-API credentials in this service. Move CRAWLBASE_TOKEN "
            "(and CRAWLBASE_JAVASCRIPT_TOKEN) to the tracker service; see README 'Rank tracker service'.")
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(mcp_server.session_manager.run())
        yield
    await app.state.redis.aclose()
    await app.state.engine.dispose()


app = FastAPI(title="IntentGraph AI (RankMyASIN)", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=s.CORS_ORIGINS, allow_credentials=True,
                   allow_methods=["GET", "POST", "PUT", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])

@app.middleware("http")
async def protect_mcp_endpoint(request, call_next):
    """Require a dedicated MCP bearer secret; never accept API_TOKEN or tracker tokens."""
    if request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
        expected = s.MCP_API_TOKEN.get_secret_value().strip() if s.MCP_API_TOKEN else ""
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if s.SERVICE_ROLE == "tracker" or not expected:
            return JSONResponse({"detail": "MCP endpoint is not enabled"}, status_code=404)
        if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
            return JSONResponse({"detail": "invalid or missing MCP bearer token"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
    return await call_next(request)



class SPAPIConnectionInput(BaseModel):
    seller_id: str = Field(min_length=3, max_length=64)
    refresh_token: str = Field(min_length=20, max_length=4096)


@app.put("/sp-api/connections/{marketplace}", dependencies=[Depends(require_token)])
async def save_sp_api_connection(marketplace: Literal["US", "UK", "DE", "AU"],
                                 body: SPAPIConnectionInput):
    """Admin-only setup for one marketplace. The refresh token is encrypted before persistence."""
    from app.sp_api_connections import MARKETPLACE_CONFIG, encrypt_refresh_token
    marketplace_id, region = MARKETPLACE_CONFIG[marketplace]
    encrypted = encrypt_refresh_token(body.refresh_token, s, app.state.tenant_id, marketplace_id)
    async with app.state.engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO public.sp_api_connections
                (tenant_id, marketplace_id, marketplace_code, region, seller_id, refresh_token_ciphertext, status)
            VALUES (:tenant_id, :marketplace_id, :marketplace_code, :region, :seller_id, :ciphertext, 'active')
            ON CONFLICT (tenant_id, marketplace_id) DO UPDATE SET
                marketplace_code = EXCLUDED.marketplace_code,
                region = EXCLUDED.region,
                seller_id = EXCLUDED.seller_id,
                refresh_token_ciphertext = EXCLUDED.refresh_token_ciphertext,
                status = 'active',
                updated_at = now(),
                authorized_at = now()
        """), {"tenant_id": app.state.tenant_id, "marketplace_id": marketplace_id,
               "marketplace_code": marketplace, "region": region, "seller_id": body.seller_id,
               "ciphertext": encrypted})
    return {"marketplace": marketplace, "marketplace_id": marketplace_id, "status": "active",
            "seller_id": body.seller_id, "token_stored": True}


# Register the specific /track/groups routes before /track/{asin}; otherwise
# the generic ASIN route captures "groups" and returns "tracked ASIN not found".
from app.rank_tracker_groups_api import router as rank_tracker_groups_router
app.include_router(rank_tracker_groups_router, dependencies=[Depends(require_tracker_token)])

from app.rank_tracker_api import router as rank_tracker_router
app.include_router(rank_tracker_router, dependencies=[Depends(require_tracker_token)])

from app.serp_import_api import router as serp_import_router
app.include_router(serp_import_router, dependencies=[Depends(require_tracker_token)])

from app.ads_api import router as ads_api_router
app.include_router(ads_api_router)
from app.ads_search_terms import router as ads_search_terms_router  # noqa: E402
app.include_router(ads_search_terms_router)


async def _asin_row(asin: str) -> dict:
    async with app.state.engine.begin() as conn:
        row = await fetch_one(conn, "SELECT asin_id, asin, marketplace_id FROM public.asins WHERE tenant_id=:t AND asin=:a",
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
                        marketplace: Literal["US", "UK", "DE", "AU"] = "US",
                        keywords: str | None = Query(None, description="optional: find top competitor ASINs"),
                        limit: int = Query(5, ge=1, le=10)):
    """Read-only test: what the Catalog Items API returns for ANY ASIN (free-tier data source)."""
    if s.INGEST_MODE != "sp_api":
        raise HTTPException(409, "catalog probe needs INGEST_MODE=sp_api")
    lst = [a.strip().upper() for a in asins.split(",") if a.strip()][:10]
    from app.sp_api_connections import MARKETPLACE_CONFIG, load_sp_api_connection
    from app.layers.catalog_probe import CatalogProbe
    marketplace_id, _ = MARKETPLACE_CONFIG[marketplace]
    connection = await load_sp_api_connection(app.state.engine, s, app.state.tenant_id, marketplace_id)
    return await CatalogProbe(s, connection).run(lst, keywords, limit)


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


# ---- Listing push (Listings Items API). Preview -> named approval -> live patch -> read-back. ----
# Nothing reaches the live listing without POST /listing-changes/{id}/approve naming a person and
# repeating the ASIN. The live patch sends exactly the patches Amazon validated in the preview.

async def _pusher(asin_row: dict | None = None, marketplace_id: str | None = None):
    if s.INGEST_MODE != "sp_api":
        raise HTTPException(409, "listing push needs INGEST_MODE=sp_api")
    from app.listing_push import ListingPusher
    from app.sp_api_connections import load_sp_api_connection
    mid = (asin_row or {}).get("marketplace_id") or marketplace_id or "ATVPDKIKX0DER"
    connection = await load_sp_api_connection(app.state.engine, s, app.state.tenant_id, mid)
    return ListingPusher(s, connection)


async def _own_asin_row(asin: str) -> dict:
    row = await _asin_row(asin)
    async with app.state.engine.begin() as conn:
        comp = await fetch_one(conn, "SELECT is_competitor FROM public.asins WHERE asin_id=:a", a=row["asin_id"])
    if comp and comp["is_competitor"]:
        raise HTTPException(409, f"{asin} is a competitor ASIN; only your own listings can be edited")
    return row


@app.get("/asins/{asin}/listing/live", dependencies=[Depends(require_token)])
async def live_listing(asin: str):
    """Read-only: the editable fields as Amazon holds them now, with SKU and product type."""
    row = await _own_asin_row(asin)
    try:
        found = await (await _pusher(row)).find(row["asin"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    return {"asin": row["asin"], "sku": found["sku"], "product_type": found["product_type"],
            "skus_for_asin": found["skus_for_asin"], "current": found["current"]}


@app.get("/asins/{asin}/listing/attributes", dependencies=[Depends(require_token)])
async def listing_attributes(asin: str):
    """Read-only: every attribute Amazon holds on your listing for this ASIN, as Amazon returns it."""
    row = await _own_asin_row(asin)
    try:
        found = await (await _pusher(row)).find(row["asin"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    return {"asin": row["asin"], "sku": found["sku"], "product_type": found["product_type"],
            "attributes": found["attributes"]}


@app.get("/product-types/{product_type}/definition", dependencies=[Depends(require_token)])
async def product_type_definition(product_type: str,
                                  marketplace_id: str = Query("ATVPDKIKX0DER"),
                                  requirements: Literal["LISTING", "LISTING_PRODUCT_ONLY", "LISTING_OFFER_ONLY"] = "LISTING"):
    """Read-only: Amazon's attribute definitions (JSON Schema) for a product type, e.g. TEETHER."""
    from app.listing_push import product_type_definition as ptd
    return await ptd(await _pusher(marketplace_id=marketplace_id), product_type.upper(), requirements)


class ListingChangeBody(BaseModel):
    proposed: dict = Field(default_factory=dict,
                           description="fields to change: title, bullets, description, backend_keywords, "
                                       "item_highlights, age_range_description, care_instructions")
    attributes: dict = Field(default_factory=dict,
                             description="structured attributes to change (listing_push.CHECK_ATTRS): name -> values")
    claims: list[Claim] = Field(default_factory=list,
                                description="every claim in the changed fields, the fact sheet lines it rests on, "
                                            "and its verdict; the truth gate needs at least one per changed field")
    note: str | None = Field(default=None, max_length=2000)


class ListingCheckBody(BaseModel):
    proposed: dict = Field(default_factory=dict, description="text fields, as for a listing change")
    attributes: dict = Field(default_factory=dict, description="structured attributes: name -> list of values")
    claims: list[Claim] = Field(default_factory=list)


@app.post("/asins/{asin}/listing/check", dependencies=[Depends(require_token)])
async def check_listing_change(asin: str, body: ListingCheckBody):
    """Check only: Amazon's VALIDATION_PREVIEW of a proposed edit, with the truth gate's verdict for the text
    fields. Nothing is stored, nothing goes live, and it never opens a change, so a running test stays clean."""
    from app.listing_push import build_attribute_patches, build_patches, changed_fields, diff, validate_proposed
    problems = [p for p in validate_proposed(body.proposed) if p != "nothing to change"] if body.proposed else []
    row = await _own_asin_row(asin)
    pusher = await _pusher(row)
    try:
        found = await pusher.find(row["asin"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    patches = build_patches(body.proposed, found["current"], pusher.marketplace_id) if body.proposed else []
    attr_patches, bad = build_attribute_patches(body.attributes, found["attributes"], pusher.marketplace_id)
    problems += bad
    if problems:
        raise HTTPException(422, problems)
    if not patches and not attr_patches:
        raise HTTPException(409, "the live listing already has these values; nothing to check")
    async with app.state.engine.begin() as conn:
        sheet = await _current_fact_sheet(conn, row["asin_id"])
    truth = truth_gate(changed_fields(patches), body.claims, sheet["line_keys"] if sheet else None) if patches else []
    preview = await pusher.patch(found["sku"], found["product_type"], patches + attr_patches, preview=True)
    before = {p["path"].rsplit("/", 1)[-1]: found["attributes"].get(p["path"].rsplit("/", 1)[-1]) for p in attr_patches}
    return {"asin": row["asin"], "sku": found["sku"], "product_type": found["product_type"], "stored": False,
            "amazon_preview_status": preview["status"], "issues": preview["issues"], "truth_blocks": truth,
            "diff": diff(body.proposed, found["current"]) if body.proposed else [],
            "attribute_diff": [{"attribute": p["path"].rsplit("/", 1)[-1],
                                "before": before[p["path"].rsplit("/", 1)[-1]], "after": p["value"]}
                               for p in attr_patches]}


async def _current_fact_sheet(conn, asin_id) -> dict | None:
    sheet = await fetch_one(conn, """SELECT fact_sheet_id, version, version_hash FROM public.seller_fact_sheets
                                     WHERE asin_id=:a AND tenant_id=:t AND is_current""", a=asin_id, t=app.state.tenant_id)
    if not sheet:
        return None
    lines = await fetch_all(conn, "SELECT line_key FROM public.seller_fact_lines WHERE fact_sheet_id=:f",
                            f=sheet["fact_sheet_id"])
    sheet["line_keys"] = {r["line_key"] for r in lines}
    return sheet


async def _insert_claims(conn, change_id, claims: list[Claim], fact_sheet_id) -> None:
    for c in claims:
        await conn.execute(text("""INSERT INTO public.change_claims
                                   (change_id, field, claim_text, fact_sheet_id, line_keys, verdict, verdict_by)
                                   VALUES (:c, :f, :t, :s, :k, :v, :b)"""),
                           {"c": change_id, "f": c.field, "t": c.text, "s": fact_sheet_id, "k": list(c.line_keys),
                            "v": c.verdict, "b": c.verdict_by})


@app.post("/asins/{asin}/listing/changes", status_code=201, dependencies=[Depends(require_token)])
async def preview_listing_change(asin: str, body: ListingChangeBody):
    """Record a proposed edit, run the truth gate, then Amazon's VALIDATION_PREVIEW. The live listing does not change.

    A change whose claims fail the truth gate is stored as truth_blocked (so rejected claims are kept for
    learning) and never reaches Amazon's preview or the approval step."""
    from app.listing_push import (build_attribute_patches, build_patches, changed_fields, diff, has_errors,
                                  validate_proposed)
    problems = validate_proposed(body.proposed) if body.proposed or not body.attributes else []
    if problems:
        raise HTTPException(422, problems)
    row = await _own_asin_row(asin)
    pusher = await _pusher(row)
    try:
        found = await pusher.find(row["asin"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    patches = build_patches(body.proposed, found["current"], pusher.marketplace_id) if body.proposed else []
    attr_patches, bad = build_attribute_patches(body.attributes, found["attributes"], pusher.marketplace_id)
    if bad:
        raise HTTPException(422, bad)
    patches += attr_patches
    if not patches:
        raise HTTPException(409, "the live listing already has these values; nothing to change")
    fields = changed_fields(patches)
    async with app.state.engine.begin() as conn:
        sheet = await _current_fact_sheet(conn, row["asin_id"])
    blocks = truth_gate(fields, body.claims, sheet["line_keys"] if sheet else None)
    base = {"tenant_id": app.state.tenant_id, "asin_id": row["asin_id"], "sku": found["sku"],
            "product_type": found["product_type"],
            "proposed": {**body.proposed, **({"_attributes": body.attributes} if body.attributes else {})},
            "before_values": {**found["current"],
                              **({"_attributes": {a: found["attributes"].get(a) for a in body.attributes}}
                                 if body.attributes else {})},
            "patches": patches, "note": body.note, "fact_sheet_id": sheet["fact_sheet_id"] if sheet else None}
    if blocks:
        async with app.state.engine.begin() as conn:
            change_id = await insert(conn, "listing_changes", {**base, "status": "truth_blocked",
                                                               "experiment_status": "NOT_PUSHED"}, returning="change_id")
            await _insert_claims(conn, change_id, body.claims, base["fact_sheet_id"])
        raise HTTPException(422, {"change_id": str(change_id), "status": "truth_blocked", "blocks": blocks})
    preview = await pusher.patch(found["sku"], found["product_type"], patches, preview=True)
    status = "preview_failed" if has_errors(preview["issues"]) or preview["status"] == "INVALID" else "previewed"
    try:
        async with app.state.engine.begin() as conn:
            change_id = await insert(conn, "listing_changes", {
                **base, "status": status, "preview_issues": preview["issues"],
                "experiment_status": "PENDING_APPROVAL" if status == "previewed" else "NOT_PUSHED"},
                returning="change_id")
            await _insert_claims(conn, change_id, body.claims, base["fact_sheet_id"])
    except IntegrityError as e:
        if "listing_changes_one_open_experiment" in str(e):
            raise HTTPException(409, "ISOLATION: this ASIN already has an open experiment; finish or discard it first")
        raise
    return {"change_id": str(change_id), "status": status, "asin": row["asin"], "sku": found["sku"],
            "product_type": found["product_type"], "amazon_preview_status": preview["status"],
            "issues": preview["issues"], "diff": diff(body.proposed, found["current"]),
            "attribute_diff": [{"attribute": a, "before": found["attributes"].get(a), "after": v}
                               for a, v in body.attributes.items()],
            "fact_sheet_version": sheet["version"],
            "next": (f"POST /listing-changes/{change_id}/approve" if status == "previewed"
                     else "fix the ERROR issues and preview again")}


@app.get("/listing-changes/{change_id}", dependencies=[Depends(require_token)])
async def get_listing_change(change_id: UUID):
    async with app.state.engine.begin() as conn:
        row = await fetch_one(conn, "SELECT * FROM public.listing_changes WHERE change_id=:c AND tenant_id=:t",
                              c=change_id, t=app.state.tenant_id)
    if not row:
        raise HTTPException(404, "change not found")
    return row


class PushApproveBody(BaseModel):
    approved_by: str = Field(min_length=2, max_length=120)
    confirm_asin: str = Field(pattern=r"^[A-Za-z0-9]{10}$", description="repeat the ASIN, as a deliberate confirmation")


async def _gate_facts(conn, ch: dict) -> dict:
    """Everything the push gates need, read from the database for one change."""
    sheet = await _current_fact_sheet(conn, ch["asin_id"])
    claims = await fetch_all(conn, "SELECT field, claim_text, line_keys, verdict, verdict_by FROM public.change_claims "
                                   "WHERE change_id=:c", c=ch["change_id"])
    freeze = await fetch_one(conn, """SELECT max(freeze_until) AS until FROM public.asin_freezes
                                      WHERE asin_id=:a AND freeze_from <= now() AND freeze_until > now()""",
                             a=ch["asin_id"])
    others = await fetch_one(conn, """SELECT count(*) AS n FROM public.listing_changes WHERE asin_id=:a
                                      AND change_id<>:c AND experiment_status IN ('PENDING_APPROVAL','ACTIVE_MEASURING')""",
                             a=ch["asin_id"], c=ch["change_id"])
    weeks = await fetch_one(conn, """SELECT count(DISTINCT week_start_date) AS n FROM public.sp_api_sqp_weekly
                                     WHERE asin_id=:a AND week_start_date < current_date""", a=ch["asin_id"])
    return {"sheet": sheet, "freeze_until": freeze["until"] if freeze else None,
            "others": int(others["n"]), "sqp_weeks": int(weeks["n"]),
            "claims": [Claim(field=c["field"], text=c["claim_text"], line_keys=list(c["line_keys"] or []),
                             verdict=c["verdict"], verdict_by=c["verdict_by"]) for c in claims]}


@app.post("/listing-changes/{change_id}/approve", dependencies=[Depends(require_token)])
async def approve_listing_change(change_id: UUID, body: PushApproveBody):
    """The only call that changes the live listing. Sends exactly the patches Amazon previewed.

    Before it sends anything it re-runs every push gate: truth (claims ENTAILED against the current fact
    sheet, which must be the one the change was proposed against), freeze, one open experiment per ASIN,
    and an 8-week SQP baseline. After a successful push the ASIN is frozen for 14 days of measurement."""
    from datetime import datetime, timedelta, timezone

    from app.listing_push import changed_fields, has_errors
    async with app.state.engine.begin() as conn:
        ch = await fetch_one(conn, """SELECT c.*, a.asin, a.marketplace_id FROM public.listing_changes c JOIN public.asins a USING (asin_id)
                                      WHERE c.change_id=:c AND c.tenant_id=:t FOR UPDATE""",
                             c=change_id, t=app.state.tenant_id)
        if not ch:
            raise HTTPException(404, "change not found")
        if ch["status"] != "previewed":
            raise HTTPException(409, f"change is {ch['status']}; only a previewed change can be approved")
        if has_errors(ch["preview_issues"]):
            raise HTTPException(409, "Amazon's preview returned errors")
        if body.confirm_asin.upper() != ch["asin"]:
            raise HTTPException(422, f"confirm_asin does not match this change's ASIN ({ch['asin']})")
        g = await _gate_facts(conn, ch)
        now = datetime.now(timezone.utc)
        blocks = push_gates(now=now, changed_fields=changed_fields(ch["patches"] or []), claims=g["claims"],
                            fact_line_keys=g["sheet"]["line_keys"] if g["sheet"] else None,
                            active_freeze_until=g["freeze_until"], other_open_experiments=g["others"],
                            sqp_weeks_loaded=g["sqp_weeks"])
        if g["sheet"] and ch["fact_sheet_id"] != g["sheet"]["fact_sheet_id"]:
            blocks.append("TRUTH: the fact sheet changed since this change was proposed; propose it again")
        if blocks:
            raise HTTPException(409, {"blocks": blocks})
        pusher = await _pusher({"marketplace_id": ch["marketplace_id"]})
        found = await pusher.find(ch["asin"])
        if found["sku"] != ch["sku"]:
            raise HTTPException(409, "the listing's SKU changed since the preview; preview again")
        before = ch["before_values"] or {}
        changed = [k for k in ch["proposed"] if k != "_attributes"
                   and found["current"].get(k) != before.get(k)]
        changed += [a for a in (ch["proposed"].get("_attributes") or {})
                    if found["attributes"].get(a) != (before.get("_attributes") or {}).get(a)]
        if changed:
            raise HTTPException(409, f"the live listing changed since the preview ({', '.join(changed)}); preview again")
        res = await pusher.patch(ch["sku"], ch["product_type"], ch["patches"], preview=False)
        ok = res["status"] == "ACCEPTED" and not has_errors(res["issues"])
        until = now + timedelta(days=14)
        out = await fetch_one(conn, """UPDATE public.listing_changes SET status=:st, approved_by=:b, approved_at=now(),
                                          applied_at=CASE WHEN :ok THEN now() END, submit_response=CAST(:r AS jsonb),
                                          experiment_status=:es, freeze_until=CASE WHEN :ok THEN :u END
                                        WHERE change_id=:c RETURNING change_id, status, experiment_status, approved_by,
                                          approved_at, applied_at, freeze_until, submit_response""",
                              st="submitted" if ok else "rejected", b=body.approved_by, ok=ok,
                              r=json.dumps(res), es="ACTIVE_MEASURING" if ok else "NOT_PUSHED", u=until, c=change_id)
        if ok:
            await insert(conn, "asin_freezes", {"tenant_id": app.state.tenant_id, "asin_id": ch["asin_id"],
                                                "freeze_until": until, "change_id": change_id,
                                                "reason": "14-day measurement window after a push"})
        return out


@app.post("/listing-changes/{change_id}/discard", dependencies=[Depends(require_token)])
async def discard_listing_change(change_id: UUID):
    """Drop a change that was previewed but will not be pushed, which frees the ASIN for another experiment."""
    async with app.state.engine.begin() as conn:
        row = await fetch_one(conn, """UPDATE public.listing_changes SET status='discarded', experiment_status='NOT_PUSHED'
                                       WHERE change_id=:c AND tenant_id=:t AND status IN ('draft','previewed','preview_failed')
                                       RETURNING change_id, status, experiment_status""", c=change_id, t=app.state.tenant_id)
    if not row:
        raise HTTPException(409, "only a change that was not pushed can be discarded")
    return row


class ConcludeBody(BaseModel):
    verdict: Literal["VALIDATED_WIN", "NEUTRAL", "REGRESSION"]
    concluded_by: str = Field(min_length=2, max_length=120, description="the person who read the result")
    note: str = Field(min_length=3, max_length=2000, description="the readout the verdict rests on")


@app.post("/listing-changes/{change_id}/conclude", dependencies=[Depends(require_token)])
async def conclude_listing_change(change_id: UUID, body: ConcludeBody):
    """Close a pushed change's measurement with a person's verdict, after its 14-day window, so the ASIN is
    free for its next experiment. Never automatic: the verdict comes from whoever read the result."""
    from datetime import datetime, timezone
    async with app.state.engine.begin() as conn:
        ch = await fetch_one(conn, """SELECT change_id, experiment_status, freeze_until, note FROM public.listing_changes
                                      WHERE change_id=:c AND tenant_id=:t FOR UPDATE""", c=change_id, t=app.state.tenant_id)
        if not ch:
            raise HTTPException(404, "change not found")
        if ch["experiment_status"] != "ACTIVE_MEASURING":
            raise HTTPException(409, f"experiment is {ch['experiment_status']}; only an active measurement can be concluded")
        if ch["freeze_until"] and datetime.now(timezone.utc) < ch["freeze_until"]:
            raise HTTPException(409, f"the measurement window runs until {ch['freeze_until'].isoformat()}")
        stamp = f"[{datetime.now(timezone.utc).date()} {body.verdict} by {body.concluded_by}] {body.note}"
        return await fetch_one(conn, """UPDATE public.listing_changes SET experiment_status=:v,
                                          note=concat_ws(E'\n', note, CAST(:n AS text))
                                        WHERE change_id=:c RETURNING change_id, status, experiment_status, note""",
                               v=body.verdict, n=stamp, c=change_id)


class FactSheetBody(BaseModel):
    lines: list[FactLine] = Field(min_length=1)
    confirmed_by: str = Field(min_length=2, max_length=120)
    confirmed_at: str = Field(description="ISO date or timestamp the seller confirmed these facts")
    open_questions: list[str] = Field(default_factory=list)


@app.post("/asins/{asin}/fact-sheets", status_code=201, dependencies=[Depends(require_token)])
async def create_fact_sheet(asin: str, body: FactSheetBody):
    """Save a new version of the seller's confirmed facts. Earlier versions stay; lines are never edited."""
    keys = [l.line_key for l in body.lines]
    if len(keys) != len(set(keys)):
        raise HTTPException(422, "line keys must be unique")
    row = await _own_asin_row(asin)
    h = fact_sheet_hash(body.lines)
    async with app.state.engine.begin() as conn:
        same = await fetch_one(conn, "SELECT version FROM public.seller_fact_sheets WHERE asin_id=:a AND version_hash=:h",
                               a=row["asin_id"], h=h)
        if same:
            raise HTTPException(409, f"these facts are already version {same['version']}")
        v = await fetch_one(conn, "SELECT coalesce(max(version), 0) + 1 AS v FROM public.seller_fact_sheets WHERE asin_id=:a",
                            a=row["asin_id"])
        await conn.execute(text("UPDATE public.seller_fact_sheets SET is_current=false WHERE asin_id=:a AND is_current"),
                           {"a": row["asin_id"]})
        sheet_id = await insert(conn, "seller_fact_sheets", {
            "tenant_id": app.state.tenant_id, "asin_id": row["asin_id"], "version": v["v"], "version_hash": h,
            "confirmed_by": body.confirmed_by, "confirmed_at": body.confirmed_at,
            "open_questions": body.open_questions}, returning="fact_sheet_id")
        for l in body.lines:
            await insert(conn, "seller_fact_lines", {"fact_sheet_id": sheet_id, **l.model_dump()})
    return {"fact_sheet_id": str(sheet_id), "asin": row["asin"], "version": v["v"], "version_hash": h,
            "lines": len(body.lines)}


@app.get("/asins/{asin}/fact-sheets/current", dependencies=[Depends(require_token)])
async def current_fact_sheet(asin: str):
    row = await _own_asin_row(asin)
    async with app.state.engine.begin() as conn:
        sheet = await fetch_one(conn, """SELECT fact_sheet_id, version, version_hash, confirmed_by, confirmed_at,
                                         open_questions FROM public.seller_fact_sheets
                                         WHERE asin_id=:a AND tenant_id=:t AND is_current""",
                                a=row["asin_id"], t=app.state.tenant_id)
        if not sheet:
            raise HTTPException(404, f"{row['asin']} has no confirmed fact sheet")
        sheet["lines"] = await fetch_all(conn, """SELECT line_key, intent_relation, claim_text, evidence_type, evidence_ref,
                                                  is_negative FROM public.seller_fact_lines WHERE fact_sheet_id=:f
                                                  ORDER BY line_key""", f=sheet["fact_sheet_id"])
    return sheet


@app.post("/asins/{asin}/intentgraph/runs", status_code=201, dependencies=[Depends(require_token)])
async def create_intentgraph_run(asin: str):
    """Run IntentGraph on the live listing and the loaded SQP, and save the output as JSON. Read-only on Amazon."""
    from app.intentgraph_run import ENGINE_RELEASE, build_run
    from app.listing_push import product_type_definition as ptd
    row = await _own_asin_row(asin)
    pusher = await _pusher(row)
    try:
        found = await pusher.find(row["asin"])
    except LookupError as e:
        raise HTTPException(404, str(e))
    definition = await ptd(pusher, found["product_type"], "LISTING")
    props = (definition.get("schema") or {}).get("properties") or {}
    cur = found["current"]
    listing_text = " ".join([cur.get("title") or "", " ".join(cur.get("bullets") or []),
                             cur.get("item_highlights") or "", cur.get("description") or ""])
    async with app.state.engine.begin() as conn:
        sqp = await fetch_all(conn, "SELECT * FROM public.sp_api_sqp_weekly WHERE asin_id=:a", a=row["asin_id"])
        sheet = await _current_fact_sheet(conn, row["asin_id"])
        out = build_run(sqp, props, found["attributes"], listing_text)
        run_id = await insert(conn, "intentgraph_runs", {
            "tenant_id": app.state.tenant_id, "asin_id": row["asin_id"],
            "fact_sheet_id": sheet["fact_sheet_id"] if sheet else None, "engine_release": ENGINE_RELEASE,
            "product_type": found["product_type"], "sqp_weeks_loaded": out["sqp_weeks_loaded"],
            "sqp_first_week": out["sqp_first_week"], "sqp_last_week": out["sqp_last_week"],
            "grounded_funnel_yield": out["grounded_funnel_yield"],
            "ungrounded_funnel_yield": out["ungrounded_funnel_yield"], "graph_payload": out["payload"]},
            returning="run_id")
    return {"run_id": str(run_id), "asin": row["asin"], **{k: v for k, v in out.items() if k != "payload"},
            "intents": len(out["payload"]["intents"]), "fact_sheet_version": sheet["version"] if sheet else None}


class GoldItem(BaseModel):
    search_query: str = Field(min_length=1, max_length=300)
    fit: Literal["E", "S", "N"]
    need: Literal["mat", "age", "safe", "gift", "use", "shape"] | None = None
    note: str | None = None


class GoldBody(BaseModel):
    batch: int = Field(ge=1, le=999)
    judged_by: str = Field(min_length=1)
    judged_at: datetime
    items: list[GoldItem] = Field(min_length=1, max_length=200)


@app.post("/asins/{asin}/gold", status_code=201, dependencies=[Depends(require_token)])
async def save_gold(asin: str, body: GoldBody):
    """Save the owner's judgments of real search queries. A query judged again keeps the newest judgment."""
    row = await _own_asin_row(asin)
    async with app.state.engine.begin() as conn:
        for i in body.items:
            await insert(conn, "gold_judgments", {
                "tenant_id": app.state.tenant_id, "asin_id": row["asin_id"], "batch": body.batch,
                "search_query": i.search_query, "fit": i.fit, "need": i.need, "judged_by": body.judged_by,
                "judged_at": body.judged_at, "note": i.note},
                on_conflict="ON CONFLICT (asin_id, search_query) DO UPDATE SET batch=EXCLUDED.batch, "
                            "fit=EXCLUDED.fit, need=EXCLUDED.need, judged_by=EXCLUDED.judged_by, "
                            "judged_at=EXCLUDED.judged_at, note=EXCLUDED.note")
    out = {"asin": row["asin"], "batch": body.batch, "saved": len(body.items)}
    if s.LEARNING_ENABLED:
        try:  # new judgments may complete the open learning batch; the judgments are saved either way
            from app.worker import learning_step
            out["learning_task_id"] = learning_step.delay(row["asin"], False).id
        except Exception:
            logging.getLogger("app.main").exception("could not queue the learning step for %s", row["asin"])
    return out


@app.post("/asins/{asin}/gold/eval", status_code=201, dependencies=[Depends(require_token)])
async def gold_eval(asin: str):
    """Label the gold queries with the engine on the live listing and report agreement. Read-only on Amazon."""
    from app.gold_eval import run_gold_eval
    row = await _own_asin_row(asin)
    pusher = await _pusher(row)
    try:
        found = await pusher.find(row["asin"])
        return await run_gold_eval(app.state.engine, app.state.redis, row["asin"], found)
    except LookupError as e:
        raise HTTPException(404, str(e))


@app.get("/asins/{asin}/learning", dependencies=[Depends(require_token)])
async def learning_report(asin: str):
    """The learning loop so far: the open batch waiting for judgments, and the score of each finished one."""
    from app.learning_loop import report
    row = await _own_asin_row(asin)
    return await report(app.state.engine, row["asin_id"], row["asin"])


@app.post("/asins/{asin}/learning/run", status_code=202, dependencies=[Depends(require_token)])
async def learning_run(asin: str):
    """Run one step now: score the open batch if it is judged, then open the next. Running it once on an ASIN
    with no judgments yet enrols that ASIN. Read-only on Amazon."""
    from app.worker import learning_step
    row = await _own_asin_row(asin)
    return {"asin": row["asin"], "task_id": learning_step.delay(row["asin"], True).id}


class BackfillBody(BaseModel):
    asins: list[str] = Field(min_length=1, max_length=15)
    weeks: int = Field(default=10, ge=1, le=52, description="how many full Sunday-Saturday weeks to load, newest first")
    skip_weeks: int = Field(default=0, ge=0, le=104, description="start this many weeks before the newest full week")
    spacing_s: int = Field(default=180, ge=0, le=1800, description="seconds between queued weeks, to stay under the Reports API quota")


@app.post("/ops/sqp-backfill", status_code=202, dependencies=[Depends(require_token)])
async def sqp_backfill(body: BackfillBody):
    """Queue one read-only job per past week: SQP for these own ASINs plus Sales & Traffic. Amazon is only read."""
    from app.layers.layer1_ingest import last_full_week
    from app.worker import backfill_week
    if s.INGEST_MODE != "sp_api":
        raise HTTPException(409, "backfill needs INGEST_MODE=sp_api")
    grouped: dict[str, list[str]] = {}
    for a in sorted({a.strip().upper() for a in body.asins}):
        row = await _own_asin_row(a)
        grouped.setdefault(row["marketplace_id"], []).append(a)
    newest, _ = last_full_week()
    weeks = [(newest - timedelta(days=7 * i)).isoformat() for i in range(body.skip_weeks, body.skip_weeks + body.weeks)]
    tasks = {}
    index = 0
    for marketplace_id, market_asins in grouped.items():
        for week in weeks:
            tasks[f"{marketplace_id}:{week}"] = backfill_week.apply_async(
                (market_asins, week, marketplace_id), countdown=index * body.spacing_s).id
            index += 1
    return {"asins_by_marketplace": grouped, "weeks": weeks, "tasks": tasks}


@app.get("/ops/tasks/{task_id}", dependencies=[Depends(require_token)])
async def task_status(task_id: str):
    from app.worker import celery_app
    r = celery_app.AsyncResult(task_id)
    return {"task_id": task_id, "state": r.state,
            "result": r.result if r.successful() else (str(r.result) if r.failed() else None)}


@app.post("/listing-changes/{change_id}/readback", dependencies=[Depends(require_token)])
async def readback_listing_change(change_id: UUID):
    """Re-read the live listing and record whether every proposed field now matches."""
    from app.listing_push import compare_attribute_readback, compare_readback
    async with app.state.engine.begin() as conn:
        ch = await fetch_one(conn, """SELECT c.change_id, c.status, c.proposed, a.asin, a.marketplace_id FROM public.listing_changes c
                                      JOIN public.asins a USING (asin_id) WHERE c.change_id=:c AND c.tenant_id=:t""",
                             c=change_id, t=app.state.tenant_id)
    if not ch:
        raise HTTPException(404, "change not found")
    if ch["status"] not in ("submitted", "verified", "mismatch"):
        raise HTTPException(409, f"change is {ch['status']}; nothing was pushed")
    pusher = await _pusher({"marketplace_id": ch["marketplace_id"]})
    found = await pusher.find(ch["asin"])
    text_fields = {k: v for k, v in ch["proposed"].items() if k != "_attributes"}
    rb = compare_readback(text_fields, found["current"])
    if ch["proposed"].get("_attributes"):
        mp = pusher.marketplace_id
        rb["fields"].update(compare_attribute_readback(ch["proposed"]["_attributes"], found["attributes"], mp))
        rb["all_match"] = all(f["matches"] for f in rb["fields"].values())
    async with app.state.engine.begin() as conn:
        return await fetch_one(conn, """UPDATE public.listing_changes SET readback=CAST(:r AS jsonb), status=:st,
                                          verified_at=CASE WHEN :ok THEN now() ELSE verified_at END
                                        WHERE change_id=:c RETURNING change_id, status, verified_at, readback""",
                               r=json.dumps(rb), st="verified" if rb["all_match"] else "mismatch",
                               ok=rb["all_match"], c=change_id)

# Register last so the MCP sub-application cannot shadow ordinary API routes.
app.mount("/", mcp_server.streamable_http_app())
