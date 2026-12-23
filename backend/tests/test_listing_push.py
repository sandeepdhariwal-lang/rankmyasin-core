"""Listing push: patch building, preview gating and read-back, with fake SP-API responses."""
import asyncio
from types import SimpleNamespace

from app import listing_push as lp

MP = "ATVPDKIKX0DER"


def _attrs(**kv):
    return {k: [{"value": x, "language_tag": "en_US", "marketplace_id": MP} for x in (v if isinstance(v, list) else [v])]
            for k, v in kv.items()}


CURRENT = lp.current_values(_attrs(item_name="Wooden Tambourine", bullet_point=["A", "B"],
                                   generic_keyword="toy drum"), MP)


def test_current_values_maps_amazon_attributes():
    assert CURRENT["title"] == "Wooden Tambourine"
    assert CURRENT["bullets"] == ["A", "B"]
    assert CURRENT["description"] is None


def test_current_values_skips_other_marketplaces_and_languages():
    a = {"item_name": [{"value": "DE", "language_tag": "de_DE", "marketplace_id": "A1PA6795UKMFR9"},
                       {"value": "US", "language_tag": "en_US", "marketplace_id": MP}]}
    assert lp.current_values(a, MP)["title"] == "US"


def test_build_patches_only_changed_fields():
    ops = lp.build_patches({"title": "Wooden  Tambourine", "bullets": ["A", "B2"]}, CURRENT, MP)
    assert [o["path"] for o in ops] == ["/attributes/bullet_point"]  # title differs only in spacing
    assert ops[0]["op"] == "replace"
    assert ops[0]["value"] == [{"value": "A", "language_tag": "en_US", "marketplace_id": MP},
                               {"value": "B2", "language_tag": "en_US", "marketplace_id": MP}]


def test_build_patches_single_value_field():
    ops = lp.build_patches({"description": "New text"}, CURRENT, MP)
    assert ops == [{"op": "replace", "path": "/attributes/product_description",
                    "value": [{"value": "New text", "language_tag": "en_US", "marketplace_id": MP}]}]


def test_validate_proposed():
    assert lp.validate_proposed({}) == ["nothing to change"]
    assert any("unknown field" in p for p in lp.validate_proposed({"price": "9.99"}))
    assert any("limit is 75" in p for p in lp.validate_proposed({"title": "x" * 76}))
    assert any("list of text" in p for p in lp.validate_proposed({"bullets": "one"}))
    assert lp.validate_proposed({"title": "Wooden Tambourine for Toddlers", "bullets": ["a"]}) == []


def test_has_errors():
    assert lp.has_errors([{"severity": "ERROR", "code": "90220"}])
    assert not lp.has_errors([{"severity": "WARNING"}])
    assert not lp.has_errors(None)


def test_readback_match_and_mismatch():
    live = dict(CURRENT, bullets=["A", "B2"])
    assert lp.compare_readback({"bullets": ["A", "B2"]}, live)["all_match"]
    rb = lp.compare_readback({"bullets": ["A", "B2"], "title": "New title"}, live)
    assert not rb["all_match"] and rb["fields"]["title"]["live"] == "Wooden Tambourine"


class FakeAPI:
    calls: list = []

    def search_listings_items(self, seller_id, **kw):
        return SimpleNamespace(payload={"items": [
            {"sku": "OLD", "summaries": [{"marketplaceId": MP, "status": ["DISCOVERABLE"], "productType": "TOY"}]},
            {"sku": "TAMB-1", "summaries": [{"marketplaceId": MP, "status": ["BUYABLE"],
                                             "productType": "MUSICAL_INSTRUMENTS"}],
             "attributes": _attrs(item_name="Wooden Tambourine")}]})

    def patch_listings_item(self, seller_id, sku, **kw):
        FakeAPI.calls.append((sku, kw))
        return SimpleNamespace(payload={"status": "VALID" if kw.get("mode") else "ACCEPTED",
                                        "submissionId": "s1", "issues": []})


def _pusher():
    p = object.__new__(lp.ListingPusher)
    p.credentials, p.marketplace, p.marketplace_id, p.seller_id = {}, None, MP, "SELLER"
    p._api = lambda: FakeAPI()
    return p


def test_pusher_prefers_buyable_and_preview_sends_mode():
    asyncio.run(_pusher_flow())


async def _pusher_flow():
    p = _pusher()
    found = await p.find("B0CD42KQ3K")
    assert found["sku"] == "TAMB-1" and found["product_type"] == "MUSICAL_INSTRUMENTS"
    assert found["current"]["title"] == "Wooden Tambourine"
    FakeAPI.calls.clear()
    ops = lp.build_patches({"title": "Wooden Tambourine for Kids"}, found["current"], MP)
    res = await p.patch(found["sku"], found["product_type"], ops, preview=True)
    assert res["status"] == "VALID"
    sku, kw = FakeAPI.calls[0]
    assert sku == "TAMB-1" and kw["mode"] == "VALIDATION_PREVIEW"
    assert kw["body"] == {"productType": "MUSICAL_INSTRUMENTS", "patches": ops}
    await p.patch(found["sku"], found["product_type"], ops, preview=False)
    assert "mode" not in FakeAPI.calls[1][1]


def test_patch_reports_amazon_400_as_issues():
    from sp_api.base.exceptions import SellingApiBadRequestException

    class Bad(FakeAPI):
        def patch_listings_item(self, seller_id, sku, **kw):
            raise SellingApiBadRequestException([{"code": "InvalidInput", "message": "bad attribute"}], {})
    p = _pusher()
    p._api = lambda: Bad()
    res = asyncio.run(p.patch("SKU", "TEETHER", [], preview=True))
    assert res["status"] == "ERROR" and lp.has_errors(res["issues"])
    assert res["issues"][0]["message"] == "bad attribute"


def test_attribute_patches_build_text_and_object_values_and_skip_unchanged():
    live = _attrs(size="3.3 x 2.1 x 0.75 inches", pattern="Solid")
    attrs = {"size": ["3.94 x 3.15 x 0.79 inches"], "pattern": ["Solid"],
             "item_package_weight": [{"unit": "grams", "value": 75}]}
    ops, bad = lp.build_attribute_patches(attrs, live, MP)
    assert not bad
    paths = [o["path"] for o in ops]
    assert paths == ["/attributes/size", "/attributes/item_package_weight"]  # pattern unchanged
    assert ops[0]["value"] == [{"value": "3.94 x 3.15 x 0.79 inches", "language_tag": "en_US", "marketplace_id": MP}]
    assert ops[1]["value"] == [{"unit": "grams", "value": 75, "marketplace_id": MP}]


def test_attribute_patches_reject_unknown_or_empty():
    ops, bad = lp.build_attribute_patches({"item_name": ["x"], "theme": []}, {}, MP)
    assert not ops and len(bad) == 2


def test_changed_fields_include_structured_attributes():
    ops, _ = lp.build_attribute_patches({"size": ["4 x 3 inches"]}, {}, MP)
    text = lp.build_patches({"title": "New"}, CURRENT, MP)
    assert lp.changed_fields(text + ops) == ["title", "size"]


def test_attribute_readback_ignores_tags():
    live = {"item_package_weight": [{"unit": "grams", "value": 75, "marketplace_id": MP}],
            "size": [{"value": "4 x 3 inches", "language_tag": "en_US", "marketplace_id": MP}]}
    rb = lp.compare_attribute_readback({"item_package_weight": [{"unit": "grams", "value": 75}],
                                        "size": ["4 x 3 inches"]}, live, MP)
    assert all(f["matches"] for f in rb.values())
