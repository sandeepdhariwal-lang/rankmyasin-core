from app.attribute_gaps import Query, analyse, query_age

MP = "ATVPDKIKX0DER"
SCHEMA = {
    "material": {"items": {"properties": {"value": {"anyOf": [{"type": "string"},
                                                              {"enum": ["Beech Wood", "Wood", "Rubber"]}]}}}},
    "material_type_free": {"items": {"properties": {"value": {"anyOf": [{"type": "string"},
                                                                        {"enum": ["Plastic Free", "BPA Free"]}]}}}},
    "manufacturer_minimum_age": {"items": {"properties": {"value": {"type": "number"}}}},
    "manufacturer_maximum_age": {"items": {"properties": {"value": {"type": "number"}}}},
    "age_range_description": {"items": {"properties": {"value": {"anyOf": [{"type": "string"},
                                                                           {"enum": ["Infant", "Newborn"]}]}}}},
    "compliance_media": {"items": {"properties": {}}},
}
ATTRS = {"material": [{"value": "Beech Wood"}, {"value": "Walnut Wood"}],
         "material_type_free": [{"value": "Plastic Free"}],
         "manufacturer_minimum_age": [{"value": 3.0}], "manufacturer_maximum_age": [{"value": 12.0}],
         "age_range_description": [{"value": "Infant"}]}
TEXT = "Wooden teether, plastic-free, for babies 3–12 months"


def _rows(queries):
    return {r.intent: r for r in analyse(queries, SCHEMA, ATTRS, TEXT)["intents"]}


def test_query_age():
    assert query_age("baby chew toys 6 to 12 months") == (6, 12)
    assert query_age("wooden toys for 0-6 months") == (0, 6)
    assert query_age("newborn toys") == (0, 3)
    assert query_age("wooden teether") is None


def test_material_mismatch_is_skipped_not_chased():
    r = _rows([Query("natural rubber teether", 400), Query("wooden teether", 100)])
    assert r["rubber material"].fit == "not your product"
    assert r["rubber material"].action.startswith("skip")
    assert r["wood material"].volume == 100


def test_nonstandard_values_and_empty_fields_are_gaps():
    r = _rows([Query("wooden teether", 100), Query("non toxic teether", 50)])
    assert any("Walnut Wood" in i for i in r["wood material"].issues)
    assert any("compliance_media is empty" in i for i in r["non-toxic / safe"].issues)


def test_age_fit():
    r = _rows([Query("newborn toys", 1000), Query("teething toys 6-12 months", 10), Query("toys 18 months", 5)])
    assert r["newborn (0-3 months)"].fit.startswith("partly")
    assert any("don't claim newborn" in i for i in r["newborn (0-3 months)"].issues)
    assert r["age 6-12 months"].fit == "fits" and r["age 6-12 months"].action == "ok"
    assert r["age 18 months"].fit == "not your product"


def test_ranking_puts_fixes_first_by_volume():
    rows = analyse([Query("wooden teether", 10), Query("non toxic teether", 500)], SCHEMA, ATTRS, TEXT)["intents"]
    fixes = [r for r in rows if r.action == "fix"]
    assert fixes == sorted(fixes, key=lambda r: -r.volume)
    assert rows[0].action == "fix"
