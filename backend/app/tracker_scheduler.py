"""Scheduled test crawl for the RankMyASIN tracker service (SERVICE_ROLE=tracker).

Collects one tracked ASIN + keyword on a schedule, off unless DAILY_CRAWL_ENABLED=true:

- DAILY_CRAWL_EVERY_HOURS=24: once a day at DAILY_CRAWL_TIME, through the same code path as
  POST /track/provider/collect (the official daily reading).
- DAILY_CRAWL_EVERY_HOURS=12: at DAILY_CRAWL_TIME and 12 hours later. Each run stores a rank
  sample in public.rank_samples; the first run of each day also records that day's official
  reading from the same pages, so the daily history costs no extra request.

The guards in the shared collection code (ownership check, Redis done-keys, the database's
unique keys) stop a second paid Crawlbase request for the same day or 12-hour slot, including
after a restart or on a second replica.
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
        log.error("scheduled crawl is enabled but %s is not set; not scheduling", ", ".join(missing))
        return None
    try:
        return CrawlbaseCollectionRequest(
            email=s.DAILY_CRAWL_EMAIL, keyword=s.DAILY_CRAWL_KEYWORD, marketplace=s.DAILY_CRAWL_MARKETPLACE,
            target_asins=[s.DAILY_CRAWL_ASIN], pages=s.DAILY_CRAWL_PAGES,
        )
    except ValidationError as exc:
        log.error("scheduled crawl settings are invalid; not scheduling: %s", exc)
        return None


def _times(at: str, every_hours: int) -> list[time]:
    hh, mm = (int(x) for x in at.split(":"))
    first = hh * 60 + mm
    step = every_hours * 60
    return sorted(time((m // 60) % 24, m % 60) for m in {(first + k * step) % (24 * 60)
                                                        for k in range(24 // every_hours)})


def _candidates(local: datetime, at: str, every_hours: int, tz: ZoneInfo) -> list[datetime]:
    days = (local.date() - timedelta(days=1), local.date(), local.date() + timedelta(days=1))
    return sorted(datetime.combine(d, t, tzinfo=tz) for d in days for t in _times(at, every_hours))


def next_run(now: datetime, at: str, tz: ZoneInfo, every_hours: int = 24) -> datetime:
    """The first scheduled time strictly after `now` (timezone-aware)."""
    local = now.astimezone(tz)
    return next(c for c in _candidates(local, at, every_hours, tz) if c > local)


def last_run(now: datetime, at: str, tz: ZoneInfo, every_hours: int = 24) -> datetime:
    """The latest scheduled time at or before `now`."""
    local = now.astimezone(tz)
    return [c for c in _candidates(local, at, every_hours, tz) if c <= local][-1]


def passed_today(now: datetime, at: str, tz: ZoneInfo) -> bool:
    """True once today's run time (HH:MM in `tz`) has been reached."""
    hh, mm = (int(x) for x in at.split(":"))
    local = now.astimezone(tz)
    return local >= datetime.combine(local.date(), time(hh, mm), tzinfo=tz)


def slot_start(scheduled: datetime, tz: ZoneInfo) -> datetime:
    """Start of the 12-hour slot (00:00 or 12:00 in `tz`) that a scheduled run belongs to."""
    local = scheduled.astimezone(tz)
    return datetime.combine(local.date(), time(0 if local.hour < 12 else 12), tzinfo=tz)


def _log(outcome: dict, body, kind: str) -> dict:
    level = logging.INFO if outcome["status"] in (200, 201, 409) else logging.ERROR
    log.log(level, "%s crawl %s %s %s: %s", kind, body.marketplace, body.target_asins[0], body.keyword, outcome)
    return outcome


async def run_once(app: FastAPI, body) -> dict:
    """One official daily collection; never raises."""
    from app.serp_import_api import run_provider_collection

    try:
        response = await run_provider_collection(body, engine=app.state.engine, redis=app.state.redis)
        outcome = {"status": response.status_code, "result": "collected"}
    except HTTPException as exc:
        outcome = {"status": exc.status_code, "result": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        outcome = {"status": None, "result": f"{type(exc).__name__}: {exc}"}
    return _log(outcome, body, "daily")


async def run_sample(app: FastAPI, body, slot: datetime) -> dict:
    """One 12-hour rank sample (and the day's official reading if missing); never raises."""
    from app.serp_import_api import run_rank_sample

    try:
        result = await run_rank_sample(body, engine=app.state.engine, redis=app.state.redis, slot_start=slot)
        outcome = {"status": 201, "result": result}
    except HTTPException as exc:
        outcome = {"status": exc.status_code, "result": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        outcome = {"status": None, "result": f"{type(exc).__name__}: {exc}"}
    return _log(outcome, body, "12h")


async def _run(app: FastAPI, body, s: Settings, scheduled: datetime, tz: ZoneInfo) -> None:
    if s.DAILY_CRAWL_EVERY_HOURS == 12:
        await run_sample(app, body, slot_start(scheduled, tz))
    else:
        await run_once(app, body)


async def daily_crawl_loop(app: FastAPI, s: Settings) -> None:
    body = build_request(s)
    if body is None:
        return
    tz = ZoneInfo(s.BEAT_TIMEZONE)
    every = s.DAILY_CRAWL_EVERY_HOURS
    # Catch up once at start-up for the most recent scheduled run. The guards make this free
    # (409, no Crawlbase request) when that run's reading is already stored.
    if every == 12 or passed_today(datetime.now(tz), s.DAILY_CRAWL_TIME, tz):
        await _run(app, body, s, last_run(datetime.now(tz), s.DAILY_CRAWL_TIME, tz, every), tz)
    while True:
        target = next_run(datetime.now(tz), s.DAILY_CRAWL_TIME, tz, every)
        log.info("next scheduled crawl at %s", target.isoformat())
        await asyncio.sleep(max(1.0, (target - datetime.now(tz)).total_seconds()))
        await _run(app, body, s, target, tz)
