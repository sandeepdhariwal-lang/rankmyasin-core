# IntentGraph AI backend (RankMyASIN.com)

Single-tenant Amazon search-science and Rufus-readiness engine for **HippoToys** (Amazon US, `ATVPDKIKX0DER`).
FastAPI web + Celery worker/beat + Redis + Supabase Postgres (pgvector `halfvec`). Built for Railway.

## Pipeline (one `pipeline_runs` row per ASIN run)

| Layer | Module | Writes | Model |
|---|---|---|---|
| 1A ingest + SHA-256 hash gate | `layers/layer1_ingest.py` | `pdp_snapshots`, `sp_api_sqp_weekly`, `sp_api_traffic_weekly`, `serp_snapshots`, `customer_reviews_qa` | none |
| 1B 18-rule linter | `layers/layer1_linter.py` | `lexical_lint_results` | none |
| 1C entity extraction | `layers/layer1_ner.py` | `extracted_entities` | Gemini 2.5 Flash |
| 2A review friction (map-reduce) | `layers/layer2_mining.py` | `review_friction_insights` | Gemini 2.5 Flash |
| 2B query intent (Redis 24h, then Postgres cache) | same | `query_intent_cache` | Gemini 2.5 Flash, cache misses only |
| 2C FAPAT (pure SQL) | same | `fapat_attribute_patterns` | none |
| 2D LSGT brand graph | same | `lsgt_brand_graph_edges` | none |
| 3A embeddings + ESCI | `layers/layer3_semantics.py` | `semantic_embeddings` (halfvec 1536), `pecos_esci_scores` | gemini-embedding-001; re-embeds only changed text |
| 3B COSMO 15-relation critic | same | `cosmo_relation_scores` | Gemini 2.5 Pro (static system prompt, so it can be cached) |
| 4B Rufus RAG simulation | `layers/layer4_synthesis.py` | `rufus_rag_simulations` | Gemini 2.5 Flash |
| 4A readiness score | same | `rankformer_predictions` | baseline linear model, or LightGBM if `RANKFORMER_MODEL_PATH` is set |
| 4C zero-regression rewrite | same | `listing_rewrites` (saved only if 100% protected-keyword retention and no lint errors) | Gemini 2.5 Pro |

Every LLM and embedding call is logged to `llm_call_logs` with tokens and USD cost (`finops.py`), then rolled up into `pipeline_runs`.
When a run fails, `pipeline_runs.failed_layer` names the layer (1A to 4C) and `pipeline_runs.error` holds the exception type and message, with web address query strings removed and at most 2000 characters. `GET /runs/{run_id}` returns both.
`phase2_weekly_delta` stops after 1A with `skipped_unchanged` when the PDP hash matches the last snapshot, so it makes no LLM calls.

Evidence is checked in code, not trusted: COSMO quotes and Rufus evidence must appear verbatim in the PDP, or they're dropped and the score is capped.

## Modes
- `LLM_MODE=fixture`, `INGEST_MODE=fixture`: no network calls. Uses `app/fixtures/`, rule-based stand-ins for every LLM step, and estimated tokens logged as `fixture/<model>`. This is the default.
- `LLM_MODE=live`: requires `GEMINI_API_KEY`.
- `INGEST_MODE=sp_api` (production): listing text from the **Listings Items API** (looked up by ASIN, no SKU mapping needed), plus the weekly SQP and Sales and Traffic reports. Requires `SP_API_CLIENT_ID`, `SP_API_CLIENT_SECRET`, `SP_API_REFRESH_TOKEN` and `SP_API_SELLER_ID` (your Merchant Token), and the Product Listing and Brand Analytics roles.
- `INGEST_MODE=manual` (testing before SP-API): runs use listing text your team submits with `POST /asins/{asin}/listing`. There is no SQP data, so query intent, ESCI, FAPAT and the brand graph stay empty, and the rewrite step is skipped, because the zero-regression check has no search terms to protect.

IntentGraph (the `web`, `worker` and `beat` services) takes all Amazon data from SP-API. The only exception is the RankMyASIN rank feed, which comes from a crawler (Crawlbase) under decision D-016 and belongs on the separate `tracker` service below.

## Internal Phase 1 Quiet Rank Tracker

The internal beta tracker is separate from the listing-analysis pipeline. It accepts manual/import-first SERP observations; it does not fetch Amazon search pages.

- POST /track/import: validates and atomically persists one keyword/day observation for tracked ASINs.
- Organic and sponsored placements are ranked independently. Sponsored results do not consume organic rank positions, and organic results do not consume sponsored rank positions.
- A tracked ASIN can have both ranks, a sponsored-only presence, or no presence in the checked pages. Missing ranks are stored as SQL NULL, never zero.
- GET /track/groups, GET /track/groups/{group_id} and GET /track/groups/{group_id}/history expose current organic/sponsored ranks and history.
- The deterministic status classifier marks paying_twice after three consecutive days where both placements are top five; slipping reflects a four-position 7-day median deterioration or an organic placement below page one while sponsored remains active. A Top-10 organic placement falling below page one sets the mid-week alert flag.
- The importer accepts at most two complete sequential pages and requires an explicit organic or sponsored label for every result.
- The import ledger keeps provenance (manual_import or authorized_provider) and the import checksum. Synthetic QA and legacy-unverified rows never enter user rank history.

### Rank tracker service and tokens (D-016)

Two guardrails keep the crawler apart from the private SP-API app:

- **Separate service.** `SERVICE_ROLE=tracker` runs `app.tracker_main`: only `/health` and the `/track/...` routes, including `POST /track/provider/collect` (Crawlbase). It imports no IntentGraph, listing-push or SP-API code, and it refuses to start if any SP-API credential is in its environment (`SP_API_CLIENT_ID`, `SP_API_CLIENT_SECRET`, `SP_API_REFRESH_TOKEN`, `SP_API_SELLER_ID`, `LWA_APP_ID`, `LWA_CLIENT_SECRET`, `SP_API_ACCESS_KEY`, `SP_API_SECRET_KEY`, `SP_API_ROLE_ARN`) or `INGEST_MODE=sp_api`. In production it needs `CORE_GATEWAY_TOKEN`, and it accepts only that token. `CRAWLBASE_TOKEN`, `CRAWLBASE_JAVASCRIPT_TOKEN` and `CRAWLBASE_JAVASCRIPT_FALLBACK` go on this service only. The `web` service logs an error at startup while it still holds `CRAWLBASE_TOKEN` next to SP-API credentials.
- **Scoped gateway token.** `CORE_GATEWAY_TOKEN` (the Cloudflare Worker's server-to-server token) opens only the `/track/...` routes. Every IntentGraph and ops route, such as `/listing-changes/{id}/approve`, accepts only `API_TOKEN`.

Railway setup for the tracker service: create a service from this repo with Root Directory `backend`, `SERVICE_ROLE=tracker`, healthcheck `/health` (the default `railway.toml`), and only these variables: `DATABASE_URL`, `REDIS_URL`, `ENVIRONMENT`, `CORE_GATEWAY_TOKEN`, the `CRAWLBASE_*` variables, and optionally `INTERNAL_BETA_MAX_ASINS` and `CORS_ORIGINS`. Do not use project-wide shared variables for SP-API credentials, or they reach this service too. Then point the Worker's rank calls at the tracker service and remove the `CRAWLBASE_*` variables from `web`.

### Daily test crawl (tracker service)

The tracker service can collect one tracked ASIN and keyword once a day, through the same code as `POST /track/provider/collect`. Each page is one Crawlbase request and records both organic and sponsored ranks. A second run on the same day (after a restart, or on another replica) is refused before any Crawlbase request. Set these on the tracker service:

- `DAILY_CRAWL_ENABLED=true`
- `DAILY_CRAWL_EMAIL`, `DAILY_CRAWL_ASIN`, `DAILY_CRAWL_KEYWORD`: the ASIN and keyword must already be tracked by that email
- `DAILY_CRAWL_MARKETPLACE` (default `US`), `DAILY_CRAWL_PAGES` (default `1`, at most `2`)
- `DAILY_CRAWL_TIME` (default `09:00`, in `BEAT_TIMEZONE`, default Asia/Kolkata)

- `DAILY_CRAWL_EVERY_HOURS` (default `12`: a rank sample at `DAILY_CRAWL_TIME` and 12 hours later; `24` crawls once a day)

Crawled ranks are kept permanently. They are stored by keyword, marketplace and ASIN, not by tracker, so pausing or removing a tracker leaves them in place and re-adding it shows the full history again. A database guard (`20261225020000_rank_history_keep.sql`) blocks DELETE and TRUNCATE on `serp_import_batches`, `serp_import_result_rows`, `public_serp_snapshots` and `rank_samples`; a deliberate cleanup must run `SET LOCAL rankmyasin.allow_rank_delete = 'on'` in its own transaction.

With `DAILY_CRAWL_EVERY_HOURS=12`, each run stores organic and sponsored ranks in `public.rank_samples` (one row per ASIN per 12-hour slot, slots starting 00:00 and 12:00 in `BEAT_TIMEZONE`). The first run of each day also records that day's official reading from the same pages, so the daily rank history, its one-per-day keys and the status alerts are unchanged and need no extra request. Read the samples with `GET /track/provider/samples?email=&asin=&keyword=&marketplace=US&days=7` (gateway token; the ASIN and keyword must be tracked by that email).

If the service starts after the most recent scheduled time and that reading is missing, it runs once at start-up. `/health` shows the configured target under `daily_crawl`; each run is logged by `app.tracker_scheduler`.

The database migration 20261218140000_phase1_dual_rank_observations.sql adds sponsored-result depth and per-ASIN sponsored rank persistence. Apply it before deploying this code version.

Automated Amazon SERP collection remains disabled. Do not add Playwright/browser automation or a scheduled collector until the collection source and downstream use are demonstrably authorized. The importer remains provider-neutral so an approved source can be connected later.

## Run locally
```bash
pip install -r requirements.txt
cp .env.example .env            # set DATABASE_URL (pooler, port 6543) and REDIS_URL
uvicorn app.main:app --reload
celery -A app.worker worker -l INFO
python -m scripts.smoke_test B0DH4KZMP5   # fixture mode only
pytest -q tests
```

## Deploy on Railway
1. Create a project from this repo and add the **Redis** plugin.
2. Create three services from the same repo. In each one set **Settings > Source > Root Directory = `backend`** (the code lives in `backend/`; without this Railway can't find the Dockerfile).
   Set `SERVICE_ROLE` on each: `web`, `worker`, `beat` (run exactly one beat). The RankMyASIN rank tracker runs as a fourth service, `tracker`; see "Rank tracker service and tokens" above.
   For `worker` and `beat`, set **Settings > Config-as-code > Railway config file = `/backend/railway.worker.toml`** so they don't get the web `/health` check.
3. Set the shared variables from `.env.example`. Use `REDIS_URL=${{Redis.REDIS_URL}}`. In production set `ENVIRONMENT=production` and a long random `API_TOKEN`.
4. Give only `web` a public domain. The healthcheck is `/health`.

## API (all except `/health` need `Authorization: Bearer $API_TOKEN`; `/track/...` routes also accept `CORE_GATEWAY_TOKEN`)
In `/docs`, click **Authorize** (top right) and paste the token on its own, without the word Bearer.
- `GET /health`: checks the DB and Redis.
- `GET /asins`: monitored ASINs with their last run and readiness score.
- `POST /runs/trigger/{asin}?run_mode=phase1_full_baseline|phase2_weekly_delta`: queues a Celery task.
- `GET /runs/{run_id}`: run status and per-layer LLM spend.
- `GET /asins/{asin}/audit-report`: everything from the latest completed run.
- `POST /asins/{asin}/listing?trigger=true`, body `{"title", "bullets": [...], "description", "backend_keywords", "a_plus_text", "price_usd"}`: saves listing text for manual mode, and queues a full run if `trigger=true`. Submitting identical text again reuses the same snapshot.
- `POST /rewrites/{rewrite_id}/approve`, body `{"approved_by": "name"}`: refuses rewrites that failed the regression check.
- `GET /asins/{asin}/learning`: the learning loop's open batch and the result of each scored one.
- `POST /asins/{asin}/learning/run`: runs one loop step now. The first call on an ASIN enrols it.

CORS allows `https://app.rankmyasin.com` (set `CORS_ORIGINS`). The bearer token is a server-to-server secret, so don't ship it in browser JavaScript. Call the API from your app's server, or add Supabase Auth JWT checks later.

## Learning loop (`app/learning_loop.py`)
Every Wednesday (`BEAT_DAY`) at `LEARNING_HOUR` (11:00 IST), three hours after the weekly SQP load, for each own ASIN that has owner judgments:
1. **Pick** 20 searches nobody has judged, from the last 10 loaded SQP weeks. Half are random (the fair test) and half are where the engine is least sure.
2. **Predict**: the engine labels them E/S/N and the answers are frozen in `learning_cycles`. The report hides them until the batch is scored.
3. **Label**: the owner judges the batch, saved with `POST /asins/{asin}/gold`. No new batch opens while one is waiting.
4. **Score**, as soon as 80% of the batch is judged: the fair test with its 95% range, the whole gold set on today's engine, and any search it used to get right and now gets wrong.
5. **To fix**: the current misses, grouped by the rule behind them. Rule changes are made in a pull request, not by the loop.
6. **Outcomes**: for each pushed listing change whose freeze has ended, click and purchase share before and after, against own ASINs that were never changed. With under 2 full weeks or 30 clicks a side, it's marked not readable.

It only reads from Amazon, never sets an experiment's verdict, and stops a step that passes `LEARNING_BUDGET_USD` (USD 0.25). `LEARNING_ENABLED=false` turns the schedule off.

## Database
Migrations now live in `supabase/migrations/`, and that folder is the source of truth for the schema. The five files after the baseline are the exact statements recorded in intentgraph-prod's migration history, so their timestamps match production.

- `20261214000000_baseline_existing.sql`: the 10 original tables, built for local, CI and preview databases only. Before the Supabase GitHub integration runs against production, mark it as already applied there with `supabase migration repair --status applied 20261214000000` (it must never run on production).
- `20261215100000_match_production_api_grants.sql`: records production's table privileges (the API roles anon, authenticated and service_role can't read or write public tables). A no-op on production.
- `20261216020000_pipeline_run_errors.sql`: adds the nullable `error` and `failed_layer` columns to `pipeline_runs`. Not yet applied to production. Until it is, a failed run is still marked failed there and its reason stays in the Railway logs only.
- `supabase/seed.sql`: the HippoToys tenant and 5 ASINs, for local, CI and preview databases.
- `supabase/tests/database/`: pgTAP tests for access rules, run with `supabase test db`.

Add new schema changes with `supabase migration new <name>` rather than in `sql/`.

Local database (needs Docker and the Supabase CLI):
```
cd backend
supabase db start        # applies migrations and seed on 127.0.0.1:54322
supabase test db
DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:54322/postgres python -m scripts.smoke_test
supabase stop --no-backup
```

Tests outside the database:
- `tests/test_pricing.py`: every model in FLASH_MODEL, PRO_MODEL and EMBEDDING_MODEL has a price after MODEL_PRICING_JSON is applied. The web and worker processes also log an error at startup if a configured model has none, because its calls would be recorded as costing 0.
- `tests/contract/`: SP-API parsers against `tests/contract/shapes/` (Amazon's field layout with made-up values), plus the report client's handling of report status, GZIP, 429 throttling and 403 errors. No network.

Evaluation set (`tests/evals/`, run with `python -m scripts.run_evals` on the local database):
- `golden/`: 6 made-up teether and rattle listings, each with search queries, reviews and hand labels: which lint rules should pass, the materials, certifications and minimum age, an ESCI label per query, which buyer questions the listing answers, and words a rewrite must keep. No real Amazon or seller data.
- Each case runs through the full pipeline as a `pipeline_runs` row with `triggered_by='ci_eval'`, under a fresh tenant. The script refuses any database other than 127.0.0.1 or localhost.
- Scores per layer (0 to 100) are compared with `baseline.json`. The run fails if a case fails, a score falls more than its allowed drop (linter 0 points, ESCI 3, the others 5), a case costs more than 20% above its baseline, or a saved rewrite drops a protected keyword or has a lint error.
- The whole run stops once its LLM cost passes `EVAL_BUDGET_USD` (USD 2). `FinOpsLedger` takes the budget, so the run that crosses it is marked failed with `BudgetExceeded`. Production runs have no budget.
- When a change is meant to move the scores, run `python -m scripts.run_evals --write-baseline` and commit `baseline.json`, so the new numbers show in the pull request for review.
- In `LLM_MODE=fixture` the scores measure the rule-based stand-ins and the code's own checks, and they're the same on every run. The weekly live evaluation scores real Gemini output against the same labels.

Fact-sheet exam (`tests/evals/flower_exam/`, run with `python -m scripts.flower_exam`; no database):
- Real data for one product, the Flower teether B0DH4KZMP5: the seller's verified fact sheet, the listing on 15 Dec 2026 ("before"), the proposed edits ("after"), and what Amazon's shopping assistant told shoppers on 15 Dec.
- 17 buyer questions, each multiple choice: the answer from the fact sheet, two wrong answers, and "doesn't say". Asked three ways: closed book, from the listing (copy plus catalog), and from the fact sheet. Each answer counts as correct, not sure or wrong; "wrong" means the listing leads an assistant to a false fact.
- Listing-before results are compared with Amazon's recorded answers, to measure whether the exam predicts what Amazon says. Before vs after shows whether the edits close the gaps.
- `.github/workflows/fact-exam.yml` runs it with live Gemini weekly and on pull requests that change it (USD 0.25 budget, `GEMINI_API_KEY_CI`). Unit tests use a word-overlap stand-in.

CI (`.github/workflows/ci.yml`) runs lint, unit tests, this local database, the pgTAP tests, both smoke tests and the evaluation set on every pull request and push to main, with no secrets. It also runs every night at 03:00 IST on main, to catch breakage from new package versions, Supabase images or GitHub's runner; GitHub emails the repository owner when a scheduled run fails. Each run keeps the evaluation scores as the `eval-report-fixture` artifact for 30 days.

After-deploy check (`.github/workflows/post-deploy.yml`) runs when Railway reports a successful production deploy to GitHub. It reads the web service's `/health` page for up to 5 minutes, until the page shows the deployed commit with the database and Redis reachable. It only sends `GET /health`, with no token.
- `/health` now includes `commit`, from Railway's `RAILWAY_GIT_COMMIT_SHA`, so the check can tell the new code is live. Railway's own health check passes on any HTTP 200, and `/health` answers 200 even when the database or Redis is down, so this check catches what Railway's doesn't.
- Repository variables: `PRODUCTION_URL` (required; the check is skipped without it), `RAILWAY_WEB_SERVICE` (optional, the web service's name in Railway, so worker and beat deploys are skipped) and `HEALTH_EXPECT` (optional, for example `llm_mode=live ingest_mode=sp_api`).
- A failed check opens an issue titled "After-deploy check failed", or comments on the open one, so GitHub emails you. Close the issue once it's fixed.
- CI runs the same check against a local copy of the app on every pull request. Run it by hand with `python -m scripts.post_deploy_check --url <address> --sha <commit>`.

Live evaluation (`.github/workflows/live-evals.yml`) runs the same made-up cases with real Gemini calls every Monday at 03:30 IST, and on demand from the Actions tab. Ingest stays in fixture mode and the database is the throwaway local one, so no Amazon call is made and production is never touched.
- It does nothing until the repository has a `GEMINI_API_KEY_CI` secret. Use a key made only for CI, with a spend cap in Google AI Studio.
- A run stops once its estimated cost passes `EVAL_BUDGET_USD` (USD 2). Six cases cost about USD 0.25 at today's prices.
- Optional repository variables `FLASH_MODEL`, `PRO_MODEL` and `LLM_RPM` make it test the same models and rate limit as production.
- Live runs are compared with `tests/evals/baseline_live.json`, recorded on 16 Dec 2026 with gemini-3.5-flash-lite and gemini-3.8-flash (set by the `PRO_MODEL` repository variable). They allow wider drops (10 points, linter 0) and 50% more cost, because Gemini's answers vary from run to run. Each run keeps its scores as the `eval-report-live` artifact; to accept new live scores, commit that file as `baseline_live.json`.
- Buyer-question agreement (`rufus_agreement`) is empty in live runs: Gemini writes its own buyer questions, and the labels are keyed on the fixed questions in `QUESTION_BANK_V3`. Grounding is still scored.
- The first live run took 34 minutes, mostly waiting on gemini-3.8-flash; the job's limit is 60 minutes.

The `sql/` files below are the older record and are kept for reference:
- `sql/000_baseline_existing.sql`: the 10 original tables, for building local or dev databases. Already in prod.
- `sql/001_intentgraph_layers_2_to_4.sql`: the 11 new tables. Applied to intentgraph-prod as migration `intentgraph_layers_2_to_4`.
- `sql/002_seed_hippotoys.sql`: tenant and 5 ASINs (idempotent). Applied.
- `sql/003_index_original_foreign_keys.sql`: indexes for 13 foreign keys on the original tables. Applied.
- `sql/900_cleanup_smoke_test.sql`: removes all fixture and smoke-test rows. Already run on intentgraph-prod on 2026-12-14; rerun it after any future smoke test there.

RLS is enabled with no policies on every table, so only the backend's postgres/service-role connection can read or write.

## Before going live
- SQP shares are stored exactly as the SP-API report returns them. FAPAT compares them with each other, so units don't matter, but check a real report before showing them as percentages.
- `ESCI` similarity thresholds (`SIM_THRESHOLDS` in layer 3) are starting values for gemini-embedding-001. Calibrate them on about 50 hand-labelled queries.
- The public PDP fetcher is a fallback and Amazon often serves bot checks. Backend keywords aren't public, so for full fidelity pull them from the Listings Items API.


## v3 (15 Dec 2026): free tier + upgraded checks

**Free report for any ASIN** (official SP-API data, no page fetching):

    POST /free/reports   {"asin": "B0DH4KZMP5", "keywords": "wooden teether"}   -> 202 {report_id}
    GET  /free/reports/{report_id}                                              -> status + report JSON

Sources: Catalog Items API 2022-04-01 (Product Listing role) and Product Pricing getItemOffersBatch
(Pricing role; without it the report falls back to list price). Per-ASIN analyses and the target's
question set are cached for FREE_CACHE_DAYS while the listing text is unchanged.

**Check upgrades (both tiers):** 75-char title is an error (R01) and Item Highlights max 125 (R19);
catalog-vs-copy cross-checks (age, material, size, care, brand spelling); negation-aware materials;
COSMO depth cap (generic mentions <= 70, verbatim evidence); 18 product-specific Rufus questions with
MUST/SHOULD and full/partial/none, checked against the model's own evidence; null-safe readiness
(missing inputs drop out); lift shown only when every driver has data; Gemini 3 thinking_level
instead of temperature (FLASH_THINKING=low, PRO_THINKING=medium).

Migration: sql/004_v3_free_tier_and_checks.sql (additive). Smoke tests: scripts/smoke_test.py and
scripts/free_smoke.py (fixture mode).
