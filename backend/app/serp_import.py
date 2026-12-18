"""Validation boundary for manual/import-first SERP observations.

The importer normalizes a seller-provided result file. It does not fetch Amazon,
trust provider data automatically, persist raw listing content, or write to a DB.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from app.serp_normalizer import NormalizedSerpSnapshot, SerpContractError, normalize_serp_pages


@dataclass(frozen=True)
class ManualSerpImport:
    snapshot: NormalizedSerpSnapshot
    source_reference: str
    search_location: str
    language_code: str
    device: str
    import_checksum: str
    source_type: str = "manual_import"


def build_authorized_provider_serp_import(
    *,
    keyword: str,
    marketplace: str,
    target_asins: list[str],
    pages: list[Mapping[str, Any]],
    captured_at: datetime,
    request_ids: list[str | None],
) -> ManualSerpImport:
    """Build a provenance-stamped import from complete authorized-provider pages."""
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise SerpContractError("captured_at must be timezone-aware")
    if len(pages) not in (1, 2):
        raise SerpContractError("provider collection must contain one or two complete pages")
    if len(request_ids) != len(pages):
        raise SerpContractError("provider request metadata must match the collected pages")

    source_reference = "crawlbase:amazon-serp:" + ",".join(
        value for value in request_ids if isinstance(value, str) and value
    )
    if len(source_reference) > 500:
        source_reference = source_reference[:500]

    snapshot = normalize_serp_pages(
        keyword=keyword,
        marketplace=marketplace,
        source="authorized_provider",
        captured_at=captured_at,
        pages=pages,
        target_asins=target_asins,
        max_pages=2,
    )
    canonical = json.dumps({
        "source": "authorized_provider",
        "source_reference": source_reference,
        "captured_at": captured_at.isoformat(),
        "keyword": snapshot.keyword,
        "marketplace": snapshot.marketplace,
        "target_asins": sorted(snapshot.ranks),
        "pages": pages,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    checksum = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return ManualSerpImport(
        snapshot=snapshot,
        source_reference=source_reference,
        search_location=f"Amazon {snapshot.marketplace} marketplace",
        language_code={"US": "en_US", "UK": "en_GB", "DE": "de_DE", "AU": "en_AU"}[snapshot.marketplace],
        device="unknown",
        import_checksum=checksum,
        source_type="authorized_provider",
    )


def parse_manual_serp_import(payload: Mapping[str, Any]) -> ManualSerpImport:
    """Validate the version-1 manual import envelope and normalize its SERP pages.

    Required metadata is deliberately explicit. Values such as "unknown" may be
    supplied when the source does not expose a measurement condition; the importer
    does not invent location, language or device context.
    """
    if not isinstance(payload, Mapping):
        raise SerpContractError("import payload must be a JSON object")
    if payload.get("schema_version") != 1:
        raise SerpContractError("schema_version must be 1")
    if payload.get("source") != "manual_import":
        raise SerpContractError("source must be 'manual_import' for this importer")

    source_reference = payload.get("source_reference")
    if not isinstance(source_reference, str) or not source_reference.strip():
        raise SerpContractError("source_reference is required")
    if len(source_reference.strip()) > 500:
        raise SerpContractError("source_reference must be 500 characters or fewer")

    search_location = payload.get("search_location")
    language_code = payload.get("language_code")
    device = payload.get("device")
    if not isinstance(search_location, str) or not search_location.strip():
        raise SerpContractError("search_location is required; use 'unknown' if unavailable")
    if not isinstance(language_code, str) or not language_code.strip():
        raise SerpContractError("language_code is required; use 'unknown' if unavailable")
    if not isinstance(device, str) or device.lower() not in {"desktop", "mobile", "tablet", "unknown"}:
        raise SerpContractError("device must be desktop, mobile, tablet or unknown")

    captured_at_raw = payload.get("captured_at")
    if not isinstance(captured_at_raw, str) or not captured_at_raw.strip():
        raise SerpContractError("captured_at must be an ISO-8601 timestamp with timezone")
    try:
        captured_at = datetime.fromisoformat(captured_at_raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise SerpContractError("captured_at must be a valid ISO-8601 timestamp") from exc
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise SerpContractError("captured_at must include a timezone")

    snapshot = normalize_serp_pages(
        keyword=payload.get("keyword"),
        marketplace=payload.get("marketplace"),
        source="manual_import",
        captured_at=captured_at,
        pages=payload.get("pages"),
        target_asins=payload.get("target_asins"),
        max_pages=2,
    )

    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise SerpContractError("import payload must contain JSON-compatible values") from exc
    checksum = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return ManualSerpImport(
        snapshot=snapshot,
        source_reference=source_reference.strip(),
        search_location=search_location.strip(),
        language_code=language_code.strip(),
        device=device.lower(),
        import_checksum=checksum,
    )
