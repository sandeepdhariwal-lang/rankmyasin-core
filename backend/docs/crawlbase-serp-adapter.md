# Crawlbase SERP acquisition adapter

This adapter is a provider-specific acquisition boundary. It uses Crawlbase's
documented Crawling API with the `amazon-serp` scraper and returns the strict
page contract consumed by `app.serp_normalizer.normalize_serp_pages`.

## Current boundary

- Marketplace URL and geo are selected explicitly for US, UK, DE and AU.
- Maximum page number is 2, matching the current rank-tracker contract.
- ASIN and organic/sponsored classification must be present in provider output.
- Ad placement is never guessed from result order.
- Empty or partial/error responses are rejected; they must not become rank zero.
- The authenticated `/track/provider/collect` endpoint can acquire one or two pages
  sequentially and pass them through the provider-neutral normalizer and existing
  atomic persistence ledger.
- Provider batches and rank rows are stored as `authorized_provider`, distinct from
  `manual_import`, synthetic QA, and legacy-unverified observations.
- Collection is request-triggered only: no scheduler, automatic retries, parallel
  fan-out, or recurring collection is enabled. Each request is capped at two pages.
- Crawlbase tokens are supplied at runtime and are never logged.

## Before production activation

The account owner has stated that written Amazon authorization covers the
marketplaces and automated SERP collection. Retain that authorization with the
project's compliance records and confirm its scope includes the exact Crawlbase
collection method and any routing/rendering features enabled on the account.
Do not enable CAPTCHA challenge solving, security-control bypass, or other
evasion behavior unless expressly included in that authorization and approved
for this integration.

Crawlbase documents the endpoint and scraper names at:
https://crawlbase.com/docs/crawling-api
https://crawlbase.com/docs/scraper-api

The controlled ingestion endpoint is implemented, but production activation still
requires applying the provider-batch migration and completing a live, seller-authorized
smoke test. Do not enable recurring collection until request cost, scope and data
quality have been verified.
