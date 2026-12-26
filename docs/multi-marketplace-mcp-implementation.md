# Multi-marketplace MCP implementation notes

## Scope
One remote Streamable HTTP MCP endpoint in the existing RankMyASIN FastAPI/Railway service. Initial tenant remains the existing HippoToys tenant. The four Claude Projects select US, UK, DE, or AU as their default marketplace, but the server always validates the marketplace against an active tenant connection. Project instructions are not an authorization boundary.

## Existing constraints verified in the repository
- `public.tenants` has legacy single-connection fields `sp_api_seller_id` and `sp_api_refresh_enc`.
- `public.asins` already stores `marketplace_id` and has unique key `(tenant_id, asin, marketplace_id)`.
- `app.config.Settings` currently loads one SP-API refresh token, seller ID, and marketplace from environment variables.
- `SPAPIClient` currently hardcodes `Marketplaces.US`; ingestion and catalog paths instantiate it directly.
- Ads OAuth has its own connection table, regional authorization, and AES-GCM implementation. Ads authorization is separate and must not be reused as SP-API authorization.
- Rank Tracker is isolated from SP-API credentials by D-016. Do not add MCP or SP-API secrets to the tracker service.

## Marketplace routing
| Code | Marketplace ID | SP-API region |
|---|---|---|
| US | ATVPDKIKX0DER | na |
| UK | A1F83G8C2ARO7P | eu |
| DE | A1PA6795UKMFR9 | eu |
| AU | A39IBJ37TRP1C6 | fe |

## Additive schema
Migration `20261226010000_sp_api_marketplace_connections.sql` adds `public.sp_api_connections`. It is tenant-scoped, one active connection per marketplace, stores only application-encrypted refresh-token ciphertext, and constrains the marketplace/region mapping. Legacy tenant fields remain untouched for a safe transition.

## Required implementation sequence
1. Add SP-API-specific AES-256-GCM encryption/decryption with a dedicated `SP_API_TOKEN_ENCRYPTION_KEY`; do not reuse the Ads key or Ads AAD.
2. Add a connection registry/service that selects by authenticated tenant + marketplace, returns only decrypted credentials internally, and never serializes tokens/ciphertext.
3. Refactor `SPAPIClient` to accept a validated connection and marketplace enum rather than read global credentials or hardcode US. Preserve a legacy adapter during migration.
4. Update every SP-API call site (ingestion, catalog, catalog probe, listing push, worker) so a marketplace-specific ASIN always uses its matching connection. Do not silently fall back to US.
5. Add MCP Streamable HTTP mounted at `/mcp` with authentication bound to the existing tenant identity. Expose read-only tools first: `get_marketplaces`, `get_sales_summary`, `get_traffic_summary`, `get_search_query_performance`, `get_inventory`, `get_listing`, `get_keyword_rank`, `compare_marketplaces`.
6. Add contract tests for marketplace routing, unauthorized marketplace rejection, token encryption, no-secret output, and regression of the existing US path.
7. Only after tests pass, open a PR and deploy to a non-production environment. No production migration or deploy is implied by this branch.

## Authentication decision still required
The user confirmed all four Claude Projects are under the same Claude account. It has not yet been independently confirmed that all four should use the same RankMyASIN login. The MCP endpoint must not infer tenant identity from a caller-supplied marketplace or project label. Bind it to a verified RankMyASIN principal/tenant before enabling data tools.


## Current branch checkpoint (2026-12-26)
- Added `backend/app/mcp_api.py` with four read-only tools: `get_marketplaces`, `list_asins`, `get_sales_traffic_summary`, and `get_search_query_performance`.
- Mounted the MCP Streamable HTTP transport at `/mcp` in the existing FastAPI app.
- Added a dedicated `MCP_API_TOKEN` setting and request guard. The endpoint rejects requests without that secret; it does not accept `API_TOKEN` or `CORE_GATEWAY_TOKEN`. It is disabled on `SERVICE_ROLE=tracker`.
- Added marketplace mapping contract tests.
- The SDK dependency is constrained to `mcp>=1.30,<2` to retain the v1 FastMCP API while avoiding the affected older v1 session-management releases. The official SDK's v2 is a breaking API line; a separate upgrade can be evaluated later.
- The MCP tools read only already-ingested tenant rows. They do not yet authorize new SP-API connections, fetch live SP-API data, or make the existing ingestion pipeline marketplace-aware.
- Automated tests and a Railway preview deployment have not yet been run. Do not deploy this branch to production until CI, migration review, and end-to-end MCP authentication have passed.
- Four Claude Projects should use the same endpoint and same dedicated MCP bearer secret. Each Project's instructions should set its default marketplace (US, UK, DE, AU); callers may still explicitly pass a marketplace to tools, so project instructions are defaults rather than hard security boundaries.
- Railway setup required later: configure `MCP_API_TOKEN` as a strong random secret on the web service only. Do not paste it into chat, commit it, or add it to the tracker service.
