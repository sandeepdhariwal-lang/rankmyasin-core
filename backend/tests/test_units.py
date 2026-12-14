import os

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

from app.db import normalize_db_url  # noqa: E402
from app.finops import compute_cost_usd  # noqa: E402
from app.layers.layer1_ingest import content_hash, last_full_week  # noqa: E402
from app.layers.layer1_linter import lint_pdp  # noqa: E402
from app.layers.layer4_synthesis import retention_check  # noqa: E402

PDP = {"title": "Brand Teether for Babies 3+ Months - Beechwood", "bullets": ["MATERIAL: Beechwood and silicone."] * 5,
       "description": "Hand wash.", "backend_keywords": "teething ring", "a_plus_text": None}


def test_hash_ignores_whitespace_but_not_content():
    a = content_hash(PDP)
    assert a == content_hash({**PDP, "title": "  Brand   Teether for Babies 3+ Months - Beechwood "})
    assert a != content_hash({**PDP, "title": PDP["title"] + "!"})
    assert len(a) == 64


def test_linter_has_18_rules_and_flags_medical():
    res = lint_pdp({**PDP, "bullets": ["SOOTHES SORE GUMS: relieves teething pain."] + PDP["bullets"][1:]})
    assert len(res) == 18
    assert not next(r for r in res if r.rule_code == "R12_MEDICAL_CLAIM").passed
    assert next(r for r in res if r.rule_code == "R14_AGE_GRADE_MISSING").passed


def test_cost_tiers():
    assert compute_cost_usd("gemini-2.5-flash", 1_000_000, 0, 0) == 0.30
    assert compute_cost_usd("gemini-2.5-pro", 0, 100_000, 0) == 0.0125
    assert compute_cost_usd("gemini-2.5-pro", 300_000, 0, 0) == 0.75  # long-context tier
    assert compute_cost_usd("fixture/gemini-2.5-flash", 0, 0, 1_000_000) == 2.50


def test_retention_check_plurals():
    pct, missing = retention_check({"title": "Wooden Teethers", "bullets": [], "backend_keywords": "ring"},
                                   [{"roots": ["teether", "wooden", "rings", "montessori"]}])
    assert missing == ["montessori"] and pct == 75.0


def test_db_url_and_week():
    assert normalize_db_url("postgres://u@h:6543/db").startswith("postgresql+psycopg://")
    from datetime import date
    assert last_full_week(date(2026, 12, 14)) == (date(2026, 12, 6), date(2026, 12, 12))
