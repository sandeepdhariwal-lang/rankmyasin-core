BEGIN;

-- Manual/import-first observations now preserve independent organic and sponsored ranks.
ALTER TABLE public.serp_import_batches
    ADD COLUMN sponsored_depth integer NOT NULL DEFAULT 0
    CHECK (sponsored_depth >= 0);

ALTER TABLE public.serp_import_result_rows
    ALTER COLUMN organic_rank DROP NOT NULL,
    ADD COLUMN sponsored_rank integer
    CHECK (sponsored_rank IS NULL OR sponsored_rank > 0);

ALTER TABLE public.serp_import_result_rows
    DROP CONSTRAINT IF EXISTS serp_import_result_rows_batch_rank_unique;

CREATE UNIQUE INDEX serp_import_result_rows_batch_organic_rank_unique
    ON public.serp_import_result_rows (import_batch_id, organic_rank)
    WHERE organic_rank IS NOT NULL;

CREATE UNIQUE INDEX serp_import_result_rows_batch_sponsored_rank_unique
    ON public.serp_import_result_rows (import_batch_id, sponsored_rank)
    WHERE sponsored_rank IS NOT NULL;

COMMENT ON COLUMN public.serp_import_batches.sponsored_depth IS
    'Count of unique sponsored ASINs observed in the complete pages for this import.';
COMMENT ON COLUMN public.serp_import_result_rows.organic_rank IS
    'One-based rank among unique organic ASINs only; NULL when the ASIN was not observed organically.';
COMMENT ON COLUMN public.serp_import_result_rows.sponsored_rank IS
    'One-based rank among unique sponsored ASINs only; NULL when the ASIN was not observed in sponsored placement.';

COMMIT;
