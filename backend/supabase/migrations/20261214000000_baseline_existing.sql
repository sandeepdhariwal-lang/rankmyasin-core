-- Baseline: the 10 tables that existed in intentgraph-prod before migrations were tracked
-- (copied from sql/000_baseline_existing.sql). Production already has them: mark this
-- version applied there with `supabase migration repair --status applied 20261214000000`
-- so it never runs on production. Fresh databases (local, CI, preview branches) run it.
-- Foreign keys use ON DELETE CASCADE, as they do in production.

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;


CREATE TABLE IF NOT EXISTS public.tenants (
  tenant_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  brand_name text NOT NULL,
  plan_tier text NOT NULL DEFAULT 'internal_pro',
  sp_api_seller_id text,
  sp_api_refresh_enc text,
  is_active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.asins (
  asin_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin varchar(10) NOT NULL,
  parent_asin varchar(10),
  sku text,
  marketplace_id varchar(20) NOT NULL DEFAULT 'ATVPDKIKX0DER',
  product_group text,
  is_competitor boolean NOT NULL DEFAULT false,
  is_monitored boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, asin, marketplace_id)
);
CREATE INDEX IF NOT EXISTS idx_asins_tenant_monitored ON public.asins (tenant_id, is_monitored) WHERE is_monitored = true;

CREATE TABLE IF NOT EXISTS public.pipeline_runs (
  run_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  run_mode text NOT NULL,
  status text NOT NULL DEFAULT 'running',
  triggered_by text NOT NULL DEFAULT 'cron',
  total_input_tokens integer NOT NULL DEFAULT 0,
  cached_input_tokens integer NOT NULL DEFAULT 0,
  total_output_tokens integer NOT NULL DEFAULT 0,
  total_cost_usd numeric(10,6) NOT NULL DEFAULT 0.000000,
  started_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_asin ON public.pipeline_runs (asin_id, started_at DESC);

CREATE TABLE IF NOT EXISTS public.llm_call_logs (
  log_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id) ON DELETE CASCADE,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  sub_layer varchar(4) NOT NULL,
  model_name text NOT NULL,
  uncached_in_tokens integer NOT NULL DEFAULT 0,
  cached_in_tokens integer NOT NULL DEFAULT 0,
  output_tokens integer NOT NULL DEFAULT 0,
  cost_usd numeric(10,6) NOT NULL DEFAULT 0.000000,
  latency_ms integer,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.pdp_snapshots (
  snapshot_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  source_type text NOT NULL,
  content_hash char(64) NOT NULL,
  title text NOT NULL,
  bullets jsonb NOT NULL DEFAULT '[]',
  description text,
  backend_keywords text,
  a_plus_text text,
  raw_attributes jsonb NOT NULL DEFAULT '{}',
  price_usd numeric(10,2),
  coupon_pct numeric(5,2),
  star_rating numeric(3,2),
  review_count integer,
  bsr_rank integer,
  bsr_category text,
  captured_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_pdp_snapshots_hash ON public.pdp_snapshots (asin_id, content_hash);
CREATE INDEX IF NOT EXISTS idx_pdp_snapshots_asin_time ON public.pdp_snapshots (asin_id, captured_at DESC);

CREATE TABLE IF NOT EXISTS public.sp_api_sqp_weekly (
  sqp_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  week_start_date date NOT NULL,
  search_query text NOT NULL,
  query_volume integer,
  total_impressions integer,
  asin_impressions integer,
  impression_share numeric(7,4),
  total_clicks integer,
  asin_clicks integer,
  click_share numeric(7,4),
  asin_cart_adds integer,
  cart_add_share numeric(7,4),
  asin_purchases integer,
  purchase_share numeric(7,4),
  median_query_price numeric(10,2),
  median_asin_price numeric(10,2),
  UNIQUE (asin_id, week_start_date, search_query)
);
CREATE INDEX IF NOT EXISTS idx_sqp_asin_week ON public.sp_api_sqp_weekly (asin_id, week_start_date DESC);

CREATE TABLE IF NOT EXISTS public.sp_api_traffic_weekly (
  traffic_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  week_start_date date NOT NULL,
  sessions integer NOT NULL DEFAULT 0,
  mobile_sessions integer NOT NULL DEFAULT 0,
  browser_sessions integer NOT NULL DEFAULT 0,
  page_views integer NOT NULL DEFAULT 0,
  buy_box_pct numeric(6,2),
  units_ordered integer NOT NULL DEFAULT 0,
  unit_session_pct numeric(6,2),
  ordered_product_sales numeric(12,2),
  UNIQUE (asin_id, week_start_date)
);

CREATE TABLE IF NOT EXISTS public.serp_snapshots (
  serp_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  search_query text NOT NULL,
  organic_rank integer,
  sponsored_rank integer,
  serp_median_price numeric(10,2),
  price_delta_pct numeric(7,4),
  top_competitors jsonb NOT NULL DEFAULT '[]',
  captured_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.lexical_lint_results (
  lint_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id) ON DELETE CASCADE,
  snapshot_id uuid NOT NULL REFERENCES public.pdp_snapshots(snapshot_id) ON DELETE CASCADE,
  rule_code varchar(24) NOT NULL,
  severity text NOT NULL,
  field_name text NOT NULL,
  passed boolean NOT NULL,
  message text NOT NULL,
  evidence_snippet text,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.extracted_entities (
  entity_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id) ON DELETE CASCADE,
  snapshot_id uuid NOT NULL REFERENCES public.pdp_snapshots(snapshot_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  materials jsonb NOT NULL DEFAULT '[]',
  dimensions_weight jsonb NOT NULL DEFAULT '{}',
  age_guidance jsonb NOT NULL DEFAULT '{}',
  safety_certs jsonb NOT NULL DEFAULT '[]',
  functional_claims jsonb NOT NULL DEFAULT '[]',
  acoustic_sensory jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.asins ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.pipeline_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.llm_call_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.pdp_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sp_api_sqp_weekly ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sp_api_traffic_weekly ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.serp_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.lexical_lint_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.extracted_entities ENABLE ROW LEVEL SECURITY;
