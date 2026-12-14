-- Migration 001: tables for Layers 1 (reviews), 2, 3 and 4 of IntentGraph AI.
-- Additive only: creates 11 new tables; does not alter the 10 existing ones.
-- RLS is enabled with no policies, matching the existing tables: only the
-- backend's postgres / service-role connection can read or write.

-- ---------- Layer 1 input: reviews and Q&A ----------
CREATE TABLE IF NOT EXISTS public.customer_reviews_qa (
  review_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  source_type text NOT NULL CHECK (source_type IN ('review', 'qa')),
  external_id text NOT NULL,
  rating smallint CHECK (rating BETWEEN 1 AND 5),
  title text,
  body text NOT NULL,
  answer text,
  helpful_votes integer NOT NULL DEFAULT 0,
  verified_purchase boolean,
  posted_at date,
  captured_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (asin_id, source_type, external_id)
);
CREATE INDEX IF NOT EXISTS idx_reviews_qa_tenant ON public.customer_reviews_qa (tenant_id);

-- ---------- 2A: review friction ----------
CREATE TABLE IF NOT EXISTS public.review_friction_insights (
  insight_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  cluster_label text NOT NULL,
  theme_type text NOT NULL CHECK (theme_type IN ('friction', 'delight', 'question')),
  sentiment numeric(4,3) CHECK (sentiment BETWEEN -1 AND 1),
  mention_count integer NOT NULL DEFAULT 0,
  share_pct numeric(6,2),
  severity text CHECK (severity IN ('low', 'medium', 'high', 'critical')),
  representative_quotes jsonb NOT NULL DEFAULT '[]',
  recommended_pdp_fix text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_friction_run ON public.review_friction_insights (run_id);
CREATE INDEX IF NOT EXISTS idx_friction_asin ON public.review_friction_insights (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_friction_tenant ON public.review_friction_insights (tenant_id);

-- ---------- 2B: query intent cache (keyed by SHA-256 of the normalized query) ----------
CREATE TABLE IF NOT EXISTS public.query_intent_cache (
  query_hash char(64) PRIMARY KEY,
  search_query text NOT NULL,
  intent_facets jsonb NOT NULL DEFAULT '{}',
  model_name text NOT NULL,
  hit_count integer NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz NOT NULL DEFAULT now()
);

-- ---------- 2C: FAPAT attribute patterns ----------
CREATE TABLE IF NOT EXISTS public.fapat_attribute_patterns (
  pattern_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  attribute_type text NOT NULL,
  attribute_value text NOT NULL,
  converting_query_count integer NOT NULL DEFAULT 0,
  total_query_volume integer NOT NULL DEFAULT 0,
  avg_cart_add_lift numeric(7,4),
  cooccurrence_score numeric(7,4),
  present_in_pdp boolean NOT NULL DEFAULT false,
  example_queries jsonb NOT NULL DEFAULT '[]',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_fapat_run ON public.fapat_attribute_patterns (run_id);
CREATE INDEX IF NOT EXISTS idx_fapat_asin ON public.fapat_attribute_patterns (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_fapat_tenant ON public.fapat_attribute_patterns (tenant_id);

-- ---------- 2D: LSGT brand graph ----------
CREATE TABLE IF NOT EXISTS public.lsgt_brand_graph_edges (
  edge_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  source_asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  target_asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  edge_type text NOT NULL CHECK (edge_type IN ('cannibalization', 'age_graduation', 'cross_sell')),
  shared_query_count integer NOT NULL DEFAULT 0,
  overlap_jaccard numeric(6,4),
  weight numeric(10,4),
  shared_queries jsonb NOT NULL DEFAULT '[]',
  recommendation text,
  week_start_date date,
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (source_asin_id <> target_asin_id)
);
CREATE INDEX IF NOT EXISTS idx_lsgt_run ON public.lsgt_brand_graph_edges (run_id);
CREATE INDEX IF NOT EXISTS idx_lsgt_source ON public.lsgt_brand_graph_edges (source_asin_id);
CREATE INDEX IF NOT EXISTS idx_lsgt_target ON public.lsgt_brand_graph_edges (target_asin_id);
CREATE INDEX IF NOT EXISTS idx_lsgt_tenant ON public.lsgt_brand_graph_edges (tenant_id);

-- ---------- 3A: embeddings (halfvec 1536) and ESCI scores ----------
CREATE TABLE IF NOT EXISTS public.semantic_embeddings (
  embedding_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid REFERENCES public.asins(asin_id),
  object_type text NOT NULL CHECK (object_type IN ('pdp', 'bullet', 'search_query')),
  object_ref text NOT NULL,
  content_hash char(64) NOT NULL,
  model_name text NOT NULL,
  embedding extensions.halfvec(1536) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, object_type, object_ref, model_name)
);
CREATE INDEX IF NOT EXISTS idx_embeddings_asin ON public.semantic_embeddings (asin_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_hnsw ON public.semantic_embeddings
  USING hnsw (embedding extensions.halfvec_cosine_ops);

CREATE TABLE IF NOT EXISTS public.pecos_esci_scores (
  score_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  search_query text NOT NULL,
  esci_label char(1) NOT NULL CHECK (esci_label IN ('E', 'S', 'C', 'I')),
  cosine_similarity numeric(6,4),
  confidence numeric(4,3),
  rationale text,
  week_start_date date,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_esci_run ON public.pecos_esci_scores (run_id);
CREATE INDEX IF NOT EXISTS idx_esci_asin ON public.pecos_esci_scores (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_esci_tenant ON public.pecos_esci_scores (tenant_id);

-- ---------- 3B: COSMO 15-relation critic ----------
CREATE TABLE IF NOT EXISTS public.cosmo_relation_scores (
  score_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  relation_type text NOT NULL,
  tail_entity text,
  score numeric(5,2) NOT NULL CHECK (score BETWEEN 0 AND 100),
  coverage text NOT NULL CHECK (coverage IN ('explicit', 'implicit', 'missing')),
  evidence_quote text,
  recommended_fix text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cosmo_run ON public.cosmo_relation_scores (run_id);
CREATE INDEX IF NOT EXISTS idx_cosmo_asin ON public.cosmo_relation_scores (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_cosmo_tenant ON public.cosmo_relation_scores (tenant_id);

-- ---------- 4A: RankFormer readiness predictions ----------
CREATE TABLE IF NOT EXISTS public.rankformer_predictions (
  prediction_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  model_version text NOT NULL,
  overall_readiness numeric(5,2) NOT NULL CHECK (overall_readiness BETWEEN 0 AND 100),
  component_scores jsonb NOT NULL DEFAULT '{}',
  predicted_ctr_lift_pct numeric(6,2),
  predicted_cvr_lift_pct numeric(6,2),
  feature_vector jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rankformer_run ON public.rankformer_predictions (run_id);
CREATE INDEX IF NOT EXISTS idx_rankformer_asin ON public.rankformer_predictions (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_rankformer_tenant ON public.rankformer_predictions (tenant_id);

-- ---------- 4B: Rufus RAG simulations ----------
CREATE TABLE IF NOT EXISTS public.rufus_rag_simulations (
  sim_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  question_rank smallint NOT NULL,
  buyer_question text NOT NULL,
  simulated_answer text,
  answerable boolean NOT NULL,
  grounding_score numeric(4,3) CHECK (grounding_score BETWEEN 0 AND 1),
  evidence_quotes jsonb NOT NULL DEFAULT '[]',
  missing_info text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rufus_run ON public.rufus_rag_simulations (run_id);
CREATE INDEX IF NOT EXISTS idx_rufus_asin ON public.rufus_rag_simulations (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_rufus_tenant ON public.rufus_rag_simulations (tenant_id);

-- ---------- 4C: zero-regression listing rewrites ----------
CREATE TABLE IF NOT EXISTS public.listing_rewrites (
  rewrite_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  run_id uuid NOT NULL REFERENCES public.pipeline_runs(run_id),
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id),
  base_snapshot_id uuid NOT NULL REFERENCES public.pdp_snapshots(snapshot_id),
  proposed_title text NOT NULL,
  proposed_bullets jsonb NOT NULL DEFAULT '[]',
  proposed_description text,
  proposed_backend_keywords text,
  protected_keywords jsonb NOT NULL DEFAULT '[]',
  keyword_retention_pct numeric(5,2),
  regression_check_ok boolean NOT NULL DEFAULT false,
  lint_violations jsonb NOT NULL DEFAULT '[]',
  change_rationale jsonb NOT NULL DEFAULT '[]',
  status text NOT NULL DEFAULT 'pending_review'
    CHECK (status IN ('pending_review', 'approved', 'rejected', 'published')),
  approved_by text,
  approved_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rewrites_run ON public.listing_rewrites (run_id);
CREATE INDEX IF NOT EXISTS idx_rewrites_asin ON public.listing_rewrites (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_rewrites_tenant ON public.listing_rewrites (tenant_id);
CREATE INDEX IF NOT EXISTS idx_rewrites_snapshot ON public.listing_rewrites (base_snapshot_id);

ALTER TABLE public.customer_reviews_qa ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.review_friction_insights ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.query_intent_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fapat_attribute_patterns ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.lsgt_brand_graph_edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.semantic_embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.pecos_esci_scores ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.cosmo_relation_scores ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.rankformer_predictions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.rufus_rag_simulations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.listing_rewrites ENABLE ROW LEVEL SECURITY;
