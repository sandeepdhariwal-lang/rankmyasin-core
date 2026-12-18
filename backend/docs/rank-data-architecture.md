# Rank data architecture decision

**Status:** Accepted  
**Decision date:** 2026-12-18  
**Scope:** RankMyASIN keyword tracking, SERP snapshots, import history and future authorized acquisition.

## Decision

**Supabase Postgres, accessed through the Railway-hosted RankMyASIN Core API, is the sole system of record for rank-tracking data.**

| Component | Responsibility |
|---|---|
| Supabase Postgres | Canonical storage for tracked accounts, ASINs, keywords, import batches, provenance and rank snapshots |
| Railway Core API | Authenticated application boundary, validation, tracker operations and atomic snapshot persistence |
| Railway Redis | Ephemeral coordination only: import locks and short-lived idempotency markers; never the source of truth |
| Cloudflare Worker at `rank.rankmyasin.com` | Presentation layer and, after the secure cutover, a stateless API façade to Core |
| Cloudflare D1 `rankmyasin-rank-db` | Legacy store to be frozen and retired only after reconciliation and a verified cutover |

There will be **no dual writes** and no new rank-history feature will be built on D1.

## Evidence at decision time

The deployed Cloudflare Worker currently binds D1 as `DB` and its source performs tracker and snapshot reads/writes directly against D1. It is therefore not yet a stateless façade.

The production D1 database currently contains:
- 1 tracked-keyword row and 1 keyword-group row;
- 1 legacy rank-check row;
- 0 keyword snapshots and 0 snapshot-result rows.

The Supabase Core project already contains the tracker model (`tracker_users`, `tracked_asins`, `tracked_keywords`) and the Step 3B import ledger (`serp_import_batches`) plus `public_serp_snapshots`. At the time of this decision, the ledger has 0 imported batches. The 70 pre-existing snapshot rows are labelled `synthetic_qa` and are not real rank observations.

Counts are an inventory snapshot, not proof that records across the two stores represent the same user or observation. No automatic copy or deletion is authorized by this decision.

## Required security boundary

The current Worker source handles browser API routes directly and has no application-level user authentication in those handlers. A Cloudflare Access application is already configured for `rank.rankmyasin.com` with a single-email allow policy; this is the current internal-beta front-door gate. The Worker must still validate the Access JWT and derive the account identity from the verified assertion before forwarding any request. The Core API's bearer token is a server credential and must never be exposed to browser JavaScript.

Before the Worker proxies user data or writes to Core:
1. Put an authenticated user boundary in front of the application (Cloudflare Access for a restricted internal beta, or proper product authentication for multi-user access).
2. Keep the Core bearer token in a Worker secret and only use it server-side.
3. Do not treat an email supplied in a request body as proof of identity. The present Core email selector is an internal-beta account selector, not general-user authentication.
4. Enforce tenant/user ownership on every Core operation. The Worker must not be able to select another account merely by changing an email field.
5. Restrict CORS and validate request origin where relevant; CORS alone is not authentication.

## Cutover plan

### A. Freeze and reconcile legacy data
- Take an export/backup of D1 before any data operation.
- Inspect the one legacy tracker row and one legacy rank-check row, including their timestamps, provider/reference and ownership context.
- Determine whether those records are real and whether they map to an existing Core account.
- Migrate only records with known ownership and defensible provenance. Preserve unknown or unverified records in a clearly labelled legacy archive; do not convert them into real rank evidence.
- Do not delete or disable the D1 database during this step.

### B. Complete the Core API contract
- Add Core endpoints/projections for the Worker UI's current track-list, track-create, competitor, intelligence and history workflows.
- Map the UI's primary/competitor model to Core's tracked-ASIN/keyword model without creating a second ranking implementation.
- Continue using `POST /track/import` for manual observations; retain its provenance, organic-only semantics and daily idempotency.
- Keep synthetic QA and legacy-unverified data out of user-facing rank history.

### C. Switch the Worker to a stateless façade
- Replace D1 data reads/writes with authenticated requests to the Core API.
- Preserve the existing UI routes and response contracts during the transition.
- Do not proxy to Core until the security boundary above is in place.
- Verify create, list, competitor, history and import flows end-to-end against Supabase.

### D. Retire D1 only after verification
- Confirm all required legacy data is reconciled or archived.
- Confirm the Worker has no D1 data-path dependency and production writes are reaching Core only.
- Keep a rollback window and a verified backup.
- Remove the D1 binding/database only in a separate, explicitly reviewed change after the retention window.

## Acquisition boundary

Manual/import-first remains the approved operating mode. Provider adapters, crawling, browser automation and scheduled Amazon result collection remain disabled until the actual collection method, source permissions, contractual terms and downstream-use rights have been reviewed and documented. A provider's own terms or indemnity is not, by itself, evidence of Amazon authorization.

## Definition of done

- Supabase is the only durable rank-data store.
- The Worker holds no rank state and has no direct D1 data operations.
- Core enforces authenticated ownership and is the only API boundary that mutates tracker/rank records.
- Legacy D1 data is reconciled or retained as an explicitly unverified archive.
- End-to-end tests prove the UI can create/read trackers and display only eligible rank observations from Core.
- Live acquisition remains disabled unless separately authorized.
