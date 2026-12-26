"""Per-run state passed through all layers."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.finops import FinOpsLedger
from app.llm import LLMGateway

RUN_MODES = ("phase1_full_baseline", "phase2_weekly_delta")


@dataclass
class RunContext:
    engine: AsyncEngine
    settings: Settings
    redis: Redis
    ledger: FinOpsLedger
    llm: LLMGateway
    tenant_id: UUID
    asin_id: UUID
    asin: str
    marketplace_id: str = "ATVPDKIKX0DER"
    run_id: UUID
    run_mode: str
    snapshot_id: UUID | None = None
    pdp: dict[str, Any] = field(default_factory=dict)
    # cross-layer working state
    lint: list[dict] = field(default_factory=list)
    entities: dict[str, Any] = field(default_factory=dict)
    intents: dict[str, dict] = field(default_factory=dict)      # query -> facets
    sqp: list[dict] = field(default_factory=list)                # latest-week SQP rows for this ASIN
    friction: list[dict] = field(default_factory=list)
    esci: list[dict] = field(default_factory=list)
    cosmo: list[dict] = field(default_factory=list)
    rufus: list[dict] = field(default_factory=list)
    fapat: list[dict] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)          # normalized catalog attributes
    crosschecks: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def pdp_text(self) -> str:
        from app.analysis import pdp_text
        return pdp_text(self.pdp)

    def bump(self, table: str, n: int) -> None:
        self.counts[table] = self.counts.get(table, 0) + n
