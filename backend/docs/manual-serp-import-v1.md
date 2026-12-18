# Manual SERP Import — Version 1

## Purpose

This is the approved import-first entry point for separate organic- and sponsored-rank observations. It validates an externally supplied search-result export without making any Amazon requests and without writing to a database.

Only import data you are entitled to collect and use. The input should contain ASINs, explicit placement type and within-page position, not copied titles, images, prices, reviews or other unnecessary Amazon content.

## Required fields

| Field | Meaning |
|---|---|
| `schema_version` | Must be `1`. |
| `source` | Must be `manual_import`. |
| `source_reference` | File name, export ID or documented source reference. |
| `captured_at` | ISO-8601 timestamp with timezone. |
| `search_location` | Country/market location; use `unknown` if unavailable. |
| `language_code` | Language/locale; use `unknown` if unavailable. |
| `device` | `desktop`, `mobile`, `tablet` or `unknown`. |
| `keyword` | Search query. |
| `marketplace` | `US`, `UK`, `DE` or `AU`. |
| `target_asins` | The unique primary/competitor ASINs whose positions are being tracked. |
| `pages` | One or two complete, sequential pages. |

Every page must declare `page_number`, `complete: true` and `results`. Every result must declare an ASIN, an explicit `placement` (`organic` or `sponsored`) and a positive within-page `position`. Sponsored entries are validated but excluded from organic rank.

## Example shape

The positions below are illustrative only; they are not an observation or historical rank record.

```json
{
  "schema_version": 1,
  "source": "manual_import",
  "source_reference": "seller-export-2026-12-18.json",
  "captured_at": "2026-12-18T10:00:00Z",
  "search_location": "United States",
  "language_code": "en_US",
  "device": "desktop",
  "keyword": "wooden baby rattle",
  "marketplace": "US",
  "target_asins": ["B0DH4KZMP5", "B0DH4HZN2Z"],
  "pages": [
    {
      "page_number": 1,
      "complete": true,
      "results": [
        {"asin": "B0DH4HZN2Z", "placement": "sponsored", "position": 1},
        {"asin": "B0DH4KZMP5", "placement": "organic", "position": 2}
      ]
    }
  ]
}
```

## Validate locally without writing

From the repository's `backend` directory:

```bash
python -m scripts.validate_serp_import --input /path/to/serp-import.json
```

The command prints normalized organic and sponsored ranks, provenance metadata and a SHA-256 checksum. It does not persist data.

## Persist one daily observation

The authenticated API accepts an envelope containing the tracked account email and the import object:

```json
{
  "email": "your-tracker-email@example.com",
  "import": {
    "schema_version": 1,
    "source": "manual_import",
    "source_reference": "seller-export-2026-12-18.json",
    "captured_at": "2026-12-18T10:00:00Z",
    "search_location": "United States",
    "language_code": "en_US",
    "device": "desktop",
    "keyword": "wooden baby rattle",
    "marketplace": "US",
    "target_asins": ["B0DH4KZMP5"],
    "pages": [
      {
        "page_number": 1,
        "complete": true,
        "results": [
          {"asin": "B0DH4KZMP5", "placement": "organic", "position": 2}
        ]
      }
    ]
  }
}
```

Send it to `POST /track/import` with `Authorization: Bearer $API_TOKEN` and `Content-Type: application/json`.

- Each target ASIN and the keyword must already be tracked by the supplied email.
- The internal beta currently allows at most five target ASINs in one import.
- A successful new batch returns HTTP 201 and writes one snapshot per target ASIN, including both rank fields when observed.
- Replaying the exact same import returns HTTP 200 with `duplicate: true`.
- A different import for the same keyword, marketplace and capture date returns HTTP 409.
- PostgreSQL enforces the permanent daily uniqueness rule. Redis serializes concurrent imports and caches the completed batch marker.
- Each tracked ASIN gets one snapshot row. Organic-only and sponsored-only appearances preserve the relevant rank; an ASIN absent from both placements is stored with both ranks null and `not_found` presence.
- Imported snapshots are labelled `manual_import`. Synthetic QA and legacy unverified rows are retained but excluded from tracker history.
- Daily `paying_twice` classification requires both organic and sponsored ranks to be within the top five for at least three consecutive observation days.

## Important semantics

- Organic rank is counted among unique organic ASINs only; sponsored entries never increment it.
- Sponsored rank is counted independently among unique sponsored ASINs only; organic entries never increment it.
- An ASIN may have both ranks when it appears in both placements.
- An ASIN found only in sponsored placements has a null organic rank, a non-null sponsored rank, and presence `sponsored_only`.
- An ASIN absent from both placements is `not_found` with both ranks null.
- A missing ASIN within the checked complete pages is `not_found`, with both ranks null—not zero.
- Repeated organic ASINs count at their earliest page/position.
- Incomplete pages, page gaps, ambiguous placements, invalid ASINs and missing collection context are rejected.
- The checksum is for idempotency and audit references; it is not proof that the source is authorized.
