-- Truth gate and experiment ledger (IntentGraph v0.2, agreed 17 Dec 2026 after the process audit).
--
-- 1. seller_fact_sheets / seller_fact_lines: the seller's confirmed facts, versioned. A new version is a
--    new sheet; lines are never edited in place. Exactly one current sheet per ASIN.
-- 2. intentgraph_runs: the saved IntentGraph output per ASIN per run. Ratios the engine cannot ground yet
--    (node baseline, PPC drag) stay NULL rather than being invented.
-- 3. change_claims: every claim in a proposed change, the fact lines it rests on, and its verdict. All
--    verdicts are stored, including rejected ones; only the push requires every claim to be ENTAILED.
-- 4. listing_changes gains the run, the fact sheet, the experiment status and a lock that allows at most
--    one open experiment per ASIN.
-- 5. asin_freezes: no push while a freeze is active (the 17-30 Dec measurement window, and 14 days after
--    each push).

CREATE TABLE IF NOT EXISTS public.seller_fact_sheets (
  fact_sheet_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id        uuid NOT NULL REFERENCES public.asins(asin_id),
  version        int  NOT NULL CHECK (version >= 1),
  version_hash   text NOT NULL,                 -- sha256 of the ordered lines
  confirmed_by   text NOT NULL,
  confirmed_at   timestamptz NOT NULL,
  open_questions jsonb NOT NULL DEFAULT '[]'::jsonb,
  is_current     boolean NOT NULL DEFAULT true,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (asin_id, version),
  UNIQUE (asin_id, version_hash)
);
CREATE UNIQUE INDEX IF NOT EXISTS seller_fact_sheets_one_current
  ON public.seller_fact_sheets (asin_id) WHERE is_current;

CREATE TABLE IF NOT EXISTS public.seller_fact_lines (
  fact_sheet_id  uuid NOT NULL REFERENCES public.seller_fact_sheets(fact_sheet_id) ON DELETE CASCADE,
  line_key       text NOT NULL CHECK (line_key ~ '^F[0-9]{2,3}$'),   -- F01, F02 ... stable within a sheet
  intent_relation text,                                               -- COSMO-style relation, e.g. used_for_audience
  claim_text     text NOT NULL,
  evidence_type  text NOT NULL CHECK (evidence_type IN ('LAB_CERT', 'SPEC_SHEET', 'PACKAGING', 'SELLER_ATTESTED')),
  evidence_ref   text,                                                -- e.g. lab report number or file name
  is_negative    boolean NOT NULL DEFAULT false,                      -- true = the product does NOT have this trait
  PRIMARY KEY (fact_sheet_id, line_key)
);

CREATE TABLE IF NOT EXISTS public.intentgraph_runs (
  run_id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id                 uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id                   uuid NOT NULL REFERENCES public.asins(asin_id),
  fact_sheet_id             uuid REFERENCES public.seller_fact_sheets(fact_sheet_id),
  engine_release            text NOT NULL,
  product_type              text,
  sqp_weeks_loaded          int  NOT NULL CHECK (sqp_weeks_loaded >= 0),
  sqp_first_week            date,
  sqp_last_week             date,
  fact_to_schema_exposed    int,
  fact_to_schema_total      int,
  node_baseline_avg_exposed numeric(8,4),
  grounded_funnel_yield     numeric(8,4),
  ungrounded_funnel_yield   numeric(8,4),
  preventable_ppc_drag_pct  numeric(6,4),
  graph_payload             jsonb NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS intentgraph_runs_asin_idx ON public.intentgraph_runs (asin_id, created_at DESC);

ALTER TABLE public.listing_changes
  ADD COLUMN IF NOT EXISTS run_id uuid REFERENCES public.intentgraph_runs(run_id),
  ADD COLUMN IF NOT EXISTS fact_sheet_id uuid REFERENCES public.seller_fact_sheets(fact_sheet_id),
  ADD COLUMN IF NOT EXISTS experiment_status text NOT NULL DEFAULT 'PENDING_APPROVAL',
  ADD COLUMN IF NOT EXISTS measured_with_change_id uuid REFERENCES public.listing_changes(change_id),
  ADD COLUMN IF NOT EXISTS freeze_until timestamptz;

ALTER TABLE public.listing_changes DROP CONSTRAINT IF EXISTS listing_changes_status_check;
ALTER TABLE public.listing_changes ADD CONSTRAINT listing_changes_status_check
  CHECK (status IN ('draft', 'previewed', 'preview_failed', 'truth_blocked', 'discarded', 'submitted',
                    'rejected', 'verified', 'mismatch'));
ALTER TABLE public.listing_changes DROP CONSTRAINT IF EXISTS listing_changes_experiment_status_check;
ALTER TABLE public.listing_changes ADD CONSTRAINT listing_changes_experiment_status_check
  CHECK (experiment_status IN ('PENDING_APPROVAL', 'ACTIVE_MEASURING', 'VALIDATED_WIN', 'NEUTRAL',
                               'REGRESSION', 'ROLLED_BACK', 'NOT_PUSHED', 'MEASURED_WITH'));
ALTER TABLE public.listing_changes DROP CONSTRAINT IF EXISTS listing_changes_pushed_needs_approval;
ALTER TABLE public.listing_changes ADD CONSTRAINT listing_changes_pushed_needs_approval
  CHECK (applied_at IS NULL OR (approved_by IS NOT NULL AND approved_at IS NOT NULL AND patches IS NOT NULL));

CREATE TABLE IF NOT EXISTS public.change_claims (
  claim_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  change_id     uuid NOT NULL REFERENCES public.listing_changes(change_id) ON DELETE CASCADE,
  field         text NOT NULL,
  claim_text    text NOT NULL,
  fact_sheet_id uuid REFERENCES public.seller_fact_sheets(fact_sheet_id),
  line_keys     text[] NOT NULL DEFAULT '{}',
  verdict       text NOT NULL CHECK (verdict IN ('ENTAILED', 'NEUTRAL', 'CONTRADICTED')),
  verdict_by    text NOT NULL,            -- the person or model that judged it
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS change_claims_change_idx ON public.change_claims (change_id);

CREATE TABLE IF NOT EXISTS public.asin_freezes (
  freeze_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id       uuid NOT NULL REFERENCES public.asins(asin_id),
  freeze_from   timestamptz NOT NULL DEFAULT now(),
  freeze_until  timestamptz NOT NULL,
  reason        text NOT NULL,
  change_id     uuid REFERENCES public.listing_changes(change_id),
  created_at    timestamptz NOT NULL DEFAULT now(),
  CHECK (freeze_until > freeze_from)
);
CREATE INDEX IF NOT EXISTS asin_freezes_asin_idx ON public.asin_freezes (asin_id, freeze_until DESC);

-- Backfill the four existing changes before the lock is created.
UPDATE public.listing_changes SET experiment_status = 'NOT_PUSHED' WHERE applied_at IS NULL;
UPDATE public.listing_changes SET experiment_status = 'ACTIVE_MEASURING', freeze_until = '2026-12-30 18:30:00+00'
  WHERE change_id IN ('59c2a548-1778-44a4-9bef-cee193135989', 'cbce6da7-0b95-42a2-816e-a60ad33fbfa4');
-- The first tambourine change went live 45 minutes before cbce6da7, so the two are measured together.
UPDATE public.listing_changes SET experiment_status = 'MEASURED_WITH',
       measured_with_change_id = 'cbce6da7-0b95-42a2-816e-a60ad33fbfa4', freeze_until = '2026-12-30 18:30:00+00'
  WHERE change_id = '055f30ce-dd70-4aee-beab-947a579e78ba';

-- At most one open experiment per ASIN.
CREATE UNIQUE INDEX IF NOT EXISTS listing_changes_one_open_experiment
  ON public.listing_changes (asin_id) WHERE experiment_status IN ('PENDING_APPROVAL', 'ACTIVE_MEASURING');

-- The measurement freeze Sandeep set on 17 Dec: Flower and tambourine, through 30 Dec (IST).
INSERT INTO public.asin_freezes (tenant_id, asin_id, freeze_from, freeze_until, reason)
SELECT a.tenant_id, a.asin_id, '2026-12-16 18:30:00+00', '2026-12-30 18:30:00+00',
       'Measurement window for the 16 Dec pushes (approved by Sandeep, 17 Dec)'
FROM public.asins a
WHERE a.asin IN ('B0DH4KZMP5', 'B0HKMRS71L')
  AND NOT EXISTS (SELECT 1 FROM public.asin_freezes f WHERE f.asin_id = a.asin_id
                    AND f.freeze_until = '2026-12-30 18:30:00+00');

ALTER TABLE public.seller_fact_sheets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.seller_fact_lines  ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.intentgraph_runs   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.change_claims      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.asin_freezes       ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.seller_fact_sheets, public.seller_fact_lines, public.intentgraph_runs,
              public.change_claims, public.asin_freezes FROM anon, authenticated, service_role;
