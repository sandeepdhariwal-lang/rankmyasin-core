"""Daily test crawl for the RankMyASIN tracker service (SERVICE_ROLE=tracker).

Collects one tracked ASIN + keyword once a day through the same code path as
POST /track/provider/collect, so the same guards apply: the ASIN and keyword must be
tracked by the configured email, and the Redis done-key plus the database's daily
unique key stop a second paid Crawlbase request on the same day (including after a
restart or with more than one replica).

Off unless DAILY_CRAWL_ENABLED=true. Configured with the DAILY_CRAWL_* variables.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from app.config import Settings

log = logging.getLogger("app.tracker_scheduler")


def build_request(s: Settings):
    """The collection request for the configured target, or None with the reason logged."""
    from app.serp_import_api import CrawlbaseCollectionRequest

    missing = [n for n in ("DAILY_CRAWL_EMAIL", "DAILY_CRAWL_ASIN", "DAILY_CRAWL_KEYWORD")
               if not (getattr(s, n) or "").strip()]
    if missing:
        log.error("daily crawl is enabled but %s is not set; not scheduling", ", ".join(missing))
        return None
    try:
        return CrawlbaseCollectionRequest(
            email=s.DAILY_CRAWL_EMAIL, keyword=s.DAILY_CRAWL_KEYWORD, marketplace=s.DAILY_CRAWL_MARKETPLACE,
            target_asins=[s.DAILY_CRAWL_ASIN], pages=s.DAILY_CRAWL_PAGES,
        )
    except ValidationError as exc:
        log.error("daily crawl settings are invalid; not scheduling: %s", exc)
        return None


def next_run(now: datetime, at: str, tz: ZoneInfo) -> datetime:
    """The next time today or tomorrow at `at` (HH:MM) in `tz`; `now` must be timezone-aware."""
    hh, mm = (int(x) for x in at.split(":"))
    local = now.astimezone(tz)
    candidate = datetime.combine(local.date(), time(hh, mm), tzinfo=tz)
    return candidate if candidate > local else candidate + timedelta(days=1)


def passed_today(now: datetime, at: str, tz: ZoneInfo) -> bool:
    """True once today's run time (HH:MM in `tz`) has been reached."""
    hh, mm = (int(x) for x in at.split(":"))
    local = now.astimezone(tz)
    return local >= datetime.combine(local.date(), time(hh, mm), tzinfo=tz)


async def run_once(app: FastAPI, body) -> dict:
    """One collection; never raises. Returns a small outcome record that is also logged."""
    from app.serp_import_api import run_provider_collection

    try:
        response = await run_provider_collection(body, engine=app.state.engine, redis=app.state.redis)
        outcome = {"status": response.status_code, "result": "collected"}
    except HTTPException as exc:
        outcome = {"status": exc.status_code, "result": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        outcome = {"status": None, "result": f"{type(exc).__name__}: {exc}"}
    level = logging.INFO if outcome["status"] in (200, 201, 409) else logging.ERROR
    log.log(level, "daily crawl %s %s %s: %s", body.marketplace, body.target_asins[0], body.keyword, outcome)
    return outcome


async def daily_crawl_loop(app: FastAPI, s: Settings) -> None:
    body = build_request(s)
    if body is None:
        return
    tz = ZoneInfo(s.BEAT_TIMEZONE)
    # Catch up once at start-up if today's run time has already passed; the daily guards make
    # this a no-op (409, no Crawlbase request) when today's collection is already stored.
    if passed_today(datetime.now(tz), s.DAILY_CRAWL_TIME, tz):
        await run_once(app, body)
    while True:
        target = next_run(datetime.now(tz), s.DAILY_CRAWL_TIME, tz)
        log.info("next daily crawl at %s", target.isoformat())
        await asyncio.sleep(max(1.0, (target - datetime.now(tz)).total_seconds()))
        await run_once(app, body)
