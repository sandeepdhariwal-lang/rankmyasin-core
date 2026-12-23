-- Learning loop: one row per weekly batch. The engine's answers are stored in items when the batch opens,
-- before the owner judges it, so the score on it is a fair test. Nothing here changes a listing.
CREATE TABLE IF NOT EXISTS public.learning_cycles (
  cycle_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id         uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  pipeline_run_id uuid REFERENCES public.pipeline_runs(run_id) ON DELETE SET NULL,
  batch           smallint NOT NULL CHECK (batch >= 1),
  status          text NOT NULL DEFAULT 'awaiting_judgments' CHECK (status IN ('awaiting_judgments', 'scored')),
  engine_release  text NOT NULL,
  engine_commit   text,                          -- git commit that made the predictions
  items           jsonb NOT NULL,                -- [{search_query, pick, engine_fit, fit_reason, ...}]
  result          jsonb,                         -- fair test, regressions, misses, listing outcomes
  opened_at       timestamptz NOT NULL DEFAULT now(),
  scored_at       timestamptz,
  UNIQUE (asin_id, batch),
  CHECK ((status = 'scored') = (scored_at IS NOT NULL AND result IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS learning_cycles_one_open
  ON public.learning_cycles (asin_id) WHERE status = 'awaiting_judgments';
CREATE INDEX IF NOT EXISTS idx_learning_cycles_tenant ON public.learning_cycles (tenant_id);
CREATE INDEX IF NOT EXISTS idx_learning_cycles_pipeline_run ON public.learning_cycles (pipeline_run_id);

ALTER TABLE public.learning_cycles ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.learning_cycles FROM anon, authenticated, service_role;
