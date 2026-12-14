-- Removes every row written by fixture-mode smoke tests. Keeps the HippoToys tenant and its 5 ASINs.
-- Run before switching to LLM_MODE=live / INGEST_MODE=sp_api so fixture data never mixes with real data.
BEGIN;
CREATE TEMP TABLE smoke_runs ON COMMIT DROP AS
  SELECT run_id FROM public.pipeline_runs WHERE triggered_by = 'smoke_test';

DELETE FROM public.listing_rewrites        WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.rufus_rag_simulations   WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.rankformer_predictions  WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.cosmo_relation_scores   WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.pecos_esci_scores       WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.lsgt_brand_graph_edges  WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.fapat_attribute_patterns WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.review_friction_insights WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.extracted_entities      WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.lexical_lint_results    WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.llm_call_logs           WHERE run_id IN (SELECT run_id FROM smoke_runs);
DELETE FROM public.pipeline_runs           WHERE run_id IN (SELECT run_id FROM smoke_runs);

-- fixture inputs
DELETE FROM public.pdp_snapshots       WHERE source_type = 'fixture';
DELETE FROM public.customer_reviews_qa WHERE external_id LIKE 'R-FX-%' OR external_id LIKE 'Q-FX-%';
DELETE FROM public.serp_snapshots      WHERE top_competitors::text LIKE '%B0FIXCMP%';
DELETE FROM public.query_intent_cache  WHERE model_name LIKE 'fixture/%';
DELETE FROM public.semantic_embeddings WHERE model_name LIKE 'fixture/%';
-- fixture SQP / traffic weeks (2026-11-29 and 2026-12-06). Real SP-API data for these
-- weeks would be overwritten by the next ingest anyway; delete only if not yet ingested live.
DELETE FROM public.sp_api_sqp_weekly     WHERE week_start_date IN ('2026-11-29', '2026-12-06')
  AND NOT EXISTS (SELECT 1 FROM public.pipeline_runs WHERE triggered_by <> 'smoke_test');
DELETE FROM public.sp_api_traffic_weekly WHERE week_start_date IN ('2026-11-29', '2026-12-06')
  AND NOT EXISTS (SELECT 1 FROM public.pipeline_runs WHERE triggered_by <> 'smoke_test');
COMMIT;
