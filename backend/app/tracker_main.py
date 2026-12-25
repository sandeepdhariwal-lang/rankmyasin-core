"""RankMyASIN rank tracker service (SERVICE_ROLE=tracker).

Runs only the rank tracker routes, including the Crawlbase SERP collection, in its own
Railway service. Decision D-016 keeps crawler credentials and jobs apart from the private
SP-API app: this process refuses to start with any SP-API credential in its environment
(app.config.check_settings), it imports none of the IntentGraph, listing-push or SP-API
modules, and it accepts only CORE_GATEWAY_TOKEN, never the IntentGraph API_TOKEN.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy import text

from app.auth import require_gateway_token
from app.config import get_settings
from app.db import make_engine

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
s = get_settings()
if s.SERVICE_ROLE != "tracker":
    raise RuntimeError("app.tracker_main runs only with SERVICE_ROLE=tracker")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.engine = make_engine()
    app.state.redis = Redis.from_url(s.REDIS_URL)
    crawl_task = None
    if s.DAILY_CRAWL_ENABLED:
        from app.tracker_scheduler import daily_crawl_loop
        crawl_task = asyncio.create_task(daily_crawl_loop(app, s))
    yield
    if crawl_task is not None:
        crawl_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await crawl_task
    await app.state.redis.aclose()
    await app.state.engine.dispose()


app = FastAPI(title="RankMyASIN rank tracker", version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=s.CORS_ORIGINS, allow_credentials=True,
                   allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])

# Same order as app.main: /track/groups before the generic /track/{asin}.
from app.rank_tracker_groups_api import router as rank_tracker_groups_router  # noqa: E402
app.include_router(rank_tracker_groups_router, dependencies=[Depends(require_gateway_token)])

from app.rank_tracker_api import router as rank_tracker_router  # noqa: E402
app.include_router(rank_tracker_router, dependencies=[Depends(require_gateway_token)])

from app.serp_import_api import router as serp_import_router  # noqa: E402
app.include_router(serp_import_router, dependencies=[Depends(require_gateway_token)])


@app.get("/health")
async def health():
    out = {"status": "ok", "service": "tracker", "db": False, "redis": False,
           "crawler_configured": s.crawler_configured,
           "daily_crawl": ({"asin": s.DAILY_CRAWL_ASIN, "keyword": s.DAILY_CRAWL_KEYWORD,
                            "marketplace": s.DAILY_CRAWL_MARKETPLACE, "pages": s.DAILY_CRAWL_PAGES,
                            "every_hours": s.DAILY_CRAWL_EVERY_HOURS,
                            "at": f"{s.DAILY_CRAWL_TIME} {s.BEAT_TIMEZONE}"}
                           if s.DAILY_CRAWL_ENABLED else None),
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
