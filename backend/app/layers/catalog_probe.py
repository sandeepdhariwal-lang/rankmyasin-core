"""Free-tier data probe: what the Catalog Items API (2022-04-01) returns for ANY ASIN.

Read-only. Nothing is stored. Used to decide whether the public (free) tier can be
built on official SP-API data instead of page fetching.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

INCLUDED = "attributes,summaries,images,salesRanks,dimensions,productTypes"
FREE_TIER_FIELDS = {  # catalog attribute -> what the free report uses it for
    "item_name": "title / 75-char check",
    "bullet_point": "bullets / COSMO + Rufus evidence",
    "product_description": "description",
    "item_dimensions": "Rufus size questions",
    "item_weight": "Rufus weight questions",
    "material": "material cross-check",
    "age_range_description": "age cross-check",
    "manufacturer_minimum_age": "age cross-check",
    "brand": "brand consistency",
    "list_price": "price position",
}


def _vals(attr: list[dict] | None) -> list[Any]:
    return [a.get("value", a) for a in (attr or []) if isinstance(a, dict)]


class CatalogProbe:
    def __init__(self, settings, connection):
        from sp_api.base import Marketplaces
        self.credentials = dict(refresh_token=connection.refresh_token,
                                lwa_app_id=settings.SP_API_CLIENT_ID.get_secret_value(),
                                lwa_client_secret=settings.SP_API_CLIENT_SECRET.get_secret_value())
        self.marketplace = getattr(Marketplaces, connection.marketplace_code)
        self.marketplace_id = connection.marketplace_id
        self.calls = 0

    def _api(self):
        from sp_api.api import CatalogItems, CatalogItemsVersion
        return CatalogItems(credentials=self.credentials, marketplace=self.marketplace,
                            version=CatalogItemsVersion.V_2022_04_01)

    def _item_sync(self, asin: str) -> dict:
        t0 = time.monotonic()
        self.calls += 1
        try:
            p = self._api().get_catalog_item(asin, marketplaceIds=self.marketplace_id, includedData=INCLUDED).payload
        except Exception as e:  # report, don't raise: one bad ASIN shouldn't sink the probe
            return {"asin": asin, "ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
        attrs = p.get("attributes") or {}
        title = (_vals(attrs.get("item_name")) or [None])[0]
        bullets = _vals(attrs.get("bullet_point"))
        imgs = [i for grp in (p.get("images") or []) for i in grp.get("images", [])]
        main_variants = {i.get("variant") for i in imgs}
        ranks = [{"title": r.get("title"), "rank": r.get("rank")}
                 for grp in (p.get("salesRanks") or [])
                 for r in (grp.get("classificationRanks") or []) + (grp.get("displayGroupRanks") or [])]
        return {
            "asin": asin, "ok": True, "latency_ms": int((time.monotonic() - t0) * 1000),
            "fields_present": {f: bool(attrs.get(f)) for f in FREE_TIER_FIELDS},
            "title": title, "title_len": len(title or ""),
            "bullet_count": len(bullets), "bullet_chars": sum(len(str(b)) for b in bullets),
            "has_description": bool(attrs.get("product_description")),
            "image_count": len(main_variants), "sales_ranks": ranks[:3],
            "product_type": ((p.get("productTypes") or [{}])[0]).get("productType"),
            "attribute_keys": sorted(attrs.keys()),
        }

    def _search_sync(self, keywords: str, limit: int) -> list[dict]:
        self.calls += 1
        p = self._api().search_catalog_items(keywords=keywords, marketplaceIds=self.marketplace_id,
                                             includedData="summaries,salesRanks", pageSize=limit).payload
        out = []
        for it in p.get("items", [])[:limit]:
            s = (it.get("summaries") or [{}])[0]
            out.append({"asin": it.get("asin"), "brand": s.get("brand"), "title": s.get("itemName")})
        return out

    async def run(self, asins: list[str], keywords: str | None, limit: int = 5) -> dict:
        t0 = time.monotonic()
        competitors = await asyncio.to_thread(self._search_sync, keywords, limit) if keywords else []
        targets = list(dict.fromkeys(asins + [c["asin"] for c in competitors if c.get("asin")]))
        items = []
        for a in targets:  # sequential: getCatalogItem is rate-limited (~2 req/s)
            items.append(await asyncio.to_thread(self._item_sync, a))
            await asyncio.sleep(0.55)
        ok = [i for i in items if i["ok"]]
        coverage = {f: round(sum(i["fields_present"][f] for i in ok) / len(ok), 2) for f in FREE_TIER_FIELDS} if ok else {}
        return {"marketplace_id": self.marketplace_id, "sp_api_get_calls": self.calls,
                "elapsed_s": round(time.monotonic() - t0, 1), "field_coverage": coverage,
                "free_tier_viable": bool(ok) and coverage.get("item_name", 0) >= 0.95 and coverage.get("bullet_point", 0) >= 0.9,
                "competitors_found": competitors, "items": items}
