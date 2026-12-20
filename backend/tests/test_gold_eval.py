from app.gold_eval import owner_fit, score
from app.layers.layer2_mining import rule_intent
from app.layers.layer3_semantics import SIM_THRESHOLDS, esci_label, material_roots, negated_in_text

TH = SIM_THRESHOLDS["live"]
FLOWER_ENTS = {"materials": [{"name": "Beech Wood"}, {"name": "Walnut Wood"}], "excluded_materials": [],
               "age_guidance": {"min_months": 3}}
FLOWER_TEXT = ("wooden teether for babies | beechwood teething toy. solid unfinished beechwood with one walnut piece. "
               "no plastic, paint, silicone or coating anywhere. natural wood.")


def test_material_roots_drop_qualifiers():
    assert material_roots("natural rubber") == ["rubber"]
    assert material_roots("Wooden") == ["wood"]
    assert material_roots("organic") == []
    assert material_roots("non toxic") == []


def test_negated_material_in_listing():
    assert negated_in_text("silicone", FLOWER_TEXT)
    assert negated_in_text("bpa", "bpa-free and safe")
    assert not negated_in_text("wood", FLOWER_TEXT)


def test_natural_rubber_is_a_material_mismatch_for_a_wooden_teether():
    # Gold set 19 Dec 2026: owner judged N; the engine said E at 0.99 because "natural" was read as the material.
    label, _, why = esci_label(0.9, {"product_type": "teether", "material": "natural rubber"}, FLOWER_ENTS, FLOWER_TEXT, TH)
    assert label == "S" and "material:natural rubber" in why  # Amazon ESCI: another material is a Substitute
    assert owner_fit(label, True) == "N"                         # the owner's scale: not relevant


def test_other_material_conflicts_and_wood_still_matches():
    assert esci_label(0.9, {"product_type": "teether", "material": "leather"}, FLOWER_ENTS, FLOWER_TEXT, TH)[0] == "S"
    assert esci_label(0.9, {"product_type": "teether", "material": "wooden"}, FLOWER_ENTS, FLOWER_TEXT, TH)[0] == "E"
    assert esci_label(0.9, {"product_type": "teether", "material": "natural"}, FLOWER_ENTS, FLOWER_TEXT, TH)[0] == "E"


def test_listing_that_excludes_a_material_conflicts_even_if_extractor_listed_it():
    ents = {**FLOWER_ENTS, "materials": FLOWER_ENTS["materials"] + [{"name": "silicone"}]}
    assert esci_label(0.9, {"product_type": "teether", "material": "silicone"}, ents, FLOWER_TEXT, TH)[0] == "S"


def test_age_mismatch_stays_a_substitute():
    assert esci_label(0.9, {"product_type": "teether", "audience": "newborn"}, FLOWER_ENTS, FLOWER_TEXT, TH)[0] == "S"


def test_rule_intent_reads_specific_material_first():
    assert rule_intent("natural rubber teether")["material"] == "natural rubber"
    assert rule_intent("leather teether for babies")["material"] == "leather"


def test_score_maps_esci_to_owner_scale():
    gold = [{"search_query": "a", "fit": "E"}, {"search_query": "b", "fit": "N"},
            {"search_query": "c", "fit": "N"}, {"search_query": "d", "fit": "S"}]
    labels = {"a": {"esci_label": "E"}, "b": {"esci_label": "I"}, "c": {"esci_label": "C"}}
    r = score(gold, labels)
    assert (r["n"], r["scored"], r["agree"], r["agreement"]) == (4, 3, 3, 1.0)
    assert r["rows"][3]["engine_fit"] is None and r["rows"][3]["agree"] is None
    r = score(gold, {"a": {"esci_label": "S"}, "b": {"esci_label": "E"}})
    assert r["agree"] == 0 and r["confusion"] == {"E>S": 1, "N>E": 1}
    assert score([{"search_query": "x", "fit": "N"}], {"x": {"esci_label": "S", "material_conflict": True}})["agree"] == 1


def test_wood_species_match_a_wooden_query():
    maple = {"materials": [{"name": "maple"}], "excluded_materials": [], "age_guidance": {}}
    text = "maple teething ring, smooth and untreated."
    assert esci_label(0.9, {"product_type": "teething ring", "material": "wooden"}, maple, text, TH)[0] == "E"
    assert esci_label(0.9, {"product_type": "teether", "material": "silicone"}, maple, text, TH)[0] == "S"


def test_qualified_exclusion_does_not_exclude_the_material():
    # Live Flower listing, 19 Dec 2026: material_type_free includes "Treated wood Free".
    ents = {"materials": [{"name": "Beechwood"}], "age_guidance": {"min_months": 3},
            "excluded_materials": ["plastic free", "treated wood", "treated wood free", "toxic paint"]}
    text = "solid beechwood. plastic free, treated wood free, toxic paint free."
    assert esci_label(0.9, {"product_type": "teething ring", "material": "wooden"}, ents, text, TH)[0] == "E"
    assert esci_label(0.9, {"product_type": "teether", "material": "plastic"}, ents, text, TH)[0] == "S"
    assert negated_in_text("plastic", text) and not negated_in_text("wood", text)


# ---------------------------------------------------------------- owner-scale fit (intent_fit)
from app.intent_fit import intent_fit  # noqa: E402

LIVE_TEXT = ("wooden teether for babies | beechwood teething toy | no paint | hippotoys. no freezing needed. "
             "teether + gentle rattle in one. for babies 3-12 months.")


FACTS = "lead free and phthalate free, confirmed by the cpsia third-party lab report."


def fit(intent, esci="E", facts=FACTS):
    return intent_fit(intent, esci, FLOWER_ENTS, LIVE_TEXT, own_brand="HippoToys", country_of_origin="IN",
                      facts_low=facts)[0]


def test_fit_different_product_by_head_noun():
    assert fit({"product_type": "teething necklace"}) == "N"
    assert fit({"product_type": "teething gel"}) == "N"
    assert fit({"product_type": "teething toy", "material": "wood"}) == "E"
    assert fit({"product_type": "teether"}) == "E"


def test_fit_broad_shelf_is_substitute_but_core_kind_is_not():
    assert fit({"product_type": "baby toys"}) == "S"
    assert fit({"product_type": "toy", "is_gift": True}) == "S"
    assert fit({"product_type": "teething toys", "audience": "6-12 months"}) == "E"


def test_fit_brands():
    assert fit({"product_type": "teether", "brand": "Sophie la girafe"}) == "N"
    assert fit({"product_type": "teether", "brand": "Hippo Toys"}) == "E"


def test_fit_claims_against_listing_and_origin():
    assert fit({"product_type": "teether", "claims": ["freezer safe"]}) == "N"
    assert fit({"product_type": "toys", "claims": ["made in usa"]}) == "N"
    assert fit({"product_type": "teether", "claims": ["lead free"]}) == "E"


def test_fit_material_and_complement():
    assert fit({"product_type": "teether", "material": "silicone"}, esci="S") == "N"
    assert fit({"product_type": "clip", "complement_of": "teether"}, esci="C") == "N"


def test_fit_claims_need_listing_or_fact_sheet_support():
    assert fit({"product_type": "teether", "claims": ["lead free"]}, facts="") == "S"
    assert fit({"product_type": "teether", "claims": ["organic"]}) == "S"
    assert fit({"product_type": "teether", "claims": ["no drop"]}) == "S"
    assert fit({"product_type": "teether", "claims": ["no paint"]}) == "E"


def test_fit_other_wood_and_mouth_objects_are_substitutes():
    assert fit({"product_type": "teether", "material": "maple"}, esci="S") == "S"
    assert fit({"product_type": "teether", "material": "neem wood"}, esci="S") == "S"
    assert fit({"product_type": "pacifier", "material": "wooden"}) == "S"
    assert fit({"product_type": "teether spoons", "material": "wood"}) == "S"
    assert fit({"product_type": "pacifier"}) == "N"
    assert fit({"product_type": "pacifier", "material": "silicone"}) == "N"


def test_fit_other_brand_stays_not_relevant_even_in_wood():
    assert fit({"product_type": "teether", "brand": "Razbaby", "material": "wood"}) == "N"


def test_fit_implied_material_conflict():
    assert fit({"product_type": "teether", "material": "silicone"}, esci="E") == "N"


def test_fit_rattle_is_second_function():
    assert fit({"product_type": "rattle", "material": "wood"}) == "S"
    assert fit({"product_type": "wooden rattle", "material": "wood"}) == "S"
    assert fit({"product_type": "rattles", "audience": "0-6 months"}) == "S"
    assert fit({"product_type": "rattle", "material": "silicone"}, esci="S") == "N"
    assert fit({"product_type": "teether rattle"}) == "E"


def test_fit_plain_toy_search_is_substitute():
    assert fit({"query": "teething toys", "product_type": "teething toys", "audience": "baby"}) == "S"
    assert fit({"query": "baby chew toys", "product_type": "chew toys", "audience": "baby"}) == "S"
    assert fit({"query": "teething toys 3-6 months+", "product_type": "teething toys",
                "audience": "3-6 months+"}) == "E"
    assert fit({"query": "wooden teething toys", "product_type": "wooden teething toys", "material": "wood"}) == "E"
    assert fit({"query": "baby teether toys", "product_type": "teether toys", "audience": "baby"}) == "E"
    assert fit({"query": "natural teething toys", "product_type": "teething toys", "claims": ["natural"]}) == "E"
