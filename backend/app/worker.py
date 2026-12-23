"""Celery worker + beat schedule.

  worker: celery -A app.worker worker --loglevel=INFO --concurrency=2
  beat:   celery -A app.worker beat --loglevel=INFO      (run exactly ONE beat instance)
"""
from __future__ import annotations

import asyncio
import logging

from celery import Celery
from celery.schedules import crontab
from redis.asyncio import Redis

from app.config import get_settings
from app.db import fetch_all, make_engine
from app.finops import warn_unpriced
from app.pipeline import run_full_asin_pipeline as _run_pipeline

log = logging.getLogger(__name__)
s = get_settings()
warn_unpriced(s)

celery_app = Celery("intentgraph", broker=s.REDIS_URL, backend=s.REDIS_URL)
celery_app.conf.update(
    task_serializer="json", result_serializer="json", accept_content=["json"],
    task_acks_late=True, worker_prefetch_multiplier=1, task_reject_on_worker_lost=True,
    task_time_limit=3600, task_soft_time_limit=3300, result_expires=7 * 24 * 3600,
    broker_connection_retry_on_startup=True,
    timezone=s.BEAT_TIMEZONE, enable_utc=True,
    beat_schedule={
        "schema-check-monday": {
            "task": "intentgraph.refresh_schemas",
            "schedule": crontab(day_of_week="mon", hour=s.SCHEMA_CHECK_HOUR, minute=0),
        },
        "weekly-delta-monday": {
            "task": "intentgraph.run_weekly_delta_all",
            "schedule": crontab(day_of_week="mon", hour=s.BEAT_HOUR, minute=s.BEAT_MINUTE),
        },
        "learning-loop-monday": {
            "task": "intentgraph.learning_loop_all",
            "schedule": crontab(day_of_week="mon", hour=s.LEARNING_HOUR, minute=0),
        },
    },
)
app = celery_app  # `celery -A app.worker` finds this


async def _run_one(asin_id: str, run_mode: str, triggered_by: str) -> dict:
    engine = make_engine(null_pool=True)  # fresh per task: each task has its own event loop
    redis = Redis.from_url(s.REDIS_URL)
    lock = redis.lock(f"lock:asin:{asin_id}", timeout=3600, blocking=False)
    try:
        if not await lock.acquire():
            return {"asin_id": asin_id, "status": "skipped_locked"}
        return await _run_pipeline(engine, redis, asin_id, run_mode, triggered_by)
    finally:
        try:
            if await lock.owned():
                await lock.release()
        finally:
            await redis.aclose()
            await engine.dispose()


@celery_app.task(name="intentgraph.run_full_asin_pipeline", bind=True, max_retries=2,
                 autoretry_for=(ConnectionError, TimeoutError), retry_backoff=60)
def run_full_asin_pipeline(self, asin_id: str, run_mode: str = "phase2_weekly_delta", triggered_by: str = "api") -> dict:
    return asyncio.run(_run_one(asin_id, run_mode, triggered_by))


async def _run_free(report_id: str) -> dict:
    from app.free_report import run_free_report
    engine = make_engine(null_pool=True)
    try:
        return await run_free_report(engine, report_id)
    finally:
        await engine.dispose()


@celery_app.task(name="intentgraph.run_free_report", soft_time_limit=1500, time_limit=1800)
def run_free_report_task(report_id: str) -> dict:
    return asyncio.run(_run_free(report_id))


async def _monitored_asin_ids() -> list[str]:
    engine = make_engine(null_pool=True)
    try:
        async with engine.begin() as conn:
            # In manual mode only ASINs with submitted listing text can run; skip the rest quietly.
            manual_only = ("AND EXISTS (SELECT 1 FROM public.pdp_snapshots p WHERE p.asin_id = a.asin_id "
                           "AND p.source_type = 'manual')") if s.INGEST_MODE == "manual" else ""
            rows = await fetch_all(conn, f"""SELECT a.asin_id FROM public.asins a JOIN public.tenants t USING (tenant_id)
                                             WHERE t.brand_name = :b AND t.is_active AND a.is_monitored
                                               AND NOT a.is_competitor {manual_only}""", b=s.TENANT_BRAND)
        return [str(r["asin_id"]) for r in rows]
    finally:
        await engine.dispose()


@celery_app.task(name="intentgraph.run_weekly_delta_all")
def run_weekly_delta_all() -> list[str]:
    ids = asyncio.run(_monitored_asin_ids())
    for aid in ids:
        run_full_asin_pipeline.delay(aid, "phase2_weekly_delta", "cron")
    log.info("queued weekly delta for %d ASINs", len(ids))
    return ids


async def _learning_step(asin: str, open_new: bool) -> dict:
    from app.learning_loop import live_listing, run_step
    engine = make_engine(null_pool=True)
    redis = Redis.from_url(s.REDIS_URL)
    lock = redis.lock(f"lock:learning:{asin}", timeout=1800, blocking=False)
    try:
        if not await lock.acquire():
            return {"asin": asin, "status": "skipped_locked"}
        try:
            return await run_step(engine, redis, asin, lambda: live_listing(s, asin), open_new=open_new)
        finally:
            if await lock.owned():
                await lock.release()
    finally:
        await redis.aclose()
        await engine.dispose()


@celery_app.task(name="intentgraph.learning_step", soft_time_limit=1500, time_limit=1800)
def learning_step(asin: str, open_new: bool = False) -> dict:
    return asyncio.run(_learning_step(asin, open_new))


async def _learning_asins() -> list[str]:
    from app.learning_loop import enrolled_asins
    engine = make_engine(null_pool=True)
    try:
        return await enrolled_asins(engine, s.TENANT_BRAND)
    finally:
        await engine.dispose()


@celery_app.task(name="intentgraph.learning_loop_all")
def learning_loop_all() -> list[str]:
    if not s.LEARNING_ENABLED:
        return []
    asins = asyncio.run(_learning_asins())
    for a in asins:
        learning_step.delay(a, True)
    log.info("queued the learning loop for %d ASINs", len(asins))
    return asins


async def _refresh_schemas() -> dict:
    from app.listing_push import ListingPusher
    from app.schema_cache import refresh_all
    engine = make_engine(null_pool=True)
    try:
        async with engine.begin() as conn:
            rows = await fetch_all(conn, """SELECT a.asin, a.tenant_id FROM public.asins a JOIN public.tenants t USING (tenant_id)
                                            WHERE t.brand_name=:b AND t.is_active AND a.is_monitored AND NOT a.is_competitor
                                            ORDER BY a.asin""", b=s.TENANT_BRAND)
        if not rows:
            return {"product_types": [], "failed": []}
        return await refresh_all(engine, rows[0]["tenant_id"], ListingPusher(s), [r["asin"] for r in rows])
    finally:
        await engine.dispose()


@celery_app.task(name="intentgraph.refresh_schemas", soft_time_limit=1500, time_limit=1800)
def refresh_schemas() -> dict:
    """Compare Amazon's schema for each of our product types with the stored one. Read-only on Amazon."""
    if s.INGEST_MODE != "sp_api":
        return {"status": "skipped", "reason": "needs INGEST_MODE=sp_api"}
    return asyncio.run(_refresh_schemas())


async def _backfill_week(asins: list[str], week_start: str) -> dict:
    """Load one Sunday-Saturday week of SQP (for the given ASINs) and Sales & Traffic. Read-only on Amazon."""
    from datetime import date, timedelta
    from types import SimpleNamespace

    from app.layers.layer1_ingest import SPAPIClient, _upsert_sqp, _upsert_traffic
    start = date.fromisoformat(week_start)
    if start.weekday() != 6:
        raise ValueError(f"{week_start} is not a Sunday")
    week = (start, start + timedelta(days=6))
    engine = make_engine(null_pool=True)
    try:
        async with engine.begin() as conn:
            t = (await fetch_all(conn, "SELECT tenant_id FROM public.tenants WHERE brand_name=:b", b=s.TENANT_BRAND))[0]
        counts: dict[str, int] = {}
        ctx = SimpleNamespace(engine=engine, tenant_id=t["tenant_id"],
                              bump=lambda table, n: counts.__setitem__(table, counts.get(table, 0) + n))
        client = SPAPIClient(s)
        sqp = await client.sqp_week(asins, week)
        await _upsert_sqp(ctx, sqp)
        await _upsert_traffic(ctx, await client.sales_traffic_week(week))
        return {"week_start": week_start, "sqp_rows_returned": len(sqp), **counts}
    finally:
        await engine.dispose()


def _throttled() -> tuple[type[BaseException], ...]:
    try:
        from sp_api.base.exceptions import SellingApiRequestThrottledException
        return (SellingApiRequestThrottledException,)
    except ImportError:  # pragma: no cover
        return ()


# Reports API createReport allows about one request a minute after a small burst, so a throttled
# week waits and retries instead of failing.
@celery_app.task(name="intentgraph.backfill_week", soft_time_limit=3300, time_limit=3600,
                 autoretry_for=(ConnectionError, TimeoutError, *_throttled()), retry_backoff=120,
                 retry_backoff_max=900, retry_jitter=True, max_retries=6)
def backfill_week(asins: list[str], week_start: str) -> dict:
    return asyncio.run(_backfill_week(asins, week_start))
