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
    assert len(res) == 19
    assert not next(r for r in res if r.rule_code == "R12_MEDICAL_CLAIM").passed
    assert next(r for r in res if r.rule_code == "R14_AGE_GRADE").passed


def test_cost_tiers():
    assert compute_cost_usd("gemini-2.5-flash", 1_000_000, 0, 0) == 0.30  # legacy price kept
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


def test_parse_listing_item():
    from app.layers.layer1_ingest import parse_listing_item
    m = "ATVPDKIKX0DER"
    item = {
        "sku": "HT-FLOWER-PINK",
        "summaries": [{"marketplaceId": m, "asin": "B0DH4KZMP5", "itemName": "fallback", "status": ["BUYABLE", "DISCOVERABLE"]}],
        "attributes": {
            "item_name": [{"value": "HippoToys Flower Teether 3+ Months", "language_tag": "en_US", "marketplace_id": m}],
            "bullet_point": [{"value": "Bullet one", "language_tag": "en_US", "marketplace_id": m},
                             {"value": "Puce deux", "language_tag": "fr_CA", "marketplace_id": "A2EUQ1WTGCTBG2"},
                             {"value": "Bullet two", "language_tag": "en_US", "marketplace_id": m}],
            "product_description": [{"value": "Desc.", "language_tag": "en_US", "marketplace_id": m}],
            "generic_keyword": [{"value": "teething ring", "language_tag": "en_US", "marketplace_id": m}],
            "list_price": [{"value": 12.99, "currency": "USD", "marketplace_id": m}],
            "color": [{"value": "Pink", "marketplace_id": m}],
        },
    }
    p = parse_listing_item(item, m)
    assert p["title"] == "HippoToys Flower Teether 3+ Months"
    assert p["bullets"] == ["Bullet one", "Bullet two"]
    assert p["backend_keywords"] == "teething ring" and p["price_usd"] == 12.99
    assert p["raw_attributes"]["sku"] == "HT-FLOWER-PINK" and "color" in p["raw_attributes"]


def test_pricing_override(monkeypatch):
    import importlib
    import app.finops as f
    monkeypatch.setenv("MODEL_PRICING_JSON", '{"gemini-3.8-flash": [0.4, 0.04, 2.0]}')
    importlib.reload(f)
    assert f.compute_cost_usd("gemini-3.8-flash", 1_000_000, 0, 1_000_000) == 2.4
    assert f.compute_cost_usd("gemini-3.1-pro-preview", 100_000, 0, 0) == 0.2
    assert f.compute_cost_usd("gemini-3.1-pro-preview", 1_000_000, 0, 0) == 4.0  # >200k tier


def test_age_conflict_flagged():
    from app.layers.layer1_linter import lint_pdp
    from app.layers.layer1_ner import rule_extract
    pdp = {**PDP, "bullets": ["SIZE: For babies 0–12 months.", "GRIP: Flower shape for babies from 3 months."] + PDP["bullets"][2:]}
    r14 = next(r for r in lint_pdp(pdp) if r.rule_code == "R14_AGE_GRADE")
    assert not r14.passed and "0, 3" in r14.message
    a = rule_extract(" ".join(pdp["bullets"]))["age_guidance"]
    assert a["min_months"] == 0 and a["max_months"] == 12 and a["conflicting_age_statements"]
