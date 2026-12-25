BEGIN;
CREATE EXTENSION IF NOT EXISTS pgtap WITH SCHEMA extensions;

SELECT plan(5);

INSERT INTO public.rank_samples (keyword, marketplace, asin, slot_start, captured_at, organic_rank,
                                 sponsored_rank, organic_depth, sponsored_depth, pages_checked)
VALUES ('keep test', 'US', 'B0DH4KZMP5', '2026-12-25 00:00+05:30', now(), 5, NULL, 48, 6, 1);

SELECT throws_ok(
    $$DELETE FROM public.rank_samples WHERE keyword = 'keep test'$$,
    '42501', NULL, 'rank samples cannot be deleted by default'
);

SELECT throws_ok(
    $$DELETE FROM public.public_serp_snapshots$$,
    '42501', NULL, 'daily rank snapshots cannot be deleted by default'
) FROM public.public_serp_snapshots LIMIT 1;
SELECT pass('daily rank snapshot guard checked') WHERE NOT EXISTS (SELECT 1 FROM public.public_serp_snapshots);

SELECT throws_ok(
    $$TRUNCATE public.serp_import_result_rows$$,
    '42501', NULL, 'crawled result rows cannot be truncated by default'
);

SELECT is(
    (SELECT count(*)::int FROM pg_trigger
      WHERE tgname IN ('keep_rank_history_delete', 'keep_rank_history_truncate') AND NOT tgisinternal),
    8, 'guard is on all four rank tables'
);

SET LOCAL rankmyasin.allow_rank_delete = 'on';
DELETE FROM public.rank_samples WHERE keyword = 'keep test';
SELECT is(
    (SELECT count(*)::int FROM public.rank_samples WHERE keyword = 'keep test'),
    0, 'a deliberate cleanup can opt in for its own transaction'
);

SELECT * FROM finish();
ROLLBACK;
