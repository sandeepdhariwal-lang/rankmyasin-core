"""Run orchestration: one pipeline_runs row per ASIN run, layers in order, FinOps rollup at the end."""
from __future__ import annotations

import logging
import re
import time
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import get_settings
from app.context import RUN_MODES, RunContext
from app.db import fetch_one, insert
from app.finops import FinOpsLedger
from app.layers.layer1_ingest import run_layer1a
from app.layers.layer1_linter import run_layer1b
from app.layers.layer1_ner import run_layer1c
from app.layers.layer2_mining import run_layer2a, run_layer2b, run_layer2c, run_layer2d
from app.layers.layer3_semantics import run_layer3a, run_layer3b
from app.layers.layer4_synthesis import run_layer4a, run_layer4b, run_layer4c
from app.llm import LLMGateway

log = logging.getLogger(__name__)

LAYERS = [
    ("1B", run_layer1b), ("1C", run_layer1c),
    ("2A", run_layer2a), ("2B", run_layer2b), ("2C", run_layer2c), ("2D", run_layer2d),
    ("3A", run_layer3a), ("3B", run_layer3b),
    ("4B", run_layer4b), ("4A", run_layer4a), ("4C", run_layer4c),
]


ERROR_MAX_CHARS = 2000
_URL_QUERY = re.compile(r"(https?://[^\s?#]+)[?#][^\s'\"]*")


def describe_error(exc: BaseException) -> str:
    """Exception type and message for pipeline_runs.error. Query strings are cut from URLs,
    because SP-API report links and some API errors carry signatures or keys there."""
    msg = f"{type(exc).__name__}: {exc}".strip()
    msg = _URL_QUERY.sub(r"\1?[removed]", msg)
    return msg if len(msg) <= ERROR_MAX_CHARS else msg[: ERROR_MAX_CHARS - 3] + "..."


async def _finish(engine: AsyncEngine, run_id: UUID, status: str,
                  error: str | None = None, failed_layer: str | None = None) -> None:
    if error is not None:
        try:
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE public.pipeline_runs SET status=:s, completed_at=now(), "
                                        "error=:e, failed_layer=:l WHERE run_id=:r"),
                                   {"s": status, "e": error, "l": failed_layer, "r": run_id})
            return
        except ProgrammingError:
            # the error columns' migration isn't applied to this database yet: still mark the run
            log.warning("pipeline_runs has no error column yet; run %s failure reason only in logs", run_id)
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE public.pipeline_runs SET status=:s, completed_at=now() WHERE run_id=:r"),
                           {"s": status, "r": run_id})


async def run_full_asin_pipeline(engine: AsyncEngine, redis: Redis, asin_id: UUID | str, run_mode: str,
                                 triggered_by: str = "api", budget_usd: float | None = None) -> dict[str, Any]:
    """budget_usd stops the run (status failed, error BudgetExceeded) once its logged LLM cost passes it.
    Production callers leave it unset; the evaluation runner sets it."""
    if run_mode not in RUN_MODES:
        raise ValueError(f"run_mode must be one of {RUN_MODES}")
    s = get_settings()
    async with engine.begin() as conn:
        a = await fetch_one(conn, "SELECT asin_id, tenant_id, asin, marketplace_id FROM public.asins WHERE asin_id = :a",
                            a=str(asin_id))
        if not a:
            raise LookupError(f"asin_id {asin_id} not found")
        run_id = await insert(conn, "pipeline_runs", {"tenant_id": a["tenant_id"], "asin_id": a["asin_id"],
                                                      "run_mode": run_mode, "status": "running",
                                                      "triggered_by": triggered_by}, returning="run_id")
    ledger = FinOpsLedger(engine, run_id, a["tenant_id"], budget_usd=budget_usd)
    ctx = RunContext(engine=engine, settings=s, redis=redis, ledger=ledger, llm=LLMGateway(ledger),
                     tenant_id=a["tenant_id"], asin_id=a["asin_id"], asin=a["asin"], marketplace_id=a["marketplace_id"], run_id=run_id,
                     run_mode=run_mode)
    timings: dict[str, int] = {}
    current = "1A"
    try:
        t0 = time.perf_counter()
        proceed = await run_layer1a(ctx)
        timings["1A"] = int((time.perf_counter() - t0) * 1000)
        if not proceed:
            await _finish(engine, run_id, "skipped_unchanged")
            totals = await ledger.rollup()
            return {"run_id": str(run_id), "asin": ctx.asin, "status": "skipped_unchanged", "counts": ctx.counts,
                    "finops": _json_totals(totals), "timings_ms": timings}
        for name, fn in LAYERS:
            current = name
            t0 = time.perf_counter()
            await fn(ctx)
            timings[name] = int((time.perf_counter() - t0) * 1000)
    except Exception as exc:
        log.exception("run %s failed in layer %s", run_id, current)
        await _finish(engine, run_id, "failed", describe_error(exc), current)
        await ledger.rollup()
        raise
    await _finish(engine, run_id, "completed")
    totals = await ledger.rollup()
    return {"run_id": str(run_id), "asin": ctx.asin, "status": "completed", "counts": ctx.counts,
            "finops": _json_totals(totals), "timings_ms": timings}


def _json_totals(t: dict) -> dict:
    return {k: (float(v) if not isinstance(v, int) else v) for k, v in t.items()}
