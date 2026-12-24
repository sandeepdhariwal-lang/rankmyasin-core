# Amazon Ads API OAuth setup

This integration authorizes the internal HippoToys advertiser account for the Amazon Ads API. It is separate from the SP-API LWA application and credentials.

## Endpoints

- `GET /ads/oauth/start?region=na`: requires `Authorization: Bearer <API_TOKEN>`; creates a one-use state value in Redis (10-minute TTL) and returns the Amazon consent URL.
- `GET /ads/oauth/callback`: public Amazon redirect; validates and consumes state, exchanges the code server-side, verifies the Amazon user, retrieves Ads profiles, encrypts the refresh token, and stores the connection.
- `GET /ads/connections`: requires `API_TOKEN`; returns region, user ID, profiles and timestamps only. It never returns tokens or ciphertext.

Supported consent regions are `na`, `eu` and `fe`. Authorize each region separately if advertising accounts are held in more than one Amazon regional login.

## Required Railway variables (web API service only)

- `ADS_API_CLIENT_ID`: LWA client ID for the approved `IntentGraph Ads API` application.
- `ADS_API_CLIENT_SECRET`: matching LWA client secret. Never expose it to the browser or Git.
- `ADS_API_REDIRECT_URI`: exact callback URL. Default: `https://rankmyasin-core-production.up.railway.app/ads/oauth/callback`.
- `ADS_TOKEN_ENCRYPTION_KEY`: URL-safe base64 encoding of exactly 32 random bytes. Generate once, store as a Railway secret, and back it up securely. Do not rotate it without re-encrypting stored refresh tokens.

The existing `API_TOKEN`, Postgres `DATABASE_URL` and Redis `REDIS_URL` are also required. Do not add these Ads credentials to the tracker service.

## Deployment and Amazon console

1. Apply migration `20261224040000_amazon_ads_oauth.sql` to the Supabase database.
2. Deploy the backend with the required Railway variables.
3. In Login with Amazon Web Settings, add the exact `ADS_API_REDIRECT_URI` value to Allowed Return URLs. The previous `https://rankmyasin.com/api/ads/callback` may remain, but this implementation uses the Railway callback URL.
4. Call `GET /ads/oauth/start?region=na` with the existing API bearer token. Open the returned `authorization_url` in a browser and approve access using the Amazon user that manages HippoToys US advertising.
5. After the callback succeeds, call `GET /ads/connections` with the API bearer token and confirm the NA profile list.

## Security properties

- Authorization state is cryptographically random, one-use and expires after 10 minutes.
- Authorization codes are exchanged server-side and never returned by the application.
- Refresh tokens are encrypted using AES-256-GCM before they are stored in Postgres.
- The public callback returns only a success/failure page. Tokens, token ciphertext and client secrets are never included in responses.
- Only the existing IntentGraph API bearer token can start authorization or read connection metadata.
