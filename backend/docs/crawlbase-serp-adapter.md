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
- Amazon redirect responses are accepted only when Crawlbase itself reports success, the final URL remains on the requested marketplace host, the path is not a challenge/sign-in route, and usable SERP products are present.
- Optional JavaScript rendering is controlled by `CRAWLBASE_JAVASCRIPT` (`true`/`false`, default `false`). Crawlbase may charge additional credits for rendered requests; enable only after confirming the account has JavaScript rendering enabled and the expected credit cost.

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

The controlled ingestion endpoint and provider-batch migration are implemented. A live, seller-authorized smoke test is still required to validate Crawlbase's actual redirect envelope and output before rank history can be considered active. Do not enable recurring collection until request cost, scope and data
quality have been verified.


## Optional JavaScript-token fallback

Crawlbase distinguishes its Normal token from its JavaScript token. Browser rendering requires the
JavaScript token; passing `javascript=true` with the Normal token is not a substitute.

The provider endpoint supports an explicit, opt-in fallback:

- `CRAWLBASE_JAVASCRIPT_TOKEN`: the account's separate JavaScript token.
- `CRAWLBASE_JAVASCRIPT_FALLBACK=true`: enables one JavaScript-rendered retry only when the Normal-token response is classified as a challenge/redirect or blocked/empty response.

Both settings are off by default. The initial Normal-token request may itself be billable when Crawlbase returns `cb_status=200` with an Amazon redirect. The JavaScript retry consumes the JavaScript-token credit rate (currently documented by Crawlbase as 2 credits per request). Do not enable the fallback until the separate token is configured and its additional credit cost is accepted.

The adapter never records empty or challenge results. If the JavaScript attempt is still blocked or unusable, the collection fails and no rank snapshot is persisted.
