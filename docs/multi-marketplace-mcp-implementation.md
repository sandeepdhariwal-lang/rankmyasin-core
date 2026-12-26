# Multi-marketplace MCP implementation notes

## Goal and security model
One remote Streamable HTTP MCP endpoint in the existing RankMyASIN FastAPI/Railway service, connected to four dedicated Claude Projects (US, UK, DE, AU). The user confirmed all four Projects will use the same RankMyASIN login/account, so the current single HippoToys tenant identity is retained. Each Project may set a default marketplace in its instructions, but project instructions are not an authorization boundary: the backend selects and validates the marketplace against the tenant's registered connection.

Initial MCP tools are read-only. Amazon Ads API OAuth remains separate from SP-API. Preserve tracker isolation (D-016): never configure SP-API credentials, MCP bearer secrets, or the SP-API encryption key on SERVICE_ROLE=tracker.

## Marketplace routing
| Code | Marketplace ID | SP-API region |
|---|---|---|
| US | ATVPDKIKX0DER | na |
| UK | A1F83G8C2ARO7P | eu |
| DE | A1PA6795UKMFR9 | eu |
| AU | A39IBJ37TRP1C6 | fe |

## Credential registry
Migration 20261226010000_sp_api_marketplace_connections.sql adds public.sp_api_connections, tenant-scoped with one connection per marketplace. Refresh tokens are encrypted in the application with AES-256-GCM and a dedicated SP_API_TOKEN_ENCRYPTION_KEY. Tenant ID and marketplace ID are bound as associated data. Only ciphertext is persisted; tokens are never returned by the setup endpoint or MCP tools. The legacy US environment credential path remains as a transition fallback for US only.

Authenticated setup route: PUT /sp-api/connections/{US|UK|DE|AU}, protected by the existing API_TOKEN. Request body contains seller_id and refresh_token; the response confirms storage without returning the token. The encryption key must be a base64url-encoded 32-byte key stored in Railway secrets, never committed or shared in chat. Do not reuse the Ads encryption key.

## Implementation now present on feat/multi-marketplace-mcp
- sp_api_connections.py: marketplace registry, AES-256-GCM encryption/decryption, tenant/marketplace-bound AAD, active connection loader, US-only legacy fallback. Explicitly revoked/reauthorization-required registry rows block legacy fallback, so revocation cannot silently reactivate old US credentials.
- config.py: dedicated encryption key and app-level SP-API readiness checks; tracker guard remains intact.
- layer1_ingest.py: SPAPIClient accepts a resolved connection and chooses the SDK marketplace enum; pipeline Layer 1 resolves by the ASIN marketplace; SQP and traffic ASIN lookups are tenant + marketplace scoped.
- catalog.py and free_report.py: catalog client and free-report path resolve the same tenant/marketplace connection.
- catalog_probe.py and main.py: catalog probe accepts US/UK/DE/AU and resolves the registered connection.
- listing_push.py and main.py: live listing reads, validation previews, approval pushes, product-type definitions, and readbacks use the ASIN marketplace connection. Listing lookup now returns marketplace_id with the ASIN row.
- worker.py and main.py: SQP backfill jobs are grouped by marketplace and pass marketplace_id into the worker; the worker loads the matching tenant connection and scopes upserts by marketplace.
- mcp_api.py: four initial read-only tools: get_marketplaces, list_asins, get_sales_traffic_summary, get_search_query_performance.
- MCP transport is mounted at /mcp using Streamable HTTP and the FastMCP session manager lifecycle.
- Dedicated MCP_API_TOKEN guard rejects missing/invalid bearer tokens and does not accept API_TOKEN or tracker gateway credentials. MCP is disabled on tracker service. Startup validation also rejects MCP_API_TOKEN and SP_API_TOKEN_ENCRYPTION_KEY on SERVICE_ROLE=tracker.
- requirements.txt pins mcp>=1.30,<2. Contract tests cover marketplace mapping and encryption round-trip/AAD binding, plus basic MCP contract validation.

## Verification checkpoint (26 Dec 2026)
- CI run 51938501023 on commit 1b7e65a3d5a6cbcabcc060f700666058bfbaf284 completed successfully: Ruff lint, backend unit tests, local Supabase migration startup, database lint, pgTAP, fixture smoke tests/evaluations, and local app post-deploy check.
- After that successful run, the connection loader was hardened so revoked rows block the US legacy fallback, with tests added for active-vs-revoked resolution. Tracker startup validation was also hardened to reject the web-only MCP and SP-API encryption secrets. CI was triggered again for the latest commit; its result is pending at the time of this checkpoint.

## Remaining verification before merge/deployment
1. Run the backend test suite and static/import checks in CI or a local environment. At the latest check, GitHub returned no workflow runs and no commit status checks for the branch head; this is not evidence that tests pass.
2. Review marketplace-specific SQL constraints and schema assumptions against the target Supabase schema, then apply the migration only in a non-production preview database.
3. Configure preview-only secrets and connection records for marketplaces that have been authorized. Never ask the user to paste credentials into chat.
4. Verify the /mcp Streamable HTTP handshake and bearer rejection/acceptance against the preview service, then test each Project marketplace default and explicit marketplace boundaries.
5. Verify end-to-end catalog, listing read/preview, SQP ingestion/backfill, and data isolation with a known ASIN in each marketplace.
6. Only after preview verification, consider merging and a controlled deployment. No migration has been applied and no Railway deployment has been initiated by this branch work.

## MCP operating model
All four Claude Projects use the same RankMyASIN MCP endpoint and same dedicated MCP bearer secret. Each Project instruction defines its default marketplace (US, UK, DE, AU). Backend authorization is based on the existing authenticated RankMyASIN tenant plus the registered marketplace connection, not the Project name or caller-supplied label. MCP tools currently read already-ingested data; they do not trigger live Amazon report creation.