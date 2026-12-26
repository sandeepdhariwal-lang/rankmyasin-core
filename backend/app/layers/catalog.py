"""Public catalog data for ANY ASIN through official SP-API endpoints (no page fetching).

  * Catalog Items API 2022-04-01  getCatalogItem / searchCatalogItems  (Product Listing role)
  * Product Pricing API v0         getItemOffersBatch                  (Pricing role; optional)

parse_catalog_item() turns a catalog payload into the same PDP dict the paid pipeline uses,
plus a normalized `facts` record that the free report cross-checks against the listing copy.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

log = logging.getLogger(__name__)
INCLUDED = "attributes,summaries,images,salesRanks,productTypes"

_TO_CM = {"centimeters": 1.0, "millimeters": 0.1, "meters": 100.0, "inches": 2.54, "feet": 30.48}
_TO_G = {"grams": 1.0, "kilograms": 1000.0, "milligrams": 0.001, "ounces": 28.3495, "pounds": 453.592}


def _vals(attrs: dict, name: str, marketplace_id: str) -> list[Any]:
    rows = attrs.get(name) or []
    def ok(v):
        return v.get("marketplace_id") in (None, marketplace_id) and \
            str(v.get("language_tag") or "en").lower().startswith(("en", "de"))
    picked = [v for v in rows if isinstance(v, dict) and ok(v)] or [v for v in rows if isinstance(v, dict)]
    return [v.get("value") for v in picked if v.get("value") not in (None, "")]


def _first(attrs: dict, name: str, mp: str) -> Any:
    v = _vals(attrs, name, mp)
    return v[0] if v else None


def _measure(m: dict | None, table: dict[str, float]) -> float | None:
    if not isinstance(m, dict) or m.get("value") is None:
        return None
    f = table.get(str(m.get("unit") or "").lower())
    return round(float(m["value"]) * f, 2) if f else None


def _age_months(attrs: dict, name: str, mp: str) -> int | None:
    rows = [r for r in attrs.get(name) or [] if isinstance(r, dict) and r.get("value") is not None]
    if not rows:
        return None
    r = next((x for x in rows if x.get("marketplace_id") in (None, mp)), rows[0])
    unit = str(r.get("unit") or "months").lower()  # Amazon's default unit for these fields is months
    v = float(r["value"])
    return int(round(v * 12)) if unit.startswith("year") else int(round(v))


def _dims(attrs: dict, mp: str) -> tuple[dict, str]:
    for key, src in (("item_dimensions", "item"), ("item_package_dimensions", "package")):
        rows = [r for r in attrs.get(key) or [] if isinstance(r, dict)]
        if rows:
            r = rows[0]
            d = {k: _measure(r.get(k), _TO_CM) for k in ("length", "width", "height")}
            if any(d.values()):
                return d, src
    return {}, "none"


def _weight(attrs: dict) -> tuple[float | None, str]:
    for key, src in (("item_weight", "item"), ("item_package_weight", "package")):
        rows = [r for r in attrs.get(key) or [] if isinstance(r, dict)]
        if rows and (g := _measure(rows[0], _TO_G)) is not None:
            return g, src
    return None, "none"


def parse_catalog_item(payload: dict, marketplace_id: str) -> dict[str, Any]:
    attrs = payload.get("attributes") or {}
    mp = marketplace_id
    summ = next((x for x in payload.get("summaries") or [] if x.get("marketplaceId") == mp),
                (payload.get("summaries") or [{}])[0])
    title = str(_first(attrs, "item_name", mp) or summ.get("itemName") or "").strip()
    bullets = [str(b).strip() for b in _vals(attrs, "bullet_point", mp) if str(b).strip()]
    desc = " ".join(str(x) for x in _vals(attrs, "product_description", mp)) or None
    dims, dims_src = _dims(attrs, mp)
    weight_g, weight_src = _weight(attrs)
    price = None
    for lp in attrs.get("list_price") or []:
        if isinstance(lp, dict) and (lp.get("value_with_tax") or lp.get("value")) is not None:
            price = float(lp.get("value_with_tax") or lp.get("value"))
            break
    imgs = []
    for grp in payload.get("images") or []:
        if grp.get("marketplaceId") not in (None, mp):
            continue
        best: dict[str, dict] = {}
        for im in grp.get("images") or []:  # one entry per variant, keep the largest rendition
            v = im.get("variant") or "MAIN"
            if v not in best or (im.get("width") or 0) > (best[v].get("width") or 0):
                best[v] = im
        order = sorted(best, key=lambda v: (v != "MAIN", v))
        imgs = [{"variant": v, "url": best[v].get("link"), "width": best[v].get("width")} for v in order]
        break
    ranks = []
    for grp in payload.get("salesRanks") or []:
        for r in (grp.get("classificationRanks") or []) + (grp.get("displayGroupRanks") or []):
            ranks.append({"category": r.get("title"), "rank": r.get("rank")})
    ranks.sort(key=lambda r: r["rank"] or 10**9)
    facts = {
        "brand": _first(attrs, "brand", mp) or summ.get("brand"),
        "product_type": ((payload.get("productTypes") or [{}])[0]).get("productType"),
        "item_type_keyword": _first(attrs, "item_type_keyword", mp),
        "materials": [str(x) for x in _vals(attrs, "material", mp)],
        "material_free": [str(x) for x in _vals(attrs, "material_type_free", mp)],
        "age_range_description": _first(attrs, "age_range_description", mp),
        "min_age_months": _age_months(attrs, "manufacturer_minimum_age", mp),
        "max_age_months": _age_months(attrs, "manufacturer_maximum_age", mp),
        "dimensions_cm": dims, "dimensions_source": dims_src,
        "weight_g": weight_g, "weight_source": weight_src,
        "care_instructions": _first(attrs, "care_instructions", mp),
        "cpsia_cautionary_statement": [str(x) for x in _vals(attrs, "cpsia_cautionary_statement", mp)],
        "safety_warning": _first(attrs, "safety_warning", mp),
        "special_feature": [str(x) for x in _vals(attrs, "special_feature", mp)],
        "number_of_items": _first(attrs, "number_of_items", mp),
        "gpsr_fields": sorted(k for k in attrs if k.startswith("gpsr_")),
        "list_price": price,
        "sales_ranks": ranks,
        "image_count": len(imgs),
        "attribute_keys": sorted(attrs),
    }
    pdp = {"title": title, "bullets": bullets, "description": desc, "backend_keywords": None,
           "brand": _first(attrs, "brand", mp) or summ.get("brand"),
           "a_plus_text": None,
           # Item Highlights: exposed as `title_differentiation` (present exactly on the listings ZonGuru
           # reports as "Item Highlights in use"; confirm with the Product Type Definitions API).
           "item_highlights": (str(_first(attrs, "title_differentiation", mp)).strip()
                               if _first(attrs, "title_differentiation", mp) else None),
           "raw_attributes": {k: attrs[k] for k in ("brand", "material", "item_weight", "item_dimensions",
                                                     "manufacturer_minimum_age", "age_range_description",
                                                     "care_instructions", "material_type_free", "color")
                              if k in attrs},
           "price_usd": price}
    return {"asin": payload.get("asin"), "pdp": pdp, "facts": facts, "images": imgs}


def facts_text(facts: dict) -> str:
    """Catalog facts rendered as short lines for prompts (never treated as quotable PDP text)."""
    lines = []
    for k in ("brand", "product_type", "materials", "material_free", "age_range_description", "min_age_months",
              "max_age_months", "dimensions_cm", "weight_g", "care_instructions", "cpsia_cautionary_statement",
              "special_feature", "number_of_items"):
        v = facts.get(k)
        if v not in (None, "", [], {}):
            lines.append(f"- {k}: {v}")
    return "\n".join(lines)


class CatalogClient:
    """Thin, rate-limit-aware wrapper. All methods are sync; call them via asyncio.to_thread."""

    def __init__(self, settings, marketplace_id: str | None = None, connection=None):
        from sp_api.base import Marketplaces
        if connection is None:
            if not settings.sp_api_ready:
                raise RuntimeError("an active tenant SP-API connection is required")
            refresh_token = settings.SP_API_REFRESH_TOKEN.get_secret_value()
            self.marketplace_id = marketplace_id or settings.MARKETPLACE_ID
            self.seller_id = settings.SP_API_SELLER_ID.get_secret_value()
            from app.sp_api_connections import MARKETPLACE_CONFIG
            code = next((k for k, (mid, _) in MARKETPLACE_CONFIG.items() if mid == self.marketplace_id), None)
        else:
            refresh_token, self.marketplace_id = connection.refresh_token, connection.marketplace_id
            self.seller_id, code = connection.seller_id, connection.marketplace_code
        if not code:
            raise ValueError(f"unsupported SP-API marketplace {self.marketplace_id}")
        self.credentials = dict(refresh_token=refresh_token, lwa_app_id=settings.SP_API_CLIENT_ID.get_secret_value(),
                                 lwa_client_secret=settings.SP_API_CLIENT_SECRET.get_secret_value())
        self.marketplace = getattr(Marketplaces, code)
        self.calls = 0
        self._last = 0.0

    def _throttle(self, min_gap: float = 0.55) -> None:  # getCatalogItem: 2 req/s
        wait = self._last + min_gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _catalog(self):
        from sp_api.api import CatalogItems, CatalogItemsVersion
        return CatalogItems(credentials=self.credentials, marketplace=self.marketplace,
                            version=CatalogItemsVersion.V_2022_04_01)

    def get_item(self, asin: str) -> dict:
        self._throttle()
        self.calls += 1
        p = self._catalog().get_catalog_item(asin, marketplaceIds=self.marketplace_id, includedData=INCLUDED).payload
        return parse_catalog_item(p, self.marketplace_id)

    def search(self, keywords: str, limit: int = 20) -> list[dict]:
        self._throttle()
        self.calls += 1
        p = self._catalog().search_catalog_items(keywords=keywords, marketplaceIds=self.marketplace_id,
                                                 includedData="summaries,salesRanks,productTypes",
                                                 pageSize=min(20, limit)).payload
        out = []
        for it in p.get("items", []):
            s = (it.get("summaries") or [{}])[0]
            ranks = [r.get("rank") for g in it.get("salesRanks") or []
                     for r in (g.get("classificationRanks") or []) if r.get("rank")]
            out.append({"asin": it.get("asin"), "brand": s.get("brand"), "title": s.get("itemName"),
                        "product_type": ((it.get("productTypes") or [{}])[0]).get("productType"),
                        "best_rank": min(ranks) if ranks else None})
        return out

    def offers(self, asins: list[str]) -> dict[str, dict]:
        """Buy-box / lowest landed price per ASIN. Needs the Pricing role; returns {} if not granted."""
        from sp_api.api import Products
        reqs = [{"uri": f"/products/pricing/v0/items/{a}/offers", "method": "GET",
                 "MarketplaceId": self.marketplace_id, "ItemCondition": "New", "CustomerType": "Consumer"}
                for a in asins[:20]]
        try:
            self._throttle(1.0)
            self.calls += 1
            p = Products(credentials=self.credentials, marketplace=self.marketplace).get_item_offers_batch(reqs).payload
        except Exception as e:  # missing role, throttling: the report says "price unavailable"
            log.warning("pricing unavailable: %s", str(e)[:200])
            return {}
        out = {}
        for r in (p or {}).get("responses", []):
            body = (r.get("body") or {}).get("payload") or {}
            asin = body.get("ASIN")
            summ = body.get("Summary") or {}
            bb = next((b for b in summ.get("BuyBoxPrices") or [] if b.get("condition") == "New"), None)
            low = next((x for x in summ.get("LowestPrices") or [] if x.get("condition") == "New"), None)
            price = ((bb or low or {}).get("LandedPrice") or {}).get("Amount")
            if asin:
                out[asin] = {"price": float(price) if price is not None else None,
                             "source": "buy_box" if bb else ("lowest" if low else None),
                             "offers": sum(int(n.get("OfferCount", 0)) for n in summ.get("NumberOfOffers") or [])}
        return out


def _brand_key(b: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (b or "").lower())


async def find_competitors(client: CatalogClient, keywords: str, target_asin: str, product_type: str | None,
                           n: int, own_brand: str | None = None) -> tuple[list[dict], list[dict]]:
    """Keyword search, minus the seller's own brand, same product type, best sales rank first.
    Returns (competitors, own_brand_hits); own-brand hits are reported separately (possible cannibalization)."""
    hits = await asyncio.to_thread(client.search, keywords, 20)
    hits = [h for h in hits if h["asin"] and h["asin"] != target_asin]
    ob = _brand_key(own_brand)
    own = [h for h in hits if ob and _brand_key(h.get("brand")) == ob]
    hits = [h for h in hits if h not in own]
    same = [h for h in hits if product_type and h["product_type"] == product_type]
    pool = same if len(same) >= max(2, n // 2) else hits  # fall back if the type filter is too strict
    pool.sort(key=lambda h: (h["best_rank"] is None, h["best_rank"] or 0))
    return pool[:n], own


def keywords_from_title(title: str) -> str:
    """Default competitor search phrase: the product-type words of the title."""
    t = re.split(r"[|,\-–(]", title)[0]
    words = [w for w in re.findall(r"[A-Za-z]+", t) if len(w) > 2][:4]
    return " ".join(words).lower() or title[:40]
