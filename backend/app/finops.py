"""FinOps: token accounting and USD cost for every LLM/embedding call.

Every call is written to llm_call_logs in its own short transaction (so spend is
recorded even if a layer later fails) and rolled up into pipeline_runs.
Prices are USD per 1M tokens (Gemini API paid tier, standard, Dec 2026).
Review these when Google changes pricing.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import insert

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Price:
    input: float
    cached_input: float
    output: float
    # long-context tier (prompt > 200k tokens), Pro only
    input_long: float | None = None
    cached_input_long: float | None = None
    output_long: float | None = None
    long_threshold: int = 200_000


PRICING: dict[str, Price] = {
    # Gemini 3.x (Google AI pricing page, paid tier)
    "gemini-3.1-pro-preview": Price(2.00, 0.20, 12.00, 4.00, 0.40, 18.00),
    "gemini-3.5-flash": Price(1.50, 0.15, 9.00),
    "gemini-3-flash-preview": Price(0.50, 0.05, 3.00),
    "gemini-3.1-flash-lite": Price(0.25, 0.025, 1.50),
    "gemini-3.5-flash-lite": Price(0.30, 0.03, 2.50),  # the default FLASH_MODEL
    # Gemini 2.5 (only for accounts that used them before)
    "gemini-2.5-pro": Price(1.25, 0.125, 10.00, 2.50, 0.25, 15.00),
    "gemini-2.5-flash": Price(0.30, 0.03, 2.50),
    "gemini-2.5-flash-lite": Price(0.10, 0.01, 0.40),
    # embeddings
    "gemini-embedding-001": Price(0.15, 0.15, 0.0),
    "gemini-embedding-2": Price(0.20, 0.20, 0.0),
    "text-embedding-3-small": Price(0.02, 0.02, 0.0),
}


def _load_overrides() -> None:
    """MODEL_PRICING_JSON env var adds or overrides prices without a code change, e.g.
    {"gemini-3.8-flash": [input, cached_input, output], "gemini-3.5-flash-lite": [0.1, 0.01, 0.4]}
    (USD per 1M tokens; optional 4th-6th values = long-context input/cached/output)."""
    import json, os
    raw = os.environ.get("MODEL_PRICING_JSON")
    if not raw:
        return
    try:
        for model, vals in json.loads(raw).items():
            PRICING[model] = Price(*[float(v) for v in vals])
    except Exception:  # noqa: BLE001
        log.exception("MODEL_PRICING_JSON is invalid; ignoring it")


_load_overrides()


def _base_model(model: str) -> str:
    return model.split("/", 1)[-1]  # "fixture/gemini-2.5-pro" -> "gemini-2.5-pro"


def unpriced_models(models) -> list[str]:
    """Models with no entry in PRICING (after MODEL_PRICING_JSON). Their calls would be
    recorded as costing 0, so spend reports and any budget check would miss them."""
    return sorted({m for m in models if m and _base_model(m) not in PRICING})


def configured_models(settings) -> list[str]:
    return [settings.FLASH_MODEL, settings.PRO_MODEL, settings.EMBEDDING_MODEL]


def warn_unpriced(settings) -> list[str]:
    missing = unpriced_models(configured_models(settings))
    if missing:
        log.error("no pricing for configured model(s) %s; their cost will be recorded as 0. "
                  "Add them to PRICING or MODEL_PRICING_JSON", ", ".join(missing))
    return missing


def compute_cost_usd(model: str, uncached_in: int, cached_in: int, output: int) -> float:
    p = PRICING.get(_base_model(model))
    if p is None:
        log.error("no pricing for model %s; cost recorded as 0. Add it to MODEL_PRICING_JSON", model)
        return 0.0
    prompt_total = uncached_in + cached_in
    long_ctx = p.input_long is not None and prompt_total > p.long_threshold
    pin = p.input_long if long_ctx else p.input
    pcached = p.cached_input_long if long_ctx else p.cached_input
    pout = p.output_long if long_ctx else p.output
    cost = (uncached_in * pin + cached_in * pcached + output * pout) / 1_000_000
    return round(cost, 6)


def estimate_tokens(text_: str) -> int:
    """~4 chars/token heuristic, used only when the API returns no usage metadata."""
    return max(1, len(text_) // 4)


@dataclass
class Usage:
    uncached_in: int = 0
    cached_in: int = 0
    output: int = 0
    latency_ms: int | None = None


class BudgetExceeded(RuntimeError):
    """Raised once a ledger's logged cost passes its budget. The call that crossed it is still logged."""


class FinOpsLedger:
    def __init__(self, engine: AsyncEngine, run_id: UUID | None, tenant_id: UUID, free_report_id: UUID | None = None,
                 budget_usd: float | None = None):
        self.engine, self.run_id, self.tenant_id = engine, run_id, tenant_id
        self.free_report_id = free_report_id
        self.budget_usd = budget_usd  # None: no limit (production runs)
        self.total_cost = 0.0
        self.calls = 0

    async def log_call(self, sub_layer: str, model: str, usage: Usage) -> float:
        cost = compute_cost_usd(model, usage.uncached_in, usage.cached_in, usage.output)
        async with self.engine.begin() as conn:
            await insert(conn, "llm_call_logs", {
                "run_id": self.run_id, "free_report_id": self.free_report_id,
                "tenant_id": self.tenant_id, "sub_layer": sub_layer[:4],
                "model_name": model, "uncached_in_tokens": usage.uncached_in,
                "cached_in_tokens": usage.cached_in, "output_tokens": usage.output,
                "cost_usd": cost, "latency_ms": usage.latency_ms,
            })
        self.total_cost += cost
        self.calls += 1
        if self.budget_usd is not None and self.total_cost > self.budget_usd:
            raise BudgetExceeded(f"cost USD {self.total_cost:.4f} passed the budget of USD {self.budget_usd:.4f} "
                                 f"after {self.calls} calls (last: {sub_layer} {model})")
        return cost

    async def rollup(self) -> dict:
        async with self.engine.begin() as conn:
            res = await conn.execute(text("""
                UPDATE public.pipeline_runs r SET
                  total_input_tokens  = s.unc + s.cac,
                  cached_input_tokens = s.cac,
                  total_output_tokens = s.out,
                  total_cost_usd      = s.cost
                FROM (SELECT COALESCE(SUM(uncached_in_tokens),0) unc, COALESCE(SUM(cached_in_tokens),0) cac,
                             COALESCE(SUM(output_tokens),0) out, COALESCE(SUM(cost_usd),0) cost
                      FROM public.llm_call_logs WHERE run_id = :rid) s
                WHERE r.run_id = :rid
                RETURNING total_input_tokens, cached_input_tokens, total_output_tokens, total_cost_usd
            """), {"rid": self.run_id})
            return dict(res.one()._mapping)
