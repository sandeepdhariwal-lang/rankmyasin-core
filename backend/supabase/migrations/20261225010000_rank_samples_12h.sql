BEGIN;

-- Intraday rank samples from the tracker service's scheduled crawl (every 12 hours).
-- Additive: the daily rank history (serp_import_batches / public_serp_snapshots),
-- the one-per-day keys and the status classifier are unchanged. One row per tracked
-- ASIN per keyword per 12-hour slot; slot_start is the slot's start (00:00 or 12:00
-- in the tracker's BEAT_TIMEZONE), stored as timestamptz.
CREATE TABLE public.rank_samples (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    keyword text NOT NULL CHECK (length(btrim(keyword)) BETWEEN 1 AND 300),
    marketplace text NOT NULL CHECK (marketplace IN ('US', 'UK', 'DE', 'AU')),
    asin text NOT NULL CHECK (asin ~ '^[A-Z0-9]{10}$'),
    slot_start timestamptz NOT NULL,
    captured_at timestamptz NOT NULL,
    organic_rank integer CHECK (organic_rank IS NULL OR organic_rank > 0),
    sponsored_rank integer CHECK (sponsored_rank IS NULL OR sponsored_rank > 0),
    organic_depth integer NOT NULL CHECK (organic_depth >= 0),
    sponsored_depth integer NOT NULL CHECK (sponsored_depth >= 0),
    pages_checked smallint NOT NULL CHECK (pages_checked BETWEEN 1 AND 2),
    provider text NOT NULL DEFAULT 'crawlbase',
    request_ids text[] NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX rank_samples_unique_slot_ci
    ON public.rank_samples (lower(keyword), marketplace, asin, slot_start);

CREATE INDEX rank_samples_asin_recent
    ON public.rank_samples (asin, marketplace, captured_at DESC);

COMMENT ON TABLE public.rank_samples IS
    'Intraday (12-hour) rank samples from the tracker service. Not part of the daily rank history or status classification.';
COMMENT ON COLUMN public.rank_samples.organic_rank IS
    'One-based rank among unique organic ASINs; NULL when not observed organically in the checked pages.';
COMMENT ON COLUMN public.rank_samples.sponsored_rank IS
    'One-based rank among unique sponsored ASINs; NULL when not observed in sponsored placement.';

ALTER TABLE public.rank_samples ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.rank_samples FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.rank_samples TO service_role;

COMMIT;
