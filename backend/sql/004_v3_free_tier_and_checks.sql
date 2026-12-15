-- v3: free tier (public catalog data for any ASIN) + upgraded checks.
-- Additive only: no existing column is dropped or retyped, so v1 rows stay valid.

-- 1. Free reports and their per-ASIN analysis cache --------------------------------
CREATE TABLE IF NOT EXISTS public.free_reports (
    report_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id      uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
    asin           text NOT NULL CHECK (asin ~ '^[A-Z0-9]{10}$'),
    marketplace_id text NOT NULL DEFAULT 'ATVPDKIKX0DER',
    keywords       text,
    status         text NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    error          text,
    report         jsonb,
    total_cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
    requested_by   text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    completed_at   timestamptz
);
CREATE INDEX IF NOT EXISTS free_reports_asin_idx ON public.free_reports (asin, marketplace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS free_reports_tenant_idx ON public.free_reports (tenant_id);

CREATE TABLE IF NOT EXISTS public.free_asin_analyses (
    analysis_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    asin             text NOT NULL,
    marketplace_id   text NOT NULL,
    content_hash     text NOT NULL,
    analyzer_version text NOT NULL,
    question_set_id  text NOT NULL,            -- Rufus answers depend on the question set
    catalog          jsonb NOT NULL,           -- normalized catalog record used for the analysis
    analysis         jsonb NOT NULL,           -- lint, entities, cosmo, rufus, checks, score
    cost_usd         numeric(12, 6) NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (asin, marketplace_id, content_hash, analyzer_version, question_set_id)
);

-- 2. Cost ledger: a call belongs to a pipeline run OR a free report ------------------
ALTER TABLE public.llm_call_logs ALTER COLUMN run_id DROP NOT NULL;
ALTER TABLE public.llm_call_logs
    ADD COLUMN IF NOT EXISTS free_report_id uuid REFERENCES public.free_reports(report_id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS llm_call_logs_free_report_idx ON public.llm_call_logs (free_report_id);
DO $$ BEGIN
    ALTER TABLE public.llm_call_logs ADD CONSTRAINT llm_call_logs_owner_chk
        CHECK (run_id IS NOT NULL OR free_report_id IS NOT NULL);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- 3. Upgraded check outputs on the paid pipeline tables ------------------------------
ALTER TABLE public.rufus_rag_simulations
    ADD COLUMN IF NOT EXISTS priority text,
    ADD COLUMN IF NOT EXISTS answer_status text,
    ADD COLUMN IF NOT EXISTS intent_category text;
DO $$ BEGIN
    ALTER TABLE public.rufus_rag_simulations ADD CONSTRAINT rufus_priority_chk
        CHECK (priority IS NULL OR priority IN ('MUST', 'SHOULD'));
    ALTER TABLE public.rufus_rag_simulations ADD CONSTRAINT rufus_answer_status_chk
        CHECK (answer_status IS NULL OR answer_status IN ('full', 'partial', 'none'));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

ALTER TABLE public.cosmo_relation_scores ADD COLUMN IF NOT EXISTS has_concrete_spec boolean;
ALTER TABLE public.extracted_entities
    ADD COLUMN IF NOT EXISTS excluded_materials jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS catalog_conflicts jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE public.listing_rewrites ADD COLUMN IF NOT EXISTS proposed_item_highlights text;
ALTER TABLE public.pdp_snapshots ADD COLUMN IF NOT EXISTS item_highlights text;

-- 4. Same posture as the other tables: RLS on, service role only --------------------
ALTER TABLE public.free_reports ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.free_asin_analyses ENABLE ROW LEVEL SECURITY;
