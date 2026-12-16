ALTER TABLE public.rufus_rag_simulations ADD COLUMN IF NOT EXISTS rufus_status text;
DO $$ BEGIN
    ALTER TABLE public.rufus_rag_simulations ADD CONSTRAINT rufus_status_chk
        CHECK (rufus_status IS NULL OR rufus_status IN ('full', 'partial', 'none'));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS public.category_panels (
    panel_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
    name           text NOT NULL UNIQUE,
    marketplace_id text NOT NULL DEFAULT 'ATVPDKIKX0DER',
    keywords       jsonb NOT NULL,
    product_types  jsonb NOT NULL DEFAULT '[]',
    max_asins      int  NOT NULL DEFAULT 500 CHECK (max_asins BETWEEN 10 AND 5000),
    active         boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS category_panels_tenant_idx ON public.category_panels (tenant_id);

CREATE TABLE IF NOT EXISTS public.panel_members (
    panel_id     uuid NOT NULL REFERENCES public.category_panels(panel_id) ON DELETE CASCADE,
    asin         text NOT NULL,
    brand        text,
    first_seen   date NOT NULL DEFAULT current_date,
    last_seen    date NOT NULL DEFAULT current_date,
    PRIMARY KEY (panel_id, asin)
);

CREATE TABLE IF NOT EXISTS public.panel_listing_versions (
    asin           text NOT NULL,
    marketplace_id text NOT NULL,
    content_hash   text NOT NULL,
    listing        jsonb NOT NULL,
    first_seen     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (asin, marketplace_id, content_hash)
);

CREATE TABLE IF NOT EXISTS public.panel_snapshots (
    panel_id       uuid NOT NULL REFERENCES public.category_panels(panel_id) ON DELETE CASCADE,
    asin           text NOT NULL,
    captured_on    date NOT NULL DEFAULT current_date,
    captured_at    timestamptz NOT NULL DEFAULT now(),
    content_hash   text NOT NULL,
    product_type   text,
    title_len      int,
    bullet_count   int,
    bullet_chars   int,
    has_description boolean,
    has_highlights boolean,
    image_count    int,
    rank_category  text,
    category_rank  int,
    display_rank   int,
    list_price     numeric(10, 2),
    PRIMARY KEY (panel_id, asin, captured_on)
);
CREATE INDEX IF NOT EXISTS panel_snapshots_asin_idx ON public.panel_snapshots (asin, captured_on);

CREATE OR REPLACE VIEW public.panel_listing_edits WITH (security_invoker = true) AS
WITH s AS (
    SELECT panel_id, asin, captured_on, content_hash, category_rank,
           lag(content_hash) OVER w AS prev_hash, lag(captured_on) OVER w AS prev_on
    FROM public.panel_snapshots
    WINDOW w AS (PARTITION BY panel_id, asin ORDER BY captured_on)
)
SELECT e.panel_id, e.asin, e.prev_on, e.captured_on AS edit_seen_on, e.prev_hash, e.content_hash,
       (SELECT avg(b.category_rank) FROM public.panel_snapshots b
         WHERE b.panel_id = e.panel_id AND b.asin = e.asin
           AND b.captured_on BETWEEN e.captured_on - 14 AND e.captured_on - 1) AS rank_avg_14d_before,
       (SELECT avg(a.category_rank) FROM public.panel_snapshots a
         WHERE a.panel_id = e.panel_id AND a.asin = e.asin
           AND a.captured_on BETWEEN e.captured_on + 7 AND e.captured_on + 21) AS rank_avg_7_21d_after
FROM s e
WHERE e.prev_hash IS NOT NULL AND e.prev_hash <> e.content_hash;

ALTER TABLE public.category_panels ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.panel_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.panel_listing_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.panel_snapshots ENABLE ROW LEVEL SECURITY;

INSERT INTO public.category_panels (tenant_id, name, marketplace_id, keywords, product_types, max_asins)
SELECT t.tenant_id, 'US teethers', 'ATVPDKIKX0DER',
       '["wooden teether", "baby teether", "teething toys", "teether toys for babies", "silicone teether", "teething ring"]'::jsonb,
       '["TEETHER"]'::jsonb, 500
FROM public.tenants t WHERE t.brand_name = 'HippoToys'
ON CONFLICT (name) DO NOTHING;
