"""v3 checks: catalog cross-checks, negation, tri-state Rufus, COSMO depth cap, null-safe score, 75-char rule."""
import asyncio
import json
from pathlib import Path

from app import analysis as A
from app.layers.catalog import parse_catalog_item
from app.layers.layer1_linter import lint_pdp

CAT = Path(__file__).resolve().parent.parent / "app" / "fixtures" / "catalog"


def item(asin):
    return parse_catalog_item(json.loads((CAT / f"{asin}.json").read_text()), "ATVPDKIKX0DER")


class FakeLedger:
    total_cost = 0.0


class FakeLLM:
    live = False
    ledger = FakeLedger()

    def __init__(self, out=None):
        self.out = out

    async def generate_json(self, *, fixture, **kw):
        return self.out if self.out is not None else fixture()


class S:
    FLASH_MODEL = PRO_MODEL = "m"
    FREE_MAX_IMAGES = 7


def test_catalog_parse_and_units():
    it = item("B0DH4KZMP5")
    f = it["facts"]
    assert f["min_age_months"] == 3 and f["weight_g"] == 60 and f["dimensions_cm"]["length"] == 10
    assert it["pdp"]["title"].startswith("Wooden Teether") and len(it["pdp"]["bullets"]) == 7
    assert f["image_count"] == 9 and f["sales_ranks"][0]["rank"] == 612


def test_crosschecks_flower_and_osttrpo():
    t = item("B0DH4KZMP5")
    codes = {c["code"] for c in A.catalog_crosschecks(t["pdp"], t["facts"], {})}
    assert {"AGE_CONFLICT_CATALOG", "CATALOG_MATERIAL_NOT_IN_COPY", "SIZE_ONLY_IN_CATALOG", "BULLETS_OVER_5"} <= codes
    o = item("B0CDC11HZN")
    oc = A.catalog_crosschecks(o["pdp"], o["facts"], {})
    assert oc[0]["code"] == "TITLE_OVER_75" and oc[0]["severity"] == "critical"


def test_negated_materials_are_excluded():
    t = item("B0DH4KZMP5")
    llm_out = {"materials": [{"name": "silicone", "detail": None}, {"name": "beechwood", "detail": None}],
               "excluded_materials": ["plastic"]}
    from app.layers.layer1_ner import rule_extract
    text = A.pdp_text(t["pdp"])
    ents = A.merge_entities(llm_out, rule_extract(text), t["facts"], text)
    names = {m["name"].lower() for m in ents["materials"]}
    assert "silicone" not in names and "beechwood" in names and "silicone" in ents["excluded_materials"]
    assert ents["dimensions_weight"]["weight_g"] == 60 and ents["care"]


def test_rufus_post_checks_downgrade():
    pdp = {"title": "Wooden teether", "bullets": ["Solid beechwood, BPA free."]}
    qs = [{"question": "Is it BPA free?", "priority": "MUST", "intent_category": "material"},
          {"question": "How do I clean it?", "priority": "MUST", "intent_category": "care"},
          {"question": "How heavy is it?", "priority": "SHOULD", "intent_category": "size"}]
    out = {"answers": [
        {"answer_status": "full", "evidence_quotes": ["Solid beechwood, BPA free."], "missing_info": "explicit BPA statement"},
        {"answer_status": "full", "evidence_quotes": ["wipe with a cloth"], "missing_info": None},
        {"answer_status": "partial", "evidence_quotes": [], "catalog_only": True, "missing_info": None}]}
    rows = asyncio.run(A.rufus_answers(FakeLLM(out), S, pdp, None, qs))
    assert [r["answer_status"] for r in rows] == ["partial", "none", "partial"]
    assert A.rufus_coverage(rows) == (1 * 0.5 + 0 + 0.5 * 0.5) / 2.5


def test_cosmo_depth_cap_and_missing_relations():
    pdp = {"title": "Wooden teether safe for babies", "bullets": []}
    out = {"relations": [{"relation_type": "x_wants", "score": 92, "coverage": "explicit",
                          "evidence_quote": "safe for babies", "has_concrete_spec": False}]}
    rows = asyncio.run(A.cosmo_critic(FakeLLM(out), S, pdp, None, [], []))
    xw = next(r for r in rows if r["relation_type"] == "x_wants")
    assert xw["score"] == 70 and len(rows) == 15
    assert sum(r["coverage"] == "missing" for r in rows) == 14


def test_readiness_null_safe():
    lint = [r.__dict__ for r in lint_pdp({"title": "x" * 60, "bullets": ["a" * 20] * 5, "description": "d"})]
    full = A.readiness({"lint_compliance": 1, "entity_completeness": 1, "cosmo_coverage": 1,
                        "rufus_answerability": 1, "catalog_consistency": 1, "image_coverage": None,
                        "friction_health": None}, lint)
    assert full["overall"] == 100.0 and "friction_health" in full["missing_inputs"]
    assert abs(sum(full["weights_used"].values()) - 1) < 1e-3


def test_title_75_is_hard_error():
    r = {x.rule_code: x for x in lint_pdp({"title": "w " * 40, "bullets": []})}
    assert not r["R01_TITLE_LENGTH"].passed and r["R01_TITLE_LENGTH"].severity == "error"
    r2 = {x.rule_code: x for x in lint_pdp({"title": "Short title", "item_highlights": "h" * 130, "bullets": []})}
    assert not r2["R19_ITEM_HIGHLIGHTS"].passed


def test_own_brand_not_flagged_as_competitor():
    r = {x.rule_code: x for x in lint_pdp({"title": "Sophie la girafe Teether", "bullets": [], "brand": "Sophie la girafe"})}
    assert r["R17_COMPETITOR_BRAND"].passed
    r = {x.rule_code: x for x in lint_pdp({"title": "Like Sophie la girafe", "bullets": [], "brand": "HippoToys"})}
    assert not r["R17_COMPETITOR_BRAND"].passed


def test_cosmo_unverified_concrete_and_placement():
    pdp = {"title": "Teether", "bullets": ["a", "b", "Lovely gift for everyone.", "Tested to ASTM F963."]}
    out = {"relations": [
        {"relation_type": "used_for_event", "score": 95, "coverage": "explicit",
         "evidence_quote": "Lovely gift for everyone.", "has_concrete_spec": True},
        {"relation_type": "x_wants", "score": 95, "coverage": "explicit",
         "evidence_quote": "Tested to ASTM F963.", "has_concrete_spec": True}]}
    rows = {r["relation_type"]: r for r in asyncio.run(A.cosmo_critic(FakeLLM(out), S, pdp, None, [], []))}
    assert rows["used_for_event"]["score"] == 70 and not rows["used_for_event"]["has_concrete_spec"]
    assert rows["x_wants"]["score"] == 89  # concrete but late (bullet 4)


def test_image_text_checks():
    rev = {"claims_in_images": ["Firm Hardwood Relief", "8 cm / 3.15 in", "50 g / 1.75 oz"]}
    codes = [c["code"] for c in A.image_crosschecks(rev, {"weight_g": 60, "dimensions_cm": {"length": 10, "width": 8}})]
    assert "IMAGE_RESTRICTED_WORDING" in codes and "IMAGE_WEIGHT_MISMATCH" in codes
    assert "IMAGE_SIZE_MISMATCH" not in codes


def test_title_rules():
    t = item("B0DH4KZMP5")
    req = A.required_title_words(t["pdp"], t["facts"], ["teether"])
    assert "beechwood" in req
    age, conflict = A.listing_age_grade(t["pdp"])
    assert age.lower().startswith("0-12") and not conflict  # fixture copy states one age; 3 is catalog-only
    probs = A._title_problems("Hippo Toys Wooden Teether Toy Flower Shape 3-12 Months", "", "HIPPO TOYS",
                              req, age, 73)
    assert any("brand" in p for p in probs) and any("beechwood" in p for p in probs)
    assert any("age grade" in p for p in probs) and any("characters" in p for p in probs)
