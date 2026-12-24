"""Ads search terms: week windows, report configs and row normalising (no network)."""
import gzip
import json
from datetime import date

import pytest

from app import ads_search_terms as st


def test_week_window_is_sunday_to_saturday():
    assert st.week_window(date(2026, 12, 13)) == (date(2026, 12, 13), date(2026, 12, 19))
    with pytest.raises(ValueError):
        st.week_window(date(2026, 12, 14))


def test_report_configs_are_read_only_reports():
    a, b = st.report_config("search_terms"), st.report_config("advertised_products")
    assert a["reportTypeId"] == "spSearchTerm" and "searchTerm" in a["columns"] and "adGroupId" in a["columns"]
    assert b["reportTypeId"] == "spAdvertisedProduct" and "advertisedAsin" in b["columns"]
    with pytest.raises(ValueError):
        st.report_config("bids")


def test_parse_and_normalise_rows():
    rows = [{"searchTerm": " Wooden Teether ", "campaignId": 1, "adGroupId": 2, "keyword": "wooden teether",
             "matchType": "EXACT", "impressions": "120", "clicks": 7, "cost": 5.234, "purchases7d": 1,
             "sales7d": 15.99, "unitsSoldClicks7d": 1},
            {"searchTerm": "", "clicks": 3}]
    raw = gzip.compress(json.dumps(rows).encode())
    recs = st.search_term_records(st.parse_report(raw))
    assert len(recs) == 1
    r = recs[0]
    assert r["search_term"] == "wooden teether" and r["ad_group_id"] == "2" and r["clicks"] == 7
    assert r["cost"] == 5.23 and r["impressions"] == 120
    prods = st.advertised_records([{"advertisedAsin": "b0dh4kzmp5", "adGroupId": "2", "clicks": 9},
                                   {"advertisedAsin": None}])
    assert prods == [{"advertised_asin": "B0DH4KZMP5", "advertised_sku": "", "campaign_id": "", "ad_group_id": "2",
                      "impressions": 0, "clicks": 9, "cost": 0.0, "purchases_7d": 0, "sales_7d": 0.0, "units_7d": 0}]
