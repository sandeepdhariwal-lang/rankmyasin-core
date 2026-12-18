from datetime import datetime, timezone

import pytest

from app.serp_normalizer import SerpContractError, normalize_serp_pages


CAPTURED_AT = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
TARGET = "B0DH4KZMP5"
OTHER = "B0DH4HZN2Z"
THIRD = "B0DH4K3G2B"


def page(number, results):
    return {"page_number": number, "complete": True, "results": results}


def item(asin, placement, position):
    return {"asin": asin, "placement": placement, "position": position}


def normalize(pages, targets=(TARGET,)):
    return normalize_serp_pages(
        keyword="wooden baby rattle",
        marketplace="US",
        source="authorized_test_import",
        captured_at=CAPTURED_AT,
        pages=pages,
        target_asins=targets,
    )


def test_organic_and_sponsored_ranks_are_calculated_independently():
    snapshot = normalize([
        page(1, [
            item(OTHER, "sponsored", 1),
            item(THIRD, "organic", 2),
            item(TARGET, "sponsored", 3),
            item(TARGET, "organic", 4),
        ])
    ])
    rank = snapshot.ranks[TARGET]
    assert rank.organic_rank == 2
    assert rank.sponsored_rank == 2
    assert rank.presence == "found_organic"
    assert snapshot.organic_depth == 2
    assert snapshot.sponsored_depth == 2
    assert snapshot.organic_results == {THIRD: 1, TARGET: 2}
    assert snapshot.sponsored_results == {OTHER: 1, TARGET: 2}


def test_sponsored_only_target_has_sponsored_rank_but_no_organic_rank():
    snapshot = normalize([page(1, [
        item(OTHER, "organic", 1),
        item(TARGET, "sponsored", 2),
    ])])
    rank = snapshot.ranks[TARGET]
    assert rank.organic_rank is None
    assert rank.sponsored_rank == 1
    assert rank.presence == "sponsored_only"
    assert snapshot.organic_depth == 1
    assert snapshot.sponsored_depth == 1


def test_missing_target_is_not_found_in_either_placement():
    snapshot = normalize([page(1, [item(OTHER, "organic", 1)])])
    rank = snapshot.ranks[TARGET]
    assert rank.organic_rank is None
    assert rank.sponsored_rank is None
    assert rank.presence == "not_found"


def test_duplicates_keep_earliest_occurrence_per_placement():
    snapshot = normalize([
        page(1, [item(TARGET, "organic", 1), item(OTHER, "organic", 2)]),
        page(2, [item(TARGET, "organic", 1), item(TARGET, "sponsored", 2)]),
    ])
    assert snapshot.ranks[TARGET].organic_rank == 1
    assert snapshot.ranks[TARGET].sponsored_rank == 1
    assert snapshot.organic_depth == 2
    assert snapshot.sponsored_depth == 1


def test_page_two_rank_continues_independently_for_both_placements():
    snapshot = normalize([
        page(1, [
            item(OTHER, "organic", 1),
            item(THIRD, "sponsored", 2),
        ]),
        page(2, [
            item("B0DH4LSX6C", "organic", 1),
            item(TARGET, "sponsored", 2),
        ]),
    ])
    assert snapshot.ranks[TARGET].organic_rank is None
    assert snapshot.ranks[TARGET].sponsored_rank == 2
    assert snapshot.pages_checked == (1, 2)


def test_missing_sponsored_label_is_rejected_not_guessed_as_organic():
    with pytest.raises(SerpContractError, match="explicit placement"):
        normalize([page(1, [{"asin": TARGET, "position": 1}])])


@pytest.mark.parametrize("asin", ["", "B0DH4KZMP", "NOT-AN-ASIN", None])
def test_invalid_asin_is_rejected(asin):
    with pytest.raises(SerpContractError, match="invalid ASIN"):
        normalize([page(1, [item(asin, "organic", 1)])])


def test_missing_page_is_rejected():
    with pytest.raises(SerpContractError, match="sequential"):
        normalize([page(1, []), page(3, [item(TARGET, "organic", 1)])])


def test_repeated_page_is_rejected():
    with pytest.raises(SerpContractError, match="duplicate page_number"):
        normalize([page(1, []), page(1, [item(TARGET, "organic", 1)])])


def test_incomplete_page_is_rejected():
    incomplete = {"page_number": 1, "complete": False, "results": [item(TARGET, "organic", 1)]}
    with pytest.raises(SerpContractError, match="not marked complete"):
        normalize([incomplete])


def test_empty_checked_page_returns_not_found_with_null_ranks():
    snapshot = normalize([page(1, [])])
    rank = snapshot.ranks[TARGET]
    assert rank.presence == "not_found"
    assert rank.organic_rank is None
    assert rank.sponsored_rank is None
    assert snapshot.organic_depth == 0
    assert snapshot.sponsored_depth == 0
    assert snapshot.pages_checked == (1,)


def test_empty_page_cannot_be_followed_by_nonempty_page():
    with pytest.raises(SerpContractError, match="empty page"):
        normalize([page(1, []), page(2, [item(TARGET, "organic", 1)])])


def test_target_beyond_checked_depth_is_not_found_not_zero():
    snapshot = normalize([
        page(1, [item(OTHER, "organic", 1), item(THIRD, "organic", 2)]),
        page(2, [item("B0DH4LSX6C", "organic", 1)]),
    ])
    rank = snapshot.ranks[TARGET]
    assert rank.presence == "not_found"
    assert rank.organic_rank is None
    assert rank.sponsored_rank is None


def test_capture_requires_timezone_aware_timestamp():
    with pytest.raises(SerpContractError, match="timezone-aware"):
        normalize_serp_pages(
            keyword="wooden baby rattle",
            marketplace="US",
            source="authorized_test_import",
            captured_at=datetime(2026, 12, 18, 10, 0),
            pages=[page(1, [])],
            target_asins=[TARGET],
        )


def test_page_position_must_be_unique():
    with pytest.raises(SerpContractError, match="duplicate position"):
        normalize([page(1, [item(TARGET, "organic", 1), item(OTHER, "sponsored", 1)])])


def test_snapshot_preserves_source_and_measurement_context():
    snapshot = normalize([page(1, [item(TARGET, "organic", 1)])])
    assert snapshot.keyword == "wooden baby rattle"
    assert snapshot.marketplace == "US"
    assert snapshot.source == "authorized_test_import"
    assert snapshot.captured_at == CAPTURED_AT
    assert snapshot.pages_checked == (1,)


def test_snapshot_exposes_all_unique_results_for_both_placements():
    snapshot = normalize([
        page(1, [
            item(OTHER, "organic", 1),
            item(TARGET, "sponsored", 2),
            item(THIRD, "organic", 3),
        ]),
        page(2, [
            item(OTHER, "organic", 1),
            item("B0DH4LSX6C", "sponsored", 2),
        ]),
    ])
    assert snapshot.organic_results == {OTHER: 1, THIRD: 2}
    assert snapshot.sponsored_results == {TARGET: 1, "B0DH4LSX6C": 2}
