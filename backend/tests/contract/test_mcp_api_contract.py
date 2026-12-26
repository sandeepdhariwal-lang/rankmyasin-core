from __future__ import annotations

import pytest

from app.mcp_api import MARKETPLACES, _marketplace


@pytest.mark.parametrize("code", ["US", "UK", "DE", "AU"])
def test_supported_marketplace_mapping(code: str) -> None:
    assert _marketplace(code) == MARKETPLACES[code]


def test_marketplace_code_is_case_insensitive() -> None:
    assert _marketplace("uk") == MARKETPLACES["UK"]


@pytest.mark.parametrize("code", ["", "CA", "FR", "US-CA"])
def test_unknown_marketplace_is_rejected(code: str) -> None:
    with pytest.raises(ValueError, match="marketplace must be one of"):
        _marketplace(code)
