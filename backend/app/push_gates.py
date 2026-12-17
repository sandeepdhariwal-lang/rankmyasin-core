"""Gates a listing change must pass before it can be previewed for approval or pushed live.

Pure functions: the caller loads the facts from the database and passes them in, so every rule is
testable offline. Each gate returns a list of blocks; an empty list means the gate passes.

Gates (agreed 17 Dec 2026 after the process audit):
- truth: every changed field carries at least one claim; every claim cites lines of the ASIN's current
  fact sheet and is judged ENTAILED. Rejected claims are still stored, only the push needs ENTAILED.
- freeze: no push while a freeze on the ASIN is active.
- isolation: at most one open experiment per ASIN (the database index enforces it too).
- baseline: at least MIN_SQP_WEEKS weeks of Search Query Performance before a push, so the change
  can be measured against a real baseline.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

MIN_SQP_WEEKS = 8
VERDICTS = ("ENTAILED", "NEUTRAL", "CONTRADICTED")


class Claim(BaseModel):
    field: str = Field(description="the listing field the claim appears in, e.g. bullets, item_highlights")
    text: str = Field(min_length=3, max_length=1000, description="the claim as written in the proposed copy")
    line_keys: list[str] = Field(default_factory=list, description="fact sheet lines it rests on, e.g. ['F01']")
    verdict: Literal["ENTAILED", "NEUTRAL", "CONTRADICTED"]
    verdict_by: str = Field(min_length=2, max_length=120, description="the person or model that judged it")


class FactLine(BaseModel):
    line_key: str = Field(pattern=r"^F[0-9]{2,3}$")
    claim_text: str = Field(min_length=3)
    evidence_type: Literal["LAB_CERT", "SPEC_SHEET", "PACKAGING", "SELLER_ATTESTED"]
    intent_relation: str | None = None
    evidence_ref: str | None = None
    is_negative: bool = False


def fact_sheet_hash(lines: list[FactLine]) -> str:
    """Stable hash of a fact sheet's lines, so the same facts always get the same version hash."""
    payload = [l.model_dump() for l in sorted(lines, key=lambda l: l.line_key)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def truth_gate(changed_fields: list[str], claims: list[Claim], fact_line_keys: set[str] | None) -> list[str]:
    """Blocks unless every changed field is backed by claims that cite real lines and are ENTAILED."""
    if fact_line_keys is None:
        return ["TRUTH: this ASIN has no confirmed fact sheet; add one before proposing changes"]
    blocks = []
    for f in changed_fields:
        if not any(c.field == f for c in claims):
            blocks.append(f"TRUTH: field '{f}' changes but has no claim mapped to the fact sheet")
    for c in claims:
        if c.field not in changed_fields:
            blocks.append(f"TRUTH: claim '{c.text[:60]}' is for field '{c.field}', which this change does not touch")
        if not c.line_keys:
            blocks.append(f"TRUTH: claim '{c.text[:60]}' cites no fact sheet line")
        missing = [k for k in c.line_keys if k not in fact_line_keys]
        if missing:
            blocks.append(f"TRUTH: claim '{c.text[:60]}' cites lines not on the current fact sheet: {', '.join(missing)}")
        if c.verdict != "ENTAILED":
            blocks.append(f"TRUTH: claim '{c.text[:60]}' is {c.verdict}, not ENTAILED by its fact lines")
    return blocks


def freeze_gate(now: datetime, active_freeze_until: datetime | None) -> list[str]:
    if active_freeze_until and now < active_freeze_until:
        return [f"FREEZE: this ASIN is frozen until {active_freeze_until.isoformat()}"]
    return []


def isolation_gate(other_open_experiments: int) -> list[str]:
    if other_open_experiments > 0:
        return ["ISOLATION: this ASIN already has an open experiment; finish or discard it first"]
    return []


def baseline_gate(sqp_weeks_loaded: int, min_weeks: int = MIN_SQP_WEEKS) -> list[str]:
    if sqp_weeks_loaded < min_weeks:
        return [f"BASELINE: only {sqp_weeks_loaded} SQP weeks loaded; at least {min_weeks} are needed to measure a push"]
    return []


def push_gates(*, now: datetime, changed_fields: list[str], claims: list[Claim], fact_line_keys: set[str] | None,
               active_freeze_until: datetime | None, other_open_experiments: int, sqp_weeks_loaded: int) -> list[str]:
    """All gates for the live push, in one list."""
    return (truth_gate(changed_fields, claims, fact_line_keys) + freeze_gate(now, active_freeze_until)
            + isolation_gate(other_open_experiments) + baseline_gate(sqp_weeks_loaded))
