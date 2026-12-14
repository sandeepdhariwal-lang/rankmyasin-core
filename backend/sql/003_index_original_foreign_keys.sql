-- Migration 003 (applied to intentgraph-prod as "index_original_foreign_keys"):
-- covering indexes for the 13 foreign keys on the original tables flagged by Supabase's advisor.
CREATE INDEX IF NOT EXISTS idx_extracted_entities_asin_id     ON public.extracted_entities (asin_id);
CREATE INDEX IF NOT EXISTS idx_extracted_entities_run_id      ON public.extracted_entities (run_id);
CREATE INDEX IF NOT EXISTS idx_extracted_entities_snapshot_id ON public.extracted_entities (snapshot_id);
CREATE INDEX IF NOT EXISTS idx_lexical_lint_results_run_id      ON public.lexical_lint_results (run_id);
CREATE INDEX IF NOT EXISTS idx_lexical_lint_results_snapshot_id ON public.lexical_lint_results (snapshot_id);
CREATE INDEX IF NOT EXISTS idx_llm_call_logs_run_id    ON public.llm_call_logs (run_id);
CREATE INDEX IF NOT EXISTS idx_llm_call_logs_tenant_id ON public.llm_call_logs (tenant_id);
CREATE INDEX IF NOT EXISTS idx_pdp_snapshots_tenant_id ON public.pdp_snapshots (tenant_id);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_tenant_id ON public.pipeline_runs (tenant_id);
CREATE INDEX IF NOT EXISTS idx_serp_snapshots_asin_id   ON public.serp_snapshots (asin_id);
CREATE INDEX IF NOT EXISTS idx_serp_snapshots_tenant_id ON public.serp_snapshots (tenant_id);
CREATE INDEX IF NOT EXISTS idx_sp_api_sqp_weekly_tenant_id     ON public.sp_api_sqp_weekly (tenant_id);
CREATE INDEX IF NOT EXISTS idx_sp_api_traffic_weekly_tenant_id ON public.sp_api_traffic_weekly (tenant_id);
