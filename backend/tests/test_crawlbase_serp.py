import asyncio
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.crawlbase_serp import (
    CrawlbaseChallengeError,
    CrawlbaseError,
    build_amazon_search_url,
    parse_crawlbase_serp,
)


def test_marketplace_url_and_geo_are_explicit():
    url, country = build_amazon_search_url("wooden baby rattle", "UK", 2)
    assert url.startswith("https://www.amazon.co.uk/s?")
    assert "page=2" in url
    assert country == "GB"


def test_parse_crawlbase_amazon_serp_with_explicit_ad_labels():
    parsed = parse_crawlbase_serp({
        "cb_status": 200,
        "original_status": 200,
        "rid": "request-123",
        "body": {
            "products": [
                {"asin": "B0DH4KZMP5", "sponsoredAd": False},
                {"asin": "B0DH4HZN2Z", "sponsoredAd": True},
            ]
        },
    }, page_number=1, source_url="https://www.amazon.com/s?k=wooden")
    assert parsed.complete is True
    assert parsed.request_id == "request-123"
    assert parsed.results == [
        {"asin": "B0DH4KZMP5", "placement": "organic", "position": 1},
        {"asin": "B0DH4HZN2Z", "placement": "sponsored", "position": 2},
    ]


def test_parser_rejects_missing_ad_classification():
    with pytest.raises(CrawlbaseError, match="explicit organic/sponsored"):
        parse_crawlbase_serp({
            "products": [{"asin": "B0DH4KZMP5"}]
        }, page_number=1, source_url="https://www.amazon.com/s?k=wooden")


def test_parser_rejects_empty_results():
    with pytest.raises(CrawlbaseError, match="no SERP products"):
        parse_crawlbase_serp({"products": []}, page_number=1, source_url="https://www.amazon.com/s?k=wooden")


def test_parser_rejects_provider_or_origin_errors():
    with pytest.raises(CrawlbaseError, match="cb_status=503"):
        parse_crawlbase_serp({"cb_status": 503, "body": {"products": []}},
                             page_number=1, source_url="https://www.amazon.com/s?k=wooden")



def test_parser_accepts_amazon_canonical_redirect_with_valid_products():
    parsed = parse_crawlbase_serp({
        "cb_status": 200,
        "original_status": 302,
        "url": "https://www.amazon.com/s?k=wooden+teether",
        "body": {"products": [{"asin": "B0DH4KZMP5", "sponsored": False}]},
    }, page_number=1, source_url="https://www.amazon.com/s?k=wooden+teether")
    assert parsed.results == [
        {"asin": "B0DH4KZMP5", "placement": "organic", "position": 1}
    ]


def test_parser_rejects_amazon_challenge_redirect():
    with pytest.raises(CrawlbaseError, match="challenge or sign-in"):
        parse_crawlbase_serp({
            "cb_status": 200,
            "original_status": 302,
            "url": "https://www.amazon.com/errors/validateCaptcha",
            "body": {"products": []},
        }, page_number=1, source_url="https://www.amazon.com/s?k=wooden+teether")


def test_parser_rejects_redirect_outside_requested_marketplace():
    with pytest.raises(CrawlbaseError, match="outside the requested marketplace"):
        parse_crawlbase_serp({
            "cb_status": 200,
            "original_status": 302,
            "url": "https://www.example.com/signin",
            "body": {"products": [{"asin": "B0DH4KZMP5", "sponsored": False}]},
        }, page_number=1, source_url="https://www.amazon.com/s?k=wooden+teether")



@pytest.mark.parametrize("javascript,expected", [(False, None), (True, "true")])
def test_fetch_can_enable_javascript_rendering_without_exposing_token(javascript, expected):
    seen = {}

    def handler(request):
        seen.update(parse_qs(urlparse(str(request.url)).query))
        return httpx.Response(200, json={
            "cb_status": 200,
            "original_status": 200,
            "rid": "render-test",
            "body": {"products": [{"asin": "B0DH4KZMP5", "sponsored": False}]},
        })

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_crawlbase_serp_page(
                token="test-secret-token",
                keyword="wooden baby teether",
                marketplace="US",
                page_number=1,
                javascript=javascript,
                client=client,
            )

    from app.crawlbase_serp import fetch_crawlbase_serp_page
    page = asyncio.run(run())
    assert page.request_id == "render-test"
    assert seen["token"] == ["test-secret-token"]
    if expected is None:
        assert "javascript" not in seen
    else:
        assert seen["javascript"] == [expected]



def test_parser_marks_amazon_redirect_without_products_as_retryable_challenge():
    with pytest.raises(CrawlbaseChallengeError, match="JavaScript rendering may be required"):
        parse_crawlbase_serp({
            "cb_status": 200,
            "original_status": 302,
            "url": "https://www.amazon.com/s?k=wooden+teether",
            "body": {"products": []},
        }, page_number=1, source_url="https://www.amazon.com/s?k=wooden+teether")


def test_parser_marks_crawlbase_block_status_as_retryable_challenge():
    with pytest.raises(CrawlbaseChallengeError, match="cb_status=503"):
        parse_crawlbase_serp({
            "cb_status": 503,
            "original_status": 200,
            "body": {"products": []},
        }, page_number=1, source_url="https://www.amazon.com/s?k=wooden+teether")
