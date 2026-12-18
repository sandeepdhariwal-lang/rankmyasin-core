"""Tests for optional marketplace filtering in keyword-group queries."""
from __future__ import annotations

from app.rank_tracker_groups_api import _marketplace_filter


def test_marketplace_filter_omitted_when_not_selected() -> None:
    clause, params = _marketplace_filter(None)

    assert clause == ""
    assert params == {}


def test_marketplace_filter_bound_when_selected() -> None:
    clause, params = _marketplace_filter("US")

    assert clause == "AND g.marketplace = :marketplace"
    assert params == {"marketplace": "US"}
