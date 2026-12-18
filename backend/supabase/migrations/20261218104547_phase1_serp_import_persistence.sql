BEGIN;

-- Preserve the provenance of pre-existing observations. The 70 QA rows in
-- production are synthetic fixtures; everything else predating this migration
-- is retained but explicitly marked unverified.
ALTER TABLE public.public_serp_snapshots
    ADD COLUMN source_type text NOT NULL DEFAULT 'legacy_unverified';

ALTER TABLE public.public_serp_snapshots
    ADD CONSTRAINT public_serp_snapshots_source_type_check
    CHECK (source_type IN ('manual_import', 'authorized_provider', 'synthetic_qa', 'legacy_unverified'));

UPDATE public.public_serp_snapshots
   SET source_type = 'synthetic_qa'
 WHERE keyword LIKE '[SYNTHETIC QA] %';

CREATE TABLE public.serp_import_batches (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    keyword text NOT NULL,
    marketplace text NOT NULL CHECK (marketplace IN ('US', 'UK', 'DE', 'AU')),
    captured_date date NOT NULL,
    captured_at timestamptz NOT NULL,
    source_type text NOT NULL DEFAULT 'manual_import'
        CHECK (source_type IN ('manual_import', 'authorized_provider')),
    source_reference text NOT NULL CHECK (btrim(source_reference) <> ''),
    search_location text NOT NULL CHECK (btrim(search_location) <> ''),
    language_code text NOT NULL CHECK (btrim(language_code) <> ''),
    device text NOT NULL CHECK (device IN ('desktop', 'mobile', 'tablet', 'unknown')),
    import_checksum text NOT NULL CHECK (import_checksum ~ '^[a-f0-9]{64}$'),
    organic_depth integer NOT NULL CHECK (organic_depth >= 0),
    pages_checked smallint[] NOT NULL
        CHECK (cardinality(pages_checked) BETWEEN 1 AND 2),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT serp_import_batches_keyword_not_empty CHECK (btrim(keyword) <> '')
);

-- Keywords are case-insensitive for tracking and deduplication.
CREATE UNIQUE INDEX serp_import_batches_unique_daily_ci
    ON public.serp_import_batches (lower(keyword), marketplace, captured_date);

ALTER TABLE public.public_serp_snapshots
    ADD COLUMN import_batch_id uuid
    REFERENCES public.serp_import_batches(id) ON DELETE RESTRICT;

CREATE INDEX idx_serp_import_batches_date
    ON public.serp_import_batches (marketplace, captured_date DESC);

CREATE INDEX idx_public_serp_source_date
    ON public.public_serp_snapshots (source_type, captured_date DESC);

ALTER TABLE public.serp_import_batches ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.serp_import_batches FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.serp_import_batches TO service_role;

COMMENT ON TABLE public.serp_import_batches IS
    'One provenance ledger row per keyword, marketplace and capture date. Manual imports are immutable and idempotent.';
COMMENT ON COLUMN public.public_serp_snapshots.source_type IS
    'manual_import, authorized_provider, synthetic_qa, or legacy_unverified; do not present synthetic or unverified rows as real ranks.';
COMMENT ON COLUMN public.public_serp_snapshots.import_batch_id IS
    'Links a rank observation to the import batch and its provenance metadata.';

COMMIT;
