-- Amazon Ads API OAuth connection for the HippoToys tenant.
-- Refresh tokens are AES-256-GCM encrypted by the application before persistence.
CREATE TABLE IF NOT EXISTS public.amazon_ads_connections (
    connection_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
    region text NOT NULL CHECK (region IN ('na', 'eu', 'fe')),
    advertiser_user_id text NOT NULL,
    refresh_token_ciphertext text NOT NULL,
    profiles jsonb NOT NULL DEFAULT '[]'::jsonb,
    scopes text[] NOT NULL DEFAULT ARRAY['advertising::campaign_management']::text[],
    authorized_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, region)
);

CREATE INDEX IF NOT EXISTS idx_amazon_ads_connections_tenant
    ON public.amazon_ads_connections (tenant_id);

ALTER TABLE public.amazon_ads_connections ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.amazon_ads_connections FROM anon, authenticated, service_role;
