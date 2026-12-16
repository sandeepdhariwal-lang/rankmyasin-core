"""SP-API contract tests: the parsers in layer1_ingest against the response shapes in
shapes/ (Amazon's field layout, made-up values), and the report client's handling of
report status, compression, throttling (429) and access errors (403). No network."""
import gzip
import json
import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

import pytest  # noqa: E402
from pydantic import SecretStr  # noqa: E402
from sp_api.base import SellingApiForbiddenException, SellingApiRequestThrottledException  # noqa: E402

from app.layers import layer1_ingest as ing  # noqa: E402

SHAPES = Path(__file__).parent / "shapes"
MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
MARKETPLACE = "ATVPDKIKX0DER"


def shape(name: str) -> dict:
    return json.loads((SHAPES / name).read_text())


def table_columns(table: str) -> dict[str, str]:
    """Column name -> SQL type, read from the CREATE TABLE in supabase/migrations."""
    for f in sorted(MIGRATIONS.glob("*.sql")):
        m = re.search(rf"CREATE TABLE (?:IF NOT EXISTS )?public\.{table} \((.*?)\n\);", f.read_text(), re.DOTALL | re.IGNORECASE)
        if m:
            cols = {}
            for line in m.group(1).splitlines():
                cm = re.match(r"\s+([a-z_]+) ([a-z]+(?:\(\d+,\d+\))?)", line)
                if cm and cm.group(1) not in ("unique", "primary", "constraint", "check"):
                    cols[cm.group(1)] = cm.group(2)
            return cols
    raise AssertionError(f"no CREATE TABLE for {table} in {MIGRATIONS}")


def assert_fits(row: dict, cols: dict[str, str], skip=("asin",)):
    """Every parsed key is a column, and each value fits that column's type."""
    for k, v in row.items():
        if k in skip:
            continue
        assert k in cols, f"parser produces {k!r}, which is not a column"
        if v is None:
            continue
        t = cols[k]
        if t == "integer":
            assert isinstance(v, int) and abs(v) < 2**31, f"{k}={v!r} is not an integer"
        elif t.startswith("numeric("):
            p, s = map(int, t[8:-1].split(","))
            assert abs(Decimal(str(v))) < Decimal(10) ** (p - s), f"{k}={v!r} overflows {t}"
        elif t == "date":
            date.fromisoformat(str(v)[:10])


# ---------------------------------------------------------------- Search Query Performance
def test_sqp_report_maps_every_field():
    rows = ing.parse_sqp_report(shape("sqp_report_asin_view.json"))
    assert len(rows) == 2
    first = rows[0]
    # the shape fills every field, so a None means the parser reads a field Amazon doesn't send
    missing = [k for k, v in first.items() if v is None]
    assert missing == [], f"parser found no value for {missing}"
    assert first["asin"] == "B0TESTASIN1" and first["week_start_date"] == "2026-11-29"
    assert first["search_query"] == "example wooden toy" and first["query_volume"] == 12345
    assert first["asin_clicks"] == 120 and first["total_clicks"] == 6000
    assert first["median_query_price"] == 11.49 and first["median_asin_price"] == 12.99


def test_sqp_rows_fit_the_table():
    cols = table_columns("sp_api_sqp_weekly")
    for row in ing.parse_sqp_report(shape("sqp_report_asin_view.json")):
        assert_fits(row, cols)
        for k in ("impression_share", "click_share", "cart_add_share", "purchase_share"):
            assert 0 <= row[k] <= 100, f"{k}={row[k]} is outside 0-100 (Amazon reports shares as percentages)"
        assert row["asin_clicks"] <= row["total_clicks"]
        assert row["asin_impressions"] <= row["total_impressions"]


def test_sqp_empty_report():
    assert ing.parse_sqp_report({"reportSpecification": {}, "dataByAsin": []}) == []
    assert ing.parse_sqp_report({}) == []


# ---------------------------------------------------------------- Sales and Traffic
def test_sales_traffic_maps_every_field():
    rows = ing.parse_sales_traffic(shape("sales_traffic_report_child.json"), date(2026, 11, 29))
    assert len(rows) == 1
    r = rows[0]
    assert [k for k, v in r.items() if v is None] == []
    assert r["asin"] == "B0TESTASIN1"  # child ASIN, not the parent
    assert (r["sessions"], r["mobile_sessions"], r["browser_sessions"], r["page_views"]) == (1200, 500, 700, 1550)
    assert r["units_ordered"] == 40 and r["ordered_product_sales"] == 519.6
    assert r["buy_box_pct"] == 98.5 and r["unit_session_pct"] == 3.33


def test_sales_traffic_rows_fit_the_table():
    cols = table_columns("sp_api_traffic_weekly")
    for row in ing.parse_sales_traffic(shape("sales_traffic_report_child.json"), date(2026, 11, 29)):
        assert_fits(row, cols)


def test_sales_traffic_parent_only_and_empty():
    doc = {"salesAndTrafficByAsin": [{"parentAsin": "B0TESTPARNT", "salesByAsin": {}, "trafficByAsin": {}}]}
    (r,) = ing.parse_sales_traffic(doc, date(2026, 11, 29))
    assert r["asin"] == "B0TESTPARNT" and r["sessions"] == 0 and r["ordered_product_sales"] is None
    assert ing.parse_sales_traffic({"salesAndTrafficByAsin": []}, date(2026, 11, 29)) == []


# ---------------------------------------------------------------- Listings Items
def test_listing_item_shape():
    p = ing.parse_listing_item(shape("listings_item.json"), MARKETPLACE)
    assert p["title"] == "Example Brand Wooden Toy for Toddlers"
    assert p["bullets"] == ["First made-up bullet.", "Second made-up bullet."]
    assert p["description"] == "Made-up description." and p["backend_keywords"] == "example keyword"
    assert p["item_highlights"] == "Toddler Edition"
    assert p["price_usd"] == 12.99  # purchasable_offer > our_price > schedule > value_with_tax
    assert p["raw_attributes"]["asin"] == "B0TESTASIN1" and p["raw_attributes"]["sku"] == "TEST-SKU-001"
    assert "manufacturer_minimum_age" in p["raw_attributes"]
    assert set(p) >= set(ing.HASH_FIELDS)


def test_listing_without_title_is_an_error():
    item = shape("listings_item.json")
    item["attributes"].pop("item_name")
    item["summaries"][0]["itemName"] = ""
    with pytest.raises(RuntimeError, match="no title"):
        ing.parse_listing_item(item, MARKETPLACE)


# ---------------------------------------------------------------- report client
def _client() -> ing.SPAPIClient:
    secret = SecretStr("test-only-not-a-real-value")
    return ing.SPAPIClient(SimpleNamespace(
        SP_API_REFRESH_TOKEN=secret, SP_API_CLIENT_ID=secret, SP_API_CLIENT_SECRET=secret,
        SP_API_SELLER_ID=SecretStr("A1TESTSELLER99"), MARKETPLACE_ID=MARKETPLACE))


class FakeReports:
    """Stands in for sp_api ReportsV2: a list of statuses, then a document."""

    def __init__(self, statuses, compression=None, create_error=None):
        self.statuses, self.compression, self.create_error = list(statuses), compression, create_error
        self.created = None

    def create_report(self, **body):
        if self.create_error:
            raise self.create_error
        self.created = body
        return SimpleNamespace(payload={"reportId": "R1"})

    def get_report(self, report_id):
        st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return SimpleNamespace(payload={"processingStatus": st, "reportDocumentId": "D1"})

    def get_report_document(self, doc_id, download=False):
        p = {"url": "https://example.invalid/doc"}
        if self.compression:
            p["compressionAlgorithm"] = self.compression
        return SimpleNamespace(payload=p)


@pytest.fixture
def no_sleep(monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)


def _serve(monkeypatch, body: bytes):
    monkeypatch.setattr(ing.httpx, "get", lambda url, timeout: SimpleNamespace(content=body))


def test_report_waits_then_downloads_gzip(monkeypatch, no_sleep):
    c = _client()
    fake = FakeReports(["IN_QUEUE", "IN_PROGRESS", "DONE"], compression="GZIP")
    monkeypatch.setattr(c, "_reports", lambda: fake)
    doc = json.dumps(shape("sqp_report_asin_view.json")).encode()
    _serve(monkeypatch, gzip.compress(doc))
    raw = c._run_report_sync(ing.REPORT_SQP, date(2026, 11, 29), date(2026, 12, 5), {"reportPeriod": "WEEK"})
    assert len(ing.parse_sqp_report(json.loads(raw))) == 2
    assert fake.created == {"reportType": ing.REPORT_SQP, "marketplaceIds": [MARKETPLACE],
                            "dataStartTime": "2026-11-29", "dataEndTime": "2026-12-05",
                            "reportOptions": {"reportPeriod": "WEEK"}}


@pytest.mark.parametrize("status", ["FATAL", "CANCELLED"])
def test_report_that_ends_badly_raises(monkeypatch, no_sleep, status):
    c = _client()
    monkeypatch.setattr(c, "_reports", lambda: FakeReports(["IN_PROGRESS", status]))
    with pytest.raises(RuntimeError, match=status):
        c._run_report_sync(ing.REPORT_SALES_TRAFFIC, date(2026, 11, 29), date(2026, 12, 5), None)


def test_report_that_never_finishes_times_out(monkeypatch, no_sleep):
    c = _client()
    monkeypatch.setattr(c, "_reports", lambda: FakeReports(["IN_PROGRESS"]))
    with pytest.raises(TimeoutError):
        c._run_report_sync(ing.REPORT_SALES_TRAFFIC, None, None, None, timeout_s=60)


def test_throttled_report_request_is_not_swallowed(monkeypatch, no_sleep):
    """A 429 must fail the run, not look like a week with no data."""
    c = _client()
    err = SellingApiRequestThrottledException([{"code": "QuotaExceeded", "message": "You exceeded your quota"}])
    monkeypatch.setattr(c, "_reports", lambda: FakeReports(["DONE"], create_error=err))
    with pytest.raises(SellingApiRequestThrottledException):
        c._run_report_sync(ing.REPORT_SQP, date(2026, 11, 29), date(2026, 12, 5), None)


def test_forbidden_listing_is_not_swallowed(monkeypatch):
    c = _client()

    def denied(asin):
        raise SellingApiForbiddenException([{"code": "Unauthorized", "message": "Access to requested resource is denied."}], None)

    monkeypatch.setattr(c, "_listing_sync", denied)
    import asyncio
    with pytest.raises(SellingApiForbiddenException):
        asyncio.run(c.listing("B0TESTASIN1"))


def test_missing_listing_error_hides_the_seller_id(monkeypatch):
    c = _client()

    class FakeListings:
        def __init__(self, **kw):
            pass

        def search_listings_items(self, *a, **kw):
            return SimpleNamespace(payload={"numberOfResults": 0, "items": []})

    import sp_api.api
    monkeypatch.setattr(sp_api.api, "ListingsItems", FakeListings)
    with pytest.raises(LookupError) as e:
        c._listing_sync("B0TESTASIN1")
    assert "A1TESTSELLER99" not in str(e.value) and "A1TE" in str(e.value)


def test_listing_prefers_a_buyable_sku(monkeypatch):
    c = _client()
    item = shape("listings_item.json")
    inactive = json.loads(json.dumps(item))
    inactive["sku"], inactive["summaries"][0]["status"] = "TEST-SKU-OLD", []

    class FakeListings:
        def __init__(self, **kw):
            pass

        def search_listings_items(self, *a, **kw):
            return SimpleNamespace(payload={"items": [inactive, item]})

    import sp_api.api
    monkeypatch.setattr(sp_api.api, "ListingsItems", FakeListings)
    assert c._listing_sync("B0TESTASIN1")["sku"] == "TEST-SKU-001"


def test_sqp_asin_batches_stay_within_200_characters(monkeypatch):
    c = _client()
    asins = [f"B0TEST{i:04d}" for i in range(40)]  # 40 x 10 chars, about 440 characters joined
    seen = []

    async def fake_run_report(report_type, start, end, options):
        seen.append(options["asin"])
        return json.dumps({"dataByAsin": []}).encode()

    monkeypatch.setattr(c, "run_report", fake_run_report)
    import asyncio
    assert asyncio.run(c.sqp_week(asins, (date(2026, 11, 29), date(2026, 12, 5)))) == []
    assert all(len(b) <= 200 for b in seen) and len(seen) >= 3
    assert " ".join(seen).split() == asins  # every ASIN asked for exactly once, in order
