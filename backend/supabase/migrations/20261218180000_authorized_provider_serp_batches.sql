BEGIN;

-- The original import ledger was manual-only. Permit the same immutable,
-- idempotent batch structure for observations acquired through an authorized
-- provider, while preserving the source distinction in both ledger and ranks.
ALTER TABLE public.serp_import_batches
    DROP CONSTRAINT IF EXISTS serp_import_batches_source_type_check;

ALTER TABLE public.serp_import_batches
    ADD CONSTRAINT serp_import_batches_source_type_check
    CHECK (source_type IN ('manual_import', 'authorized_provider'));

COMMENT ON COLUMN public.serp_import_batches.source_type IS
    'manual_import or authorized_provider; identifies how the SERP pages were acquired.';

COMMIT;
