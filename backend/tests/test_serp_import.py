from datetime import datetime, timezone

import pytest

from app.serp_import import build_authorized_provider_serp_import, parse_manual_serp_import
from app.serp_normalizer import SerpContractError


BASE_PAYLOAD = {
    "schema_version": 1,
    "source": "manual_import",
    "source_reference": "seller-export-2026-12-18.json",
    "captured_at": "2026-12-18T10:00:00Z",
    "search_location": "United States",
    "language_code": "en_US",
    "device": "desktop",
    "keyword": "wooden baby rattle",
    "marketplace": "US",
    "target_asins": ["B0DH4KZMP5", "B0DH4HZN2Z"],
    "pages": [
        {
            "page_number": 1,
            "complete": True,
            "results": [
                {"asin": "B0DH4HZN2Z", "placement": "sponsored", "position": 1},
                {"asin": "B0DH4KZMP5", "placement": "organic", "position": 2},
            ],
        }
    ],
}


def test_manual_import_preserves_measurement_context_and_dual_ranks():
    result = parse_manual_serp_import(BASE_PAYLOAD)
    assert result.source_reference == "seller-export-2026-12-18.json"
    assert result.search_location == "United States"
    assert result.language_code == "en_US"
    assert result.device == "desktop"
    assert result.snapshot.source == "manual_import"
    assert result.snapshot.captured_at == datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    assert result.snapshot.ranks["B0DH4KZMP5"].organic_rank == 1
    assert result.snapshot.ranks["B0DH4KZMP5"].sponsored_rank is None
    assert result.snapshot.ranks["B0DH4HZN2Z"].organic_rank is None
    assert result.snapshot.ranks["B0DH4HZN2Z"].sponsored_rank == 1
    assert result.snapshot.ranks["B0DH4HZN2Z"].presence == "sponsored_only"
    assert result.snapshot.organic_depth == 1
    assert result.snapshot.sponsored_depth == 1
    assert len(result.import_checksum) == 64


def test_checksum_is_stable_for_same_json_payload():
    first = parse_manual_serp_import(BASE_PAYLOAD)
    second = parse_manual_serp_import(BASE_PAYLOAD)
    assert first.import_checksum == second.import_checksum


@pytest.mark.parametrize("field", ["source_reference", "search_location", "language_code"])
def test_required_provenance_fields_cannot_be_blank(field):
    payload = {**BASE_PAYLOAD, field: " "}
    with pytest.raises(SerpContractError, match=f"{field} is required"):
        parse_manual_serp_import(payload)


def test_unknown_location_language_and_device_are_explicitly_allowed():
    payload = {
        **BASE_PAYLOAD,
        "search_location": "unknown",
        "language_code": "unknown",
        "device": "unknown",
    }
    result = parse_manual_serp_import(payload)
    assert result.search_location == "unknown"
    assert result.language_code == "unknown"
    assert result.device == "unknown"


def test_invalid_device_is_rejected():
    payload = {**BASE_PAYLOAD, "device": "headless"}
    with pytest.raises(SerpContractError, match="device must be"):
        parse_manual_serp_import(payload)


def test_non_manual_source_is_rejected_by_manual_importer():
    payload = {**BASE_PAYLOAD, "source": "provider_live"}
    with pytest.raises(SerpContractError, match="source must be 'manual_import'"):
        parse_manual_serp_import(payload)


def test_missing_timezone_is_rejected():
    payload = {**BASE_PAYLOAD, "captured_at": "2026-12-18T10:00:00"}
    with pytest.raises(SerpContractError, match="include a timezone"):
        parse_manual_serp_import(payload)


def test_bad_timestamp_is_rejected():
    payload = {**BASE_PAYLOAD, "captured_at": "not-a-date"}
    with pytest.raises(SerpContractError, match="valid ISO-8601"):
        parse_manual_serp_import(payload)


def test_long_source_reference_is_rejected():
    payload = {**BASE_PAYLOAD, "source_reference": "x" * 501}
    with pytest.raises(SerpContractError, match="500 characters"):
        parse_manual_serp_import(payload)


def test_wrong_schema_version_is_rejected():
    payload = {**BASE_PAYLOAD, "schema_version": 2}
    with pytest.raises(SerpContractError, match="schema_version must be 1"):
        parse_manual_serp_import(payload)


def test_authorized_provider_import_keeps_provider_provenance_and_independent_ranks():
    imported = build_authorized_provider_serp_import(
        keyword="wooden baby rattle",
        marketplace="US",
        target_asins=["B0DH4KZMP5", "B0DH4HZN2Z"],
        pages=[{
            "page_number": 1,
            "complete": True,
            "results": [
                {"asin": "B0DH4KZMP5", "placement": "organic", "position": 1},
                {"asin": "B0DH4HZN2Z", "placement": "sponsored", "position": 2},
            ],
        }],
        captured_at=datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc),
        request_ids=["crawlbase-rid-123"],
    )
    assert imported.source_type == "authorized_provider"
    assert imported.snapshot.source == "authorized_provider"
    assert imported.source_reference == "crawlbase:amazon-serp:crawlbase-rid-123"
    assert imported.snapshot.ranks["B0DH4KZMP5"].organic_rank == 1
    assert imported.snapshot.ranks["B0DH4HZN2Z"].sponsored_rank == 1
    assert imported.snapshot.ranks["B0DH4HZN2Z"].organic_rank is None
    assert len(imported.import_checksum) == 64
