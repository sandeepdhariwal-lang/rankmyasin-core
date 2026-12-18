"""Crawlbase acquisition adapter for authorized Amazon SERP collection.

This module only acquires and validates provider output. It does not persist data;
the existing provider-neutral SERP normalizer and persistence layer remain the
authority for rank calculation and production history.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlencode

import httpx

from app.serp_normalizer import SerpContractError


CRAWLBASE_ENDPOINT = "https://api.crawlbase.com/"
MARKETPLACE_HOSTS = {
    "US": ("www.amazon.com", "US"),
    "UK": ("www.amazon.co.uk", "GB"),
    "DE": ("www.amazon.de", "DE"),
    "AU": ("www.amazon.com.au", "AU"),
}
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
ASIN_IN_URL_RE = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})", re.I)


class CrawlbaseError(RuntimeError):
    """Provider request failed or returned an unusable response."""


@dataclass(frozen=True)
class CrawlbasePage:
    page_number: int
    complete: bool
    results: list[dict[str, Any]]
    request_id: str | None
    source_url: str


def _body_object(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise CrawlbaseError("Crawlbase response must be a JSON object")
    body = payload.get("body", payload)
    if isinstance(body, str):
        import json
        try:
            body = json.loads(body)
        except ValueError as exc:
            raise CrawlbaseError("Crawlbase scraper body is not valid JSON") from exc
    if not isinstance(body, Mapping):
        raise CrawlbaseError("Crawlbase scraper body must contain a JSON object")
    return body


def _asin(product: Mapping[str, Any]) -> str:
    value = product.get("asin") or product.get("ASIN")
    if not value:
        url = product.get("url") or product.get("link") or product.get("product_url")
        if isinstance(url, str):
            match = ASIN_IN_URL_RE.search(url)
            value = match.group(1) if match else None
    if not isinstance(value, str) or not ASIN_RE.fullmatch(value.strip().upper()):
        raise CrawlbaseError("Amazon SERP product is missing a valid ASIN")
    return value.strip().upper()


def _placement(product: Mapping[str, Any]) -> str:
    # Never infer ad status from visual order or other weak signals.
    raw = product.get("placement")
    if isinstance(raw, str) and raw.lower() in {"organic", "sponsored"}:
        return raw.lower()
    for key in ("sponsoredAd", "sponsored", "is_sponsored", "isSponsored"):
        if isinstance(product.get(key), bool):
            return "sponsored" if product[key] else "organic"
    raise CrawlbaseError("SERP product lacks an explicit organic/sponsored classification")


def parse_crawlbase_serp(payload: Any, *, page_number: int, source_url: str) -> CrawlbasePage:
    """Convert Crawlbase amazon-serp JSON into the normalizer's strict page contract."""
    envelope = payload
    if isinstance(envelope, Mapping):
        cb_status = envelope.get("cb_status")
        original_status = envelope.get("original_status")
        if cb_status is not None and int(cb_status) != 200:
            raise CrawlbaseError(f"Crawlbase cb_status={cb_status}")
        if original_status is not None and int(original_status) != 200:
            raise CrawlbaseError(f"Amazon response status={original_status}")
    body = _body_object(payload)
    products = body.get("products")
    if not isinstance(products, list):
        raise CrawlbaseError("Crawlbase amazon-serp response has no products array")
    results: list[dict[str, Any]] = []
    for index, product in enumerate(products, start=1):
        if not isinstance(product, Mapping):
            raise CrawlbaseError(f"SERP product {index} is not an object")
        results.append({
            "asin": _asin(product),
            "placement": _placement(product),
            "position": index,
        })
    if not results:
        raise CrawlbaseError("Crawlbase returned no SERP products; refusing to record an empty snapshot")
    return CrawlbasePage(
        page_number=page_number,
        complete=True,
        results=results,
        request_id=str(envelope.get("rid")) if isinstance(envelope, Mapping) and envelope.get("rid") else None,
        source_url=source_url,
    )


def build_amazon_search_url(keyword: str, marketplace: str, page_number: int) -> tuple[str, str]:
    """Build a marketplace-local search URL and Crawlbase country code."""
    market = marketplace.upper()
    if market not in MARKETPLACE_HOSTS:
        raise SerpContractError(f"unsupported marketplace: {marketplace}")
    if not isinstance(keyword, str) or not keyword.strip():
        raise SerpContractError("keyword must not be empty")
    if page_number not in (1, 2):
        raise SerpContractError("only pages 1 and 2 are supported")
    host, country = MARKETPLACE_HOSTS[market]
    return f"https://{host}/s?{urlencode({'k': keyword.strip(), 'page': page_number})}", country


async def fetch_crawlbase_serp_page(
    *,
    token: str,
    keyword: str,
    marketplace: str,
    page_number: int,
    timeout_seconds: float = 90.0,
    client: httpx.AsyncClient | None = None,
) -> CrawlbasePage:
    """Fetch one page using Crawlbase's documented amazon-serp scraper.

    No token is logged or included in raised exception text. Retries are left to
    the caller so rate limits and billing remain explicit.
    """
    if not token or not token.strip():
        raise CrawlbaseError("CRAWLBASE_TOKEN is not configured")
    target_url, country = build_amazon_search_url(keyword, marketplace, page_number)
    params = {
        "token": token.strip(),
        "url": target_url,
        "scraper": "amazon-serp",
        "country": country,
        "format": "json",
    }
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_seconds)
    try:
        response = await http.get(CRAWLBASE_ENDPOINT, params=params)
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise CrawlbaseError("Crawlbase returned non-JSON output") from exc
        return parse_crawlbase_serp(payload, page_number=page_number, source_url=target_url)
    except httpx.HTTPStatusError as exc:
        raise CrawlbaseError(f"Crawlbase HTTP status {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise CrawlbaseError(f"Crawlbase network request failed: {type(exc).__name__}") from exc
    finally:
        if owns_client:
            await http.aclose()
