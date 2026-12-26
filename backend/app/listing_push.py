"""Push an approved listing edit to Amazon through the Listings Items API (2021-08-01).

Three steps, each its own API call, so nothing reaches Amazon without a person's approval:

  preview   patchListingsItem with mode=VALIDATION_PREVIEW: Amazon checks the edit and returns
            issues, and the live listing does not change.
  submit    the same patch, live. Only after a previewed change with no ERROR issue is approved
            by a named person.
  readback  getListingsItem again and compare each field with what was sent. Amazon can accept a
            patch and still show other data on the product page, so "accepted" isn't "live".

Only these fields can be edited here. Images are not covered (they're uploaded, not patched).
"""
from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

# our field name -> (Amazon attribute, is a list of values)
FIELDS: dict[str, tuple[str, bool]] = {
    "title": ("item_name", False),
    "bullets": ("bullet_point", True),
    "description": ("product_description", False),
    "backend_keywords": ("generic_keyword", False),
    # Item Highlights: the attribute present on exactly the listings that show highlights
    # (title_differentiation). Confirm with the Product Type Definitions API before relying on it.
    "item_highlights": ("title_differentiation", False),
    "age_range_description": ("age_range_description", False),
    "care_instructions": ("care_instructions", True),
}
LIMITS = {"title": 75, "item_highlights": 125}  # Amazon's title rule since 27 Jul 2026; highlights field
READBACK_GRACE_HOURS = 48


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip()


def validate_proposed(proposed: dict) -> list[str]:
    """Problems with the edit itself, before anything is sent to Amazon."""
    bad = [f"unknown field '{k}' (editable: {', '.join(FIELDS)})" for k in proposed if k not in FIELDS]
    for k, (_, is_list) in FIELDS.items():
        if k not in proposed:
            continue
        v = proposed[k]
        if is_list and not (isinstance(v, list) and v and all(isinstance(x, str) and x.strip() for x in v)):
            bad.append(f"'{k}' must be a non-empty list of text")
        if not is_list and not (isinstance(v, str) and v.strip()):
            bad.append(f"'{k}' must be non-empty text")
        if k in LIMITS and isinstance(v, str) and len(v) > LIMITS[k]:
            bad.append(f"'{k}' is {len(v)} characters; the limit is {LIMITS[k]}")
    if not proposed:
        bad.append("nothing to change")
    return bad


def current_values(attrs: dict, marketplace_id: str) -> dict[str, Any]:
    """Our editable fields as Amazon holds them now (English values for this marketplace)."""
    out = {}
    for k, (attr, is_list) in FIELDS.items():
        vals = [str(v.get("value")).strip() for v in attrs.get(attr) or []
                if v.get("marketplace_id") in (None, marketplace_id)
                and str(v.get("language_tag") or "en_US").startswith("en") and v.get("value") not in (None, "")]
        out[k] = vals if is_list else (" ".join(vals) or None)
    return out


def build_patches(proposed: dict, current: dict, marketplace_id: str, language: str = "en_US") -> list[dict]:
    """JSON Patch operations for the fields that actually change. Each replaces the whole attribute."""
    ops = []
    for k, v in proposed.items():
        attr, is_list = FIELDS[k]
        new = [_norm(x) for x in v] if is_list else _norm(v)
        old = current.get(k)
        old_n = [_norm(x) for x in old] if is_list and old else (_norm(old) if old else old)
        if new == old_n:
            continue
        values = new if is_list else [new]
        ops.append({"op": "replace", "path": f"/attributes/{attr}",
                    "value": [{"value": x, "language_tag": language, "marketplace_id": marketplace_id}
                              for x in values]})
    return ops


# Structured attributes a check-only preview may also send, beyond the text FIELDS above. A value is a list
# whose items are plain text (sent with language and marketplace) or Amazon's own objects, e.g.
# {"length": {"unit": "millimeters", "value": 109}, ...} for item_package_dimensions.
CHECK_ATTRS = {"size", "theme", "material_type_free", "target_audience_keyword", "material", "item_shape",
               "item_form", "pattern", "item_package_dimensions", "item_package_weight", "item_dimensions",
               "item_weight", "item_thickness"}


def _strip(v: dict) -> dict:
    return {k: x for k, x in v.items() if k not in ("marketplace_id", "language_tag")}


def build_attribute_patches(attributes: dict, live_attrs: dict, marketplace_id: str,
                            language: str = "en_US") -> tuple[list[dict], list[str]]:
    """Replace operations for structured attributes that actually change, and any problems with the request."""
    ops, bad = [], []
    for attr, values in attributes.items():
        if attr not in CHECK_ATTRS:
            bad.append(f"attribute '{attr}' is not checkable here (allowed: {', '.join(sorted(CHECK_ATTRS))})")
            continue
        if not isinstance(values, list) or not values:
            bad.append(f"attribute '{attr}' must be a non-empty list")
            continue
        out = []
        for v in values:
            if isinstance(v, str) and v.strip():
                out.append({"value": _norm(v), "language_tag": language, "marketplace_id": marketplace_id})
            elif isinstance(v, dict) and v:
                out.append({**v, "marketplace_id": marketplace_id})
            else:
                bad.append(f"attribute '{attr}' has an empty or unsupported value")
                break
        else:
            live = [_strip(x) for x in live_attrs.get(attr) or [] if x.get("marketplace_id") in (None, marketplace_id)]
            if [_strip(x) for x in out] != live:
                ops.append({"op": "replace", "path": f"/attributes/{attr}", "value": out})
    return ops, bad


def changed_fields(patches: list[dict]) -> list[str]:
    """Our field names for the attributes a patch list replaces (structured attributes keep Amazon's name)."""
    by_attr = {attr: k for k, (attr, _) in FIELDS.items()}
    out = []
    for p in patches:
        a = p["path"].rsplit("/", 1)[-1]
        if a in by_attr:
            out.append(by_attr[a])
        elif a in CHECK_ATTRS:
            out.append(a)
    return out


def compare_attribute_readback(attributes: dict, live_attrs: dict, marketplace_id: str) -> dict:
    """Which structured attributes Amazon now holds as sent (ignoring marketplace and language tags)."""
    fields = {}
    for attr, values in (attributes or {}).items():
        sent = [{"value": _norm(v)} if isinstance(v, str) else _strip(v) for v in values]
        live = [_strip(x) for x in live_attrs.get(attr) or [] if x.get("marketplace_id") in (None, marketplace_id)]
        fields[attr] = {"matches": sent == live, "live": live}
    return fields


def diff(proposed: dict, current: dict) -> list[dict]:
    """Before/after per field, for the person approving."""
    return [{"field": k, "before": current.get(k), "after": v} for k, v in proposed.items()]


def has_errors(issues: list[dict] | None) -> bool:
    return any(str(i.get("severity", "")).upper() == "ERROR" for i in issues or [])


def compare_readback(proposed: dict, current: dict) -> dict:
    """Which proposed fields Amazon now shows exactly (after normalising spaces and dashes)."""
    fields = {}
    for k, v in proposed.items():
        _, is_list = FIELDS[k]
        got = current.get(k)
        if is_list:
            ok = [_norm(x) for x in v] == [_norm(x) for x in got or []]
        else:
            ok = _norm(v) == _norm(got or "")
        fields[k] = {"matches": ok, "live": got}
    return {"all_match": all(f["matches"] for f in fields.values()), "fields": fields,
            "checked_at": datetime.now(timezone.utc).isoformat()}


class ListingPusher:
    """Thin wrapper over python-amazon-sp-api's ListingsItems, run in a thread (the library is sync)."""
    def __init__(self, settings, connection=None):
        from app.layers.layer1_ingest import SPAPIClient
        c = SPAPIClient(settings, connection)
        self.credentials, self.marketplace = c.credentials, c.marketplace
        self.marketplace_id, self.seller_id = c.marketplace_id, c.seller_id

    def _api(self):
        from sp_api.api import ListingsItems
        return ListingsItems(credentials=self.credentials, marketplace=self.marketplace, version="2021-08-01")

    def _find_sync(self, asin: str) -> dict:
        res = self._api().search_listings_items(
            self.seller_id, marketplaceIds=[self.marketplace_id], identifiers=[asin], identifiersType="ASIN",
            includedData=["summaries", "attributes"])
        items = (res.payload or {}).get("items") or []
        if not items:
            raise LookupError(f"no listing for ASIN {asin} under this seller account")
        def buyable(it):
            return any("BUYABLE" in (sm.get("status") or []) for sm in it.get("summaries") or [])
        it = sorted(items, key=lambda x: not buyable(x))[0]
        summ = next((s for s in it.get("summaries") or [] if s.get("marketplaceId") == self.marketplace_id),
                    (it.get("summaries") or [{}])[0])
        return {"sku": it["sku"], "product_type": summ.get("productType"), "attributes": it.get("attributes") or {},
                "skus_for_asin": [x["sku"] for x in items]}

    def _patch_sync(self, sku: str, product_type: str, patches: list[dict], preview: bool) -> dict:
        kw = {"marketplaceIds": [self.marketplace_id], "includedData": ["issues"],
              "body": {"productType": product_type, "patches": patches}}
        if preview:
            kw["mode"] = "VALIDATION_PREVIEW"
        from sp_api.base.exceptions import SellingApiException
        try:
            res = self._api().patch_listings_item(self.seller_id, sku, **kw)
        except SellingApiException as e:  # 4xx from Amazon: report it as issues instead of a 500
            errs = e.error if isinstance(e.error, list) else [{"message": str(e.error)}]
            return {"status": "ERROR", "submissionId": None,
                    "issues": [{"severity": "ERROR", "code": x.get("code"), "message": x.get("message"),
                                "details": x.get("details")} for x in errs]}
        p = res.payload or {}
        return {"status": p.get("status"), "submissionId": p.get("submissionId"), "issues": p.get("issues") or []}

    async def find(self, asin: str) -> dict:
        found = await asyncio.to_thread(self._find_sync, asin)
        found["current"] = current_values(found["attributes"], self.marketplace_id)
        return found

    async def patch(self, sku: str, product_type: str, patches: list[dict], preview: bool) -> dict:
        return await asyncio.to_thread(self._patch_sync, sku, product_type, patches, preview)


def _product_type_definition_sync(pusher: "ListingPusher", product_type: str, requirements: str) -> dict:
    """Amazon's full attribute definitions for a product type: the JSON Schema that replaced the
    old XML/flat-file templates. The schema is behind a short-lived link, so fetch it here."""
    import requests
    from sp_api.api import ProductTypeDefinitions
    api = ProductTypeDefinitions(credentials=pusher.credentials, marketplace=pusher.marketplace)
    res = api.get_definitions_product_type(
        product_type, marketplaceIds=pusher.marketplace_id, sellerId=pusher.seller_id,
        requirements=requirements, requirementsEnforced="ENFORCED", locale="en_US")
    meta = res.payload or {}
    link = ((meta.get("schema") or {}).get("link") or {}).get("resource")
    schema = requests.get(link, timeout=60).json() if link else None
    return {"meta": {k: v for k, v in meta.items() if k != "schema"}, "schema": schema}


async def product_type_definition(pusher: "ListingPusher", product_type: str, requirements: str = "LISTING") -> dict:
    return await asyncio.to_thread(_product_type_definition_sync, pusher, product_type, requirements)
