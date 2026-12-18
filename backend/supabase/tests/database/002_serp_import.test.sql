BEGIN;
CREATE EXTENSION IF NOT EXISTS pgtap WITH SCHEMA extensions;

SELECT plan(7);

SELECT has_table(
    'public',
    'serp_import_batches',
    'manual SERP batch provenance table exists'
);

SELECT has_column(
    'public',
    'serp_import_batches',
    'import_checksum',
    'each import batch has a checksum'
);

SELECT has_column(
    'public',
    'serp_import_batches',
    'sponsored_depth',
    'each import batch records sponsored-result depth'
);

SELECT has_column(
    'public',
    'public_serp_snapshots',
    'source_type',
    'each snapshot has a provenance classification'
);

SELECT has_column(
    'public',
    'public_serp_snapshots',
    'import_batch_id',
    'each imported snapshot can reference its batch'
);

SELECT is(
    (SELECT relrowsecurity
       FROM pg_class
      WHERE oid = 'public.serp_import_batches'::regclass),
    true,
    'SERP import batch table has RLS enabled'
);

SELECT is(
    (SELECT count(*)::integer
       FROM pg_indexes
      WHERE schemaname = 'public'
        AND tablename = 'serp_import_batches'
        AND indexname = 'serp_import_batches_unique_daily_ci'),
    1,
    'one import batch is enforced per case-insensitive keyword, marketplace and capture date'
);

SELECT * FROM finish();
ROLLBACK;
