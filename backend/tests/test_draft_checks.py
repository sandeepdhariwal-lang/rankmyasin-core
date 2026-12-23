"""Early checks on a draft, against a trimmed copy of Amazon's TEETHER schema."""
import copy
import json
from pathlib import Path

from app import listing_push as lp
from app.draft_checks import check_draft, compare_with_amazon, rejected_phrases
from app.layers.layer4_synthesis import amazon_rule_errors
from app.schema_cache import affected, diff_schemas, schema_hash

MP = "ATVPDKIKX0DER"
SCHEMA = json.loads((Path(__file__).parent / "contract/shapes/product_type_schema.json").read_text())


def _v(*values):
    return [{"value": v, "language_tag": "en_US", "marketplace_id": MP} for v in values]


LIVE = {"item_name": _v("Acme Wooden Teether, 3-12 Months"), "bullet_point": _v("Solid beechwood ring."),
        "title_differentiation": _v("Beechwood, Easy Grasp"), "product_description": _v("A wooden teether."),
        "brand": _v("Acme"), "country_of_origin": [{"value": "IN", "marketplace_id": MP}], "theme": _v("Nature")}
# the shape and wording of Amazon's own rejection
REJECTION = {"code": "100473", "severity": "ERROR", "attributeNames": ["title_differentiation"], "message":
             "The Item Highlight has following prohibited phrases [Baby Shower Gift], which is not compliant with "
             "Amazon policy and should be removed from the Item Highlight."}
PHRASES = rejected_phrases([REJECTION])


def _check(proposed=None, attributes=None, live=LIVE, schema=SCHEMA, phrases=PHRASES, policy=False):
    current = lp.current_values(live, MP)
    attr_patches, bad = lp.build_attribute_patches(attributes or {}, live, MP)
    assert not bad
    return check_draft(proposed=proposed or {}, current=current, live_attrs=live, schema=schema, phrases=phrases,
                       patches=lp.build_patches(proposed or {}, current, MP) + attr_patches, policy=policy)


def _codes(findings):
    return [(f["severity"], f["code"], f["attribute"]) for f in findings]


def test_baby_shower_gift_is_caught_in_highlights_only():
    assert PHRASES == [{"attribute": "title_differentiation", "phrase": "baby shower gift", "code": "100473",
                        "message": REJECTION["message"]}]
    f = _check({"item_highlights": "Easy Grasp, BABY  Shower Gift, 3-12 Months"})
    assert _codes(f) == [("error", "REJECTED_PHRASE", "title_differentiation")]
    assert f[0]["field"] == "item_highlights"
    assert _check({"bullets": ["A baby shower gift for new parents."]}) == []  # Amazon accepts it in a bullet
    assert _check({"item_highlights": "Baby Shower Gifting Idea"}) == []  # whole words only


def test_rejected_phrases_ignores_other_issues():
    assert rejected_phrases(None) == []
    assert rejected_phrases([{"code": "90000900", "message": "x [y]", "attributeNames": ["theme"]}]) == []
    two = {**REJECTION, "message": "has following prohibited phrases [Best Gift, Hot Item], which"}
    assert [p["phrase"] for p in rejected_phrases([two])] == ["best gift", "hot item"]


def test_attribute_that_no_longer_applies_is_a_warning_like_amazons():
    f = _check(attributes={"theme": ["Natural Wood"]})
    assert _codes(f) == [("warning", "NOT_APPLICABLE", "theme")]
    amazon = [{"code": "90000900", "severity": "WARNING", "attributeNames": ["theme"], "message": "..."}]
    assert compare_with_amazon(f, amazon) == {"missed": [], "not_reported_by_amazon": []}


def test_schema_limits():
    f = _check({"bullets": ["x" * 601]}, {"size": ["y" * 51], "item_package_weight": [{"unit": "stone", "value": 2}]})
    msgs = {x["attribute"]: x["message"] for x in f if x["severity"] == "error"}
    assert "601 characters; the limit is 600" in msgs["bullet_point"]
    assert "51 characters; the limit is 50" in msgs["size"]
    assert "unit 'stone' is not one of" in msgs["item_package_weight"]


def test_amazon_only_keywords_are_enforced():
    f = _check({"bullets": [f"Bullet {i}" for i in range(11)]})
    assert "has 11 values; the limit is 10" in f[0]["message"]
    f = _check(attributes={"material": ["é" * 1001]})
    assert any("2002 bytes; the limit is 2000" in x["message"] for x in f)
    other = [{"value": f"b{i}", "language_tag": lang, "marketplace_id": MP} for lang in ("en_US", "es_US") for i in range(8)]
    assert not [x for x in check_draft(proposed={}, current={}, live_attrs=None, schema=SCHEMA, phrases=[], policy=False,
                                       patches=[{"path": "/attributes/bullet_point", "value": other}])
                if x["code"] == "SCHEMA_MAXUNIQUEITEMS"]  # the limit is per language


def test_existing_problems_are_not_blamed_on_the_draft():
    live = {k: v for k, v in LIVE.items() if k != "country_of_origin"}  # a required attribute is already missing
    live["item_package_weight"] = [{"unit": "IN", "value": 1, "marketplace_id": MP}]
    assert _check({"description": "A smooth wooden teether."}, live=live) == []


def test_conditional_rules_use_the_whole_listing():
    patch = [{"path": "/attributes/parentage_level", "value": [{"value": "child", "marketplace_id": MP}]}]
    f = check_draft(proposed={}, current={}, patches=patch, live_attrs=LIVE, schema=SCHEMA, phrases=[], policy=False)
    assert any("child_parent_sku_relationship" in x["message"] for x in f)
    f = check_draft(proposed={}, current={}, patches=patch, live_attrs=None, schema=SCHEMA, phrases=[], policy=False)
    assert f == []  # the rest of the listing isn't known, so nothing is claimed


def test_non_standard_value_is_a_hint_not_an_error():
    f = _check(attributes={"material": ["Beech Wood", "Walnut Wood"]})
    assert _codes(f) == [("warning", "NON_STANDARD_VALUE", "material")] and f[0]["evidence"] == "Walnut Wood"
    assert compare_with_amazon(f, []) == {"missed": [], "not_reported_by_amazon": []}


def test_long_live_title_blocks_new_highlights():
    f = _check({"item_highlights": "Easy Grasp Ring"}, live={**LIVE, "item_name": _v("T" * 76)})
    assert ("error", "HIGHLIGHTS_NEED_SHORT_TITLE", "title_differentiation") in _codes(f)


def test_policy_reports_only_new_problems():
    f = _check({"bullets": ["Relieves teething pain."]}, policy=True)
    assert "R12_MEDICAL_CLAIM" in [x["code"] for x in f] and all(x["severity"] == "warning" for x in f)
    assert "R06_BULLET_COUNT" not in [x["code"] for x in f]  # the live listing has one bullet too


def test_works_without_a_schema_and_compares_with_amazon():
    f = _check({"item_highlights": "Baby Shower Gift"}, schema=None)
    assert _codes(f) == [("error", "REJECTED_PHRASE", "title_differentiation")]
    assert compare_with_amazon(f, [])["not_reported_by_amazon"] == ["title_differentiation"]
    assert compare_with_amazon([], [REJECTION])["missed"] == [{"attribute": "title_differentiation", "code": "100473"}]


def test_rewrite_attempts_are_told_what_amazon_would_reject():
    pdp = {"title": "Acme Teether", "bullets": ["a"], "item_highlights": None}
    rw = {"title": "Acme Teether", "item_highlights": "Easy Grasp, Baby Shower Gift", "bullets": ["b" * 601]}
    errs = amazon_rule_errors(rw, pdp, SCHEMA, PHRASES, MP)
    assert {e["rule"] for e in errs} == {"REJECTED_PHRASE", "SCHEMA_MAXLENGTH"}
    assert any(e["message"].startswith("item_highlights:") for e in errs)
    assert amazon_rule_errors({**rw, "item_highlights": "Easy Grasp", "bullets": ["b"]}, pdp, None, PHRASES, MP) == []


def test_schema_diff_and_affected_listings():
    new = copy.deepcopy(SCHEMA)
    new["properties"]["item_name"]["title"] = "Reworded"
    assert schema_hash(new) != schema_hash(SCHEMA) and diff_schemas(SCHEMA, new) == {}  # wording doesn't matter
    del new["properties"]["size"]
    new["properties"]["choking_hazard"] = {"type": "array"}
    new["required"] = new["required"] + ["choking_hazard"]
    new["properties"]["material"]["items"]["properties"]["value"]["anyOf"][1]["enum"].remove("Beech Wood")
    new["properties"]["title_differentiation"]["items"]["properties"]["value"]["maxLength"] = 100
    d = diff_schemas(SCHEMA, new)
    assert d == {"removed": ["size"], "added": ["choking_hazard"], "newly_required": ["choking_hazard"],
                 "values_removed": {"material": ["Beech Wood"]},
                 "limits_changed": {"title_differentiation": {"maxLength": [125, 100]}}}
    hits = affected(d, {**LIVE, "size": _v("4 in"), "material": _v("Beech Wood", "Wood")})
    assert len(hits) == 4 and any("'choking_hazard' is now required" in h for h in hits)
    assert affected({"removed": ["size"]}, LIVE) == []
