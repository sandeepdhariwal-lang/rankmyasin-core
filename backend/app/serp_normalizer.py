"""Provider-neutral normalization for organic and sponsored SERP observations.

This module does not acquire pages or write to the database. It accepts complete,
explicitly classified observations from an approved import/source and produces
reproducible placement-specific ranks for the requested ASINs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence


ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
PLACEMENTS = {"organic", "sponsored"}
MARKETPLACES = {"US", "UK", "DE", "AU"}


class SerpContractError(ValueError):
    """Raised when an observation cannot safely support a rank calculation."""


@dataclass(frozen=True)
class AsinRank:
    asin: str
    organic_rank: int | None
    sponsored_rank: int | None
    presence: str


@dataclass(frozen=True)
class NormalizedSerpSnapshot:
    keyword: str
    marketplace: str
    source: str
    captured_at: datetime
    pages_checked: tuple[int, ...]
    organic_depth: int
    sponsored_depth: int
    ranks: dict[str, AsinRank]
    organic_results: dict[str, int]
    sponsored_results: dict[str, int]


def _clean_asin(value: Any, *, field: str) -> str:
    if not isinstance(value, str):
        raise SerpContractError(f"invalid ASIN in {field}: value must be a string")
    asin = value.strip().upper()
    if not ASIN_RE.fullmatch(asin):
        raise SerpContractError(f"invalid ASIN in {field}: {value!r}")
    return asin


def normalize_serp_pages(
    *,
    keyword: str,
    marketplace: str,
    source: str,
    captured_at: datetime,
    pages: Sequence[Mapping[str, Any]],
    target_asins: Sequence[str],
    max_pages: int = 2,
) -> NormalizedSerpSnapshot:
    """Normalize complete sequential pages and calculate two independent ranks.

    Each page must be a mapping with page_number, complete and results. Each result
    must contain an ASIN, explicit placement (organic or sponsored), and a positive
    within-page position. Organic and sponsored ranks are counted independently:
    sponsored placements never consume organic positions, and organic placements
    never consume sponsored positions.

    Repeated ASINs are deduplicated separately within each placement; the earliest
    page/position occurrence wins. A target found only in sponsored placements has
    a null organic rank and a non-null sponsored rank.
    """
    if not isinstance(keyword, str) or not keyword.strip():
        raise SerpContractError("keyword must not be empty")
    if not isinstance(marketplace, str) or marketplace.upper() not in MARKETPLACES:
        raise SerpContractError(f"marketplace must be one of {sorted(MARKETPLACES)}")
    marketplace = marketplace.upper()
    if not isinstance(source, str) or not source.strip():
        raise SerpContractError("source must identify the authorized observation source")
    if not isinstance(captured_at, datetime) or captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise SerpContractError("captured_at must be timezone-aware")
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or max_pages < 1:
        raise SerpContractError("max_pages must be a positive integer")
    if not isinstance(pages, Sequence) or isinstance(pages, (str, bytes)) or not pages:
        raise SerpContractError("at least one complete page is required")
    if len(pages) > max_pages:
        raise SerpContractError(f"page count exceeds configured maximum of {max_pages}")
    if not isinstance(target_asins, Sequence) or isinstance(target_asins, (str, bytes)) or not target_asins:
        raise SerpContractError("at least one target ASIN is required")

    targets = [_clean_asin(value, field="target_asins") for value in target_asins]
    if len(set(targets)) != len(targets):
        raise SerpContractError("target_asins must be unique")

    normalized_pages: list[tuple[int, list[tuple[int, str, str]]]] = []
    seen_page_numbers: set[int] = set()
    expected_page_numbers = list(range(1, len(pages) + 1))

    for page in pages:
        if not isinstance(page, Mapping):
            raise SerpContractError("each page must be an object")
        page_number = page.get("page_number")
        if not isinstance(page_number, int) or isinstance(page_number, bool) or page_number < 1:
            raise SerpContractError("page_number must be a positive integer")
        if page_number in seen_page_numbers:
            raise SerpContractError(f"duplicate page_number: {page_number}")
        seen_page_numbers.add(page_number)
        if page.get("complete") is not True:
            raise SerpContractError(f"page {page_number} is not marked complete")
        results = page.get("results")
        if not isinstance(results, list):
            raise SerpContractError(f"page {page_number} results must be a list")

        positions: set[int] = set()
        normalized_results: list[tuple[int, str, str]] = []
        for index, result in enumerate(results):
            if not isinstance(result, Mapping):
                raise SerpContractError(f"page {page_number} result {index} must be an object")
            asin = _clean_asin(result.get("asin"), field=f"page {page_number} result {index}")
            placement = result.get("placement")
            if placement not in PLACEMENTS:
                raise SerpContractError(
                    f"page {page_number} result {index} needs an explicit placement: organic or sponsored"
                )
            position = result.get("position")
            if not isinstance(position, int) or isinstance(position, bool) or position < 1:
                raise SerpContractError(f"page {page_number} result {index} position must be a positive integer")
            if position in positions:
                raise SerpContractError(f"page {page_number} has duplicate position {position}")
            positions.add(position)
            normalized_results.append((position, placement, asin))
        normalized_results.sort(key=lambda item: item[0])
        normalized_pages.append((page_number, normalized_results))

    actual_page_numbers = [page_number for page_number, _ in normalized_pages]
    if actual_page_numbers != expected_page_numbers:
        raise SerpContractError(
            f"pages must be sequential from 1 without gaps; received {actual_page_numbers}"
        )
    if any(not rows for _, rows in normalized_pages[:-1]):
        raise SerpContractError("an empty page cannot be followed by another page")

    placement_results: dict[str, dict[str, int]] = {"organic": {}, "sponsored": {}}
    for placement in ("organic", "sponsored"):
        seen: set[str] = set()
        rank = 0
        for _, rows in normalized_pages:
            for _, result_placement, asin in rows:
                if result_placement != placement or asin in seen:
                    continue
                seen.add(asin)
                rank += 1
                placement_results[placement][asin] = rank

    organic_results = placement_results["organic"]
    sponsored_results = placement_results["sponsored"]
    ranks: dict[str, AsinRank] = {}
    for asin in targets:
        organic_rank = organic_results.get(asin)
        sponsored_rank = sponsored_results.get(asin)
        if organic_rank is not None:
            presence = "found_organic"
        elif sponsored_rank is not None:
            presence = "sponsored_only"
        else:
            presence = "not_found"
        ranks[asin] = AsinRank(
            asin=asin,
            organic_rank=organic_rank,
            sponsored_rank=sponsored_rank,
            presence=presence,
        )

    return NormalizedSerpSnapshot(
        keyword=keyword.strip(),
        marketplace=marketplace,
        source=source.strip(),
        captured_at=captured_at,
        pages_checked=tuple(actual_page_numbers),
        organic_depth=len(organic_results),
        sponsored_depth=len(sponsored_results),
        ranks=ranks,
        organic_results=organic_results,
        sponsored_results=sponsored_results,
    )
