"""Early rule checks against a local database, with a stand-in for Amazon. Removes the rows it made.

  python -m scripts.schema_smoke
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import text

from app import listing_push as lp, schema_cache
from app.config import get_settings
from app.db import fetch_one, make_engine

MP, PT = "ATVPDKIKX0DER", "SMOKE_TEETHER"
SHAPE = Path(__file__).resolve().parents[1] / "tests/contract/shapes/product_type_schema.json"


def _v(*values):
    return [{"value": v, "language_tag": "en_US", "marketplace_id": MP} for v in values]


LIVE = {"item_name": _v("Acme Wooden Teether"), "bullet_point": _v("Solid beechwood."), "size": _v("4 in"),
        "title_differentiation": _v("Beechwood"), "product_description": _v("A teether."), "brand": _v("Acme")}


class FakePusher:
    marketplace_id = MP

    async def find(self, asin: str) -> dict:
        if asin == "MISSING":
            raise LookupError(asin)
        return {"sku": asin, "product_type": PT, "attributes": LIVE, "current": lp.current_values(LIVE, MP)}


async def main() -> int:
    host = urlparse(get_settings().DATABASE_URL.get_secret_value()).hostname
    assert host in ("127.0.0.1", "localhost"), f"refusing to run against {host}"
    schema = json.loads(SHAPE.read_text())
    amazon = {"schema": schema, "calls": 0, "down": False}

    async def fake_definition(pusher, product_type, requirements="LISTING"):
        amazon["calls"] += 1
        if amazon["down"]:
            raise ConnectionError("Amazon is down")
        return {"meta": {"productTypeVersion": {"version": f"v{amazon['calls']}"}}, "schema": amazon["schema"]}

    schema_cache.product_type_definition = fake_definition
    engine, pusher, failures = make_engine(null_pool=True), FakePusher(), []

    def check(name: str, ok: bool) -> None:
        print(f"  {'OK  ' if ok else 'FAIL'} {name}")
        if not ok:
            failures.append(name)

    async def sql(q: str, **p):
        async with engine.begin() as conn:
            await conn.execute(text(q), p)

    async with engine.begin() as conn:
        t = (await fetch_one(conn, "SELECT tenant_id FROM public.tenants WHERE brand_name=:b",
                             b=get_settings().TENANT_BRAND))["tenant_id"]
    try:
        got, source = await schema_cache.get_schema(engine, t, pusher, PT)
        check("the first use fetches and stores the schema", source == "amazon" and got == schema)
        got, source = await schema_cache.get_schema(engine, t, pusher, PT)
        check("the next use reads the stored copy", source == "cache" and got == schema and amazon["calls"] == 1)
        r = await schema_cache.refresh_all(engine, t, pusher, ["ASIN1", "MISSING"])
        check("an unchanged schema adds no version, and one bad listing doesn't stop the check",
              [x["status"] for x in r["product_types"]] == ["unchanged"] and len(r["failed"]) == 1)

        amazon["schema"] = copy.deepcopy(schema)
        del amazon["schema"]["properties"]["size"]
        r = await schema_cache.refresh_all(engine, t, pusher, ["ASIN1"])
        x = r["product_types"][0]
        check("a removed attribute is reported with the listing it affects",
              x["changes"] == {"removed": ["size"]} and x["affected"][0]["asin"] == "ASIN1")
        rows = [v for v in await schema_cache.schema_history(engine, t) if v["product_type"] == PT]
        check("both versions are kept and one is current", [v["is_current"] for v in rows] == [True, False])
        LIVE.pop("size")
        await schema_cache.refresh_all(engine, t, pusher, ["ASIN1"])
        rows = [v for v in await schema_cache.schema_history(engine, t) if v["product_type"] == PT]
        check("a listing that was fixed drops off the change", rows[0]["affected"] == [])

        await sql("UPDATE public.product_type_schemas SET last_checked_at=now()-interval '30 days' "
                  "WHERE product_type=:p", p=PT)
        amazon["down"] = True
        _, source = await schema_cache.get_schema(engine, t, pusher, PT)
        check("with Amazon down the old copy is used and marked stale", source == "stale_cache")

        found = await pusher.find("ASIN1")
        draft = {"item_highlights": "Beechwood, Smoke Test Phrase"}
        patches = lp.build_patches(draft, found["current"], MP)
        early = await schema_cache.early_checks(engine, t, pusher, found, draft, patches)
        issue = {"code": "100473", "attributeNames": ["title_differentiation"],
                 "message": "The Item Highlight has following prohibited phrases [Smoke Test Phrase], which"}
        early = await schema_cache.record_preview(engine, t, pusher, early, [issue])
        check("a new rejection is recorded as missed", early["errors"] == 0
              and early["compared_with_amazon"]["missed"] == [{"attribute": "title_differentiation", "code": "100473"}])
        early = await schema_cache.early_checks(engine, t, pusher, found, draft, patches)
        check("the same phrase is caught the next time", [f["code"] for f in early["findings"]] == ["REJECTED_PHRASE"]
              and early["not_checked"] == [])

        early = await schema_cache.early_checks(engine, t, pusher, {**found, "product_type": "UNKNOWN"}, draft, patches)
        check("without a schema the phrase check still runs and says so",
              early["errors"] == 1 and early["not_checked"] == ["schema"])
    finally:
        await sql("DELETE FROM public.product_type_schemas WHERE product_type=:p", p=PT)
        await sql("DELETE FROM public.amazon_rejected_phrases WHERE phrase='smoke test phrase'")
        await engine.dispose()
    print("EARLY RULE CHECKS:", "PASS" if not failures else f"FAIL {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
