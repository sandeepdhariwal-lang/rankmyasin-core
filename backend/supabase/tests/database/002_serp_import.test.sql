BEGIN;
CREATE EXTENSION IF NOT EXISTS pgtap WITH SCHEMA extensions;

SELECT plan(6);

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
       FROM pg_constraint
      WHERE conrelid = 'public.serp_import_batches'::regclass
        AND conname = 'serp_import_batches_unique_daily'
        AND contype = 'u'),
    1,
    'one import batch is enforced per keyword, marketplace and capture date'
);

SELECT * FROM finish();
ROLLBACK;
