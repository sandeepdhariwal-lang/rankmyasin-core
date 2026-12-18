from datetime import date

from app.serp_import import parse_manual_serp_import
from app.serp_persistence import _rank_payload, serp_import_redis_keys


def sample_import():
    return parse_manual_serp_import({
        "schema_version": 1,
        "source": "manual_import",
        "source_reference": "seller-export.json",
        "captured_at": "2026-12-18T10:00:00Z",
        "search_location": "United States",
        "language_code": "en_US",
        "device": "desktop",
        "keyword": "Wooden Baby Rattle",
        "marketplace": "US",
        "target_asins": ["B0DH4KZMP5", "B0DH4HZN2Z"],
        "pages": [{
            "page_number": 1,
            "complete": True,
            "results": [
                {"asin": "B0DH4KZMP5", "placement": "organic", "position": 1},
                {"asin": "B0DH4HZN2Z", "placement": "sponsored", "position": 2},
            ],
        }],
    })


def test_redis_dedup_keys_are_stable_and_case_insensitive_for_keyword():
    captured = date(2026, 12, 18)
    first = serp_import_redis_keys("Wooden Baby Rattle", "US", captured)
    second = serp_import_redis_keys("wooden baby rattle", "us", captured)
    assert first == second
    assert first[0].endswith(":lock")
    assert first[1].endswith(":done")


def test_redis_dedup_keys_separate_marketplace_and_capture_date():
    key = serp_import_redis_keys("wooden baby rattle", "US", date(2026, 12, 18))
    other_market = serp_import_redis_keys("wooden baby rattle", "UK", date(2026, 12, 18))
    other_day = serp_import_redis_keys("wooden baby rattle", "US", date(2026, 12, 19))
    assert key != other_market
    assert key != other_day


def test_rank_payload_keeps_both_missing_placements_as_null_not_zero():
    imported = sample_import()
    payload = _rank_payload(imported)
    assert payload["B0DH4KZMP5"] == {
        "organic_rank": 1, "sponsored_rank": None, "presence": "found_organic"
    }
    assert payload["B0DH4HZN2Z"] == {
        "organic_rank": None, "sponsored_rank": 1, "presence": "sponsored_only"
    }
    assert payload["B0DH4HZN2Z"]["organic_rank"] is None
    assert payload["B0DH4HZN2Z"]["sponsored_rank"] == 1


def test_checksum_changes_when_source_provenance_changes():
    original = sample_import()
    payload = {
        "schema_version": 1,
        "source": "manual_import",
        "source_reference": "different-file.json",
        "captured_at": "2026-12-18T10:00:00Z",
        "search_location": "United States",
        "language_code": "en_US",
        "device": "desktop",
        "keyword": "Wooden Baby Rattle",
        "marketplace": "US",
        "target_asins": ["B0DH4KZMP5", "B0DH4HZN2Z"],
        "pages": [{
            "page_number": 1,
            "complete": True,
            "results": [
                {"asin": "B0DH4KZMP5", "placement": "organic", "position": 1},
                {"asin": "B0DH4HZN2Z", "placement": "sponsored", "position": 2},
            ],
        }],
    }
    changed = parse_manual_serp_import(payload)
    assert original.import_checksum != changed.import_checksum
