# Phase 1 — Step 3A: SERP normalization contract

## Status

Provider-neutral organic + sponsored rank normalization and manual-import persistence. No page acquisition, live Amazon traffic or scheduled collection is enabled. The approved MVP remains manual/import-first until an authorized, reliable source is selected and validated.

## Input contract

`normalize_serp_pages(...)` accepts:

- `keyword`: non-empty search query.
- `marketplace`: `US`, `UK`, `DE` or `AU`.
- `source`: identifier for the authorized observation source or import.
- `captured_at`: timezone-aware observation timestamp.
- `target_asins`: unique 10-character ASINs to rank.
- `pages`: one or two complete, sequential pages. Each page carries `page_number`, `complete=true` and a list of results. Each result carries `asin`, explicit `placement` (`organic` or `sponsored`) and a positive within-page `position`.

Unknown or missing placement is rejected. It is never silently inferred as organic.

## Rank semantics

- Organic rank is the one-based position among unique organic ASINs only.
- Sponsored rank is the one-based position among unique sponsored ASINs only.
- The two rank sequences are calculated independently; an ASIN may appear in both.
- A target appearing only in sponsored placements has null organic rank and a non-null sponsored rank.
- Repeated organic ASINs are deduplicated; the earliest page/position occurrence wins.
- A target absent from all complete pages checked is `not_found`, with a null rank—not rank zero.
- Results preserve source, capture timestamp, marketplace, keyword, pages checked and observed organic depth.

## Rejected observations

Reject invalid ASINs, invalid marketplace, duplicate target ASINs, duplicate pages, page gaps, incomplete pages, missing/unknown placement labels, duplicate slot positions, naive timestamps, and a non-terminal empty page. Rejection prevents incomplete or ambiguous data from becoming a rank claim.

## Source authorization gate

Amazon's current Conditions of Use prohibit data-mining, robots or similar extraction tools to collect/reuse Amazon content without express written consent. Third-party SERP providers advertise Amazon result extraction, but provider-side legal coverage is not by itself evidence of Amazon authorization. Do not connect a live provider or schedule collection until the relevant written permission/contract and permitted downstream use have been reviewed.

## Next dependency

The manual adapter validates a documented result file and persists independent organic and sponsored ranks through an authenticated API. An import-batch ledger records provenance; a PostgreSQL unique index enforces one batch per case-insensitive keyword, marketplace and capture date; Redis serializes concurrent requests and caches successful batches. Live provider adapters and scheduled collection remain separate, gated implementations after source approval.
