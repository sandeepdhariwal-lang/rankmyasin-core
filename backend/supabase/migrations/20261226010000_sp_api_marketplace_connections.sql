-- Multi-marketplace SP-API connection registry.
-- Additive only: legacy tenant-level SP-API columns remain available during migration.
-- Refresh tokens are AES-256-GCM encrypted by the application before persistence.
CREATE TABLE IF NOT EXISTS public.sp_api_connections (
    connection_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
    marketplace_id varchar(20) NOT NULL
        CHECK (marketplace_id IN ('ATVPDKIKX0DER', 'A1F83G8C2ARO7P', 'A1PA6795UKMFR9', 'A39IBJ37TRP1C6')),
    marketplace_code text NOT NULL
        CHECK (marketplace_code IN ('US', 'UK', 'DE', 'AU')),
    region text NOT NULL CHECK (region IN ('na', 'eu', 'fe')),
    seller_id text NOT NULL,
    refresh_token_ciphertext text NOT NULL,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'revoked', 'reauthorization_required')),
    authorized_at timestamptz NOT NULL DEFAULT now(),
    last_verified_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, marketplace_id),
    UNIQUE (tenant_id, marketplace_code),
    CHECK (
        (marketplace_code = 'US' AND marketplace_id = 'ATVPDKIKX0DER' AND region = 'na')
        OR (marketplace_code = 'UK' AND marketplace_id = 'A1F83G8C2ARO7P' AND region = 'eu')
        OR (marketplace_code = 'DE' AND marketplace_id = 'A1PA6795UKMFR9' AND region = 'eu')
        OR (marketplace_code = 'AU' AND marketplace_id = 'A39IBJ37TRP1C6' AND region = 'fe')
    )
);

CREATE INDEX IF NOT EXISTS idx_sp_api_connections_tenant_status
    ON public.sp_api_connections (tenant_id, status);

ALTER TABLE public.sp_api_connections ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.sp_api_connections FROM anon, authenticated, service_role;

COMMENT ON TABLE public.sp_api_connections IS
    'Encrypted, tenant-scoped SP-API authorizations per marketplace. Never expose ciphertext or tokens via API.';
