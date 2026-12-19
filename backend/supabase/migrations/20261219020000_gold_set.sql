-- Gold set: the brand owner's judgments of real search queries, and the engine's agreement with them.

CREATE TABLE IF NOT EXISTS public.gold_judgments (
  gold_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  batch smallint NOT NULL CHECK (batch >= 1),
  search_query text NOT NULL,
  fit char(1) NOT NULL CHECK (fit IN ('E', 'S', 'N')),
  need text CHECK (need IN ('mat', 'age', 'safe', 'gift', 'use', 'shape')),
  judged_by text NOT NULL,
  judged_at timestamptz NOT NULL,
  note text,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (asin_id, search_query)
);

CREATE TABLE IF NOT EXISTS public.gold_eval_runs (
  eval_id uuid NOT NULL DEFAULT extensions.uuid_generate_v4() PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  asin_id uuid NOT NULL REFERENCES public.asins(asin_id) ON DELETE CASCADE,
  pipeline_run_id uuid REFERENCES public.pipeline_runs(run_id) ON DELETE SET NULL,
  engine_release text NOT NULL,
  n_judged integer NOT NULL CHECK (n_judged >= 0),
  n_scored integer NOT NULL CHECK (n_scored >= 0 AND n_scored <= n_judged),
  n_agree integer NOT NULL CHECK (n_agree >= 0 AND n_agree <= n_scored),
  agreement numeric(4,3),
  result jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_gold_eval_runs_asin ON public.gold_eval_runs (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_gold_eval_runs_pipeline_run ON public.gold_eval_runs (pipeline_run_id);
CREATE INDEX IF NOT EXISTS idx_gold_judgments_tenant ON public.gold_judgments (tenant_id);
CREATE INDEX IF NOT EXISTS idx_gold_eval_runs_tenant ON public.gold_eval_runs (tenant_id);

ALTER TABLE public.gold_judgments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.gold_eval_runs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.gold_judgments, public.gold_eval_runs FROM anon, authenticated, service_role;
