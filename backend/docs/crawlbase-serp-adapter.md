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
- The adapter does not persist data. The rank normalizer, provenance ledger and
  database persistence remain separate.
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

This first change is acquisition-only. It does not schedule collection or write
provider observations into production history.
