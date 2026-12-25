BEGIN;
CREATE EXTENSION IF NOT EXISTS pgtap WITH SCHEMA extensions;

SELECT plan(5);

SELECT has_table('public', 'rank_samples', '12-hour rank samples table exists');

SELECT ok(
    (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.rank_samples'::regclass),
    'rank_samples has row level security enabled'
);

SELECT ok(
    NOT has_table_privilege('anon', 'public.rank_samples', 'SELECT')
    AND NOT has_table_privilege('authenticated', 'public.rank_samples', 'SELECT'),
    'anon and authenticated cannot read rank_samples'
);

INSERT INTO public.rank_samples (keyword, marketplace, asin, slot_start, captured_at, organic_rank,
                                 sponsored_rank, organic_depth, sponsored_depth, pages_checked)
VALUES ('Wooden Teether', 'US', 'B0DH4KZMP5', '2026-12-25 00:00+05:30', now(), 7, NULL, 48, 6, 1);

SELECT throws_ok(
    $$INSERT INTO public.rank_samples (keyword, marketplace, asin, slot_start, captured_at, organic_rank,
                                       sponsored_rank, organic_depth, sponsored_depth, pages_checked)
      VALUES ('wooden teether', 'US', 'B0DH4KZMP5', '2026-12-25 00:00+05:30', now(), 8, NULL, 48, 6, 1)$$,
    '23505',
    NULL,
    'one sample per keyword, ASIN and 12-hour slot (case-insensitive keyword)'
);

SELECT lives_ok(
    $$INSERT INTO public.rank_samples (keyword, marketplace, asin, slot_start, captured_at, organic_rank,
                                       sponsored_rank, organic_depth, sponsored_depth, pages_checked)
      VALUES ('wooden teether', 'US', 'B0DH4KZMP5', '2026-12-25 12:00+05:30', now(), 6, 3, 48, 6, 1)$$,
    'the next 12-hour slot is accepted'
);

SELECT * FROM finish();
ROLLBACK;
