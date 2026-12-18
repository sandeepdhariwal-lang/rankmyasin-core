from app.crawlbase_serp import (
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
                {"asin": "B0DH4KZMP5", "is_sponsored": False},
                {"asin": "B0DH4HZN2Z", "is_sponsored": True},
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


import pytest
