# Phase 1 — Step 3A: SERP normalization contract

## Status

Provider-neutral normalization and deterministic rank calculation only. No page acquisition, live Amazon traffic, scheduled collection or database writes are enabled by this slice. The approved MVP remains manual/import-first until an authorized, reliable source is selected and validated.

## Input contract

`normalize_serp_pages(...)` accepts:

- `keyword`: non-empty search query.
- `marketplace`: `US`, `UK`, `DE` or `AU`.
- `source`: identifier for the authorized provider or import source.
- `captured_at`: timezone-aware observation timestamp.
- `target_asins`: unique 10-character ASINs to rank.
- `pages`: one or two complete, sequential pages. Each page carries `page_number`, `complete=true` and a list of results. Each result carries `asin`, explicit `placement` (`organic` or `sponsored`) and a positive within-page `position`.

Unknown or missing placement is rejected. It is never silently inferred as organic or sponsored.

## Rank semantics

- Organic rank is the one-based position among unique organic ASINs only. Sponsored slots do not increment it.
- Sponsored rank is the one-based position among unique sponsored ASINs only.
- The same ASIN may have both ranks.
- Repeated ASINs are deduplicated independently by placement; the earliest page/position occurrence wins.
- A target absent from all complete pages checked is `not_found`, with both ranks `null`, never rank zero.
- Results preserve source, capture timestamp, marketplace, keyword, pages checked, and observed organic/sponsored depths.

## Rejected observations

Reject invalid ASINs, invalid marketplace, duplicate target ASINs, duplicate pages, page gaps, incomplete pages, missing/unknown placement labels, duplicate slot positions, naive timestamps, and a non-terminal empty page. Rejection prevents incomplete or ambiguous data from becoming a rank claim.

## Next dependency

Select and validate an authorized SERP acquisition source before adding a live adapter or scheduled worker. Then add persistence with source/depth metadata and Redis idempotency; do not write synthetic fixtures as production observations.
