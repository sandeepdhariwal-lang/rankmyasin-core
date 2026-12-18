BEGIN;
CREATE EXTENSION IF NOT EXISTS pgtap WITH SCHEMA extensions;

SELECT plan(9);

SELECT has_table('public', 'tracker_keyword_groups', 'keyword group table exists');
SELECT has_table('public', 'serp_import_result_rows', 'full organic result rows are persisted per import batch');
SELECT has_column('public', 'serp_import_result_rows', 'sponsored_rank', 'result rows preserve sponsored placement rank');
SELECT has_column('public', 'tracked_keywords', 'keyword_group_id', 'tracked keywords belong to a keyword group');
SELECT has_column('public', 'tracked_keywords', 'track_role', 'tracked keywords distinguish primary and competitor ASINs');

SELECT is(
    (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.tracker_keyword_groups'::regclass),
    true,
    'keyword groups have RLS enabled'
);

SELECT is(
    (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.serp_import_result_rows'::regclass),
    true,
    'organic result rows have RLS enabled'
);

INSERT INTO public.tracker_users(email) VALUES ('keyword-group-pgtap@example.invalid');
INSERT INTO public.tracked_asins(user_id, asin, marketplace)
SELECT id, 'B0PGTAP001', 'US' FROM public.tracker_users
WHERE email = 'keyword-group-pgtap@example.invalid';
INSERT INTO public.tracked_asins(user_id, asin, marketplace)
SELECT id, 'B0PGTAP002', 'US' FROM public.tracker_users
WHERE email = 'keyword-group-pgtap@example.invalid';

INSERT INTO public.tracker_keyword_groups(user_id, keyword, marketplace, search_depth, primary_tracked_asin_id)
SELECT u.id, 'wooden baby rattle', 'US', 2, a.id
FROM public.tracker_users u
JOIN public.tracked_asins a ON a.user_id = u.id AND a.asin = 'B0PGTAP001'
WHERE u.email = 'keyword-group-pgtap@example.invalid';

INSERT INTO public.tracked_keywords(tracked_asin_id, keyword, marketplace, keyword_group_id, track_role)
SELECT a.id, 'wooden baby rattle', 'US', g.id, 'primary'
FROM public.tracker_users u
JOIN public.tracked_asins a ON a.user_id = u.id AND a.asin = 'B0PGTAP001'
JOIN public.tracker_keyword_groups g ON g.user_id = u.id AND lower(g.keyword) = 'wooden baby rattle'
WHERE u.email = 'keyword-group-pgtap@example.invalid';

INSERT INTO public.tracked_keywords(tracked_asin_id, keyword, marketplace, keyword_group_id, track_role)
SELECT a.id, 'wooden baby rattle', 'US', g.id, 'competitor'
FROM public.tracker_users u
JOIN public.tracked_asins a ON a.user_id = u.id AND a.asin = 'B0PGTAP002'
JOIN public.tracker_keyword_groups g ON g.user_id = u.id AND lower(g.keyword) = 'wooden baby rattle'
WHERE u.email = 'keyword-group-pgtap@example.invalid';

SELECT is(
    (SELECT count(*)::integer
       FROM public.tracked_keywords tk
       JOIN public.tracker_keyword_groups g ON g.id = tk.keyword_group_id
      WHERE g.keyword = 'wooden baby rattle'),
    2,
    'one primary and one competitor can share a keyword group'
);

SELECT throws_ok(
    $$
        INSERT INTO public.tracked_keywords(
            tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
        )
        SELECT a.id, g.keyword, g.marketplace, g.id, 'primary'
        FROM public.tracker_users u
        JOIN public.tracked_asins a ON a.user_id = u.id AND a.asin = 'B0PGTAP002'
        JOIN public.tracker_keyword_groups g ON g.user_id = u.id
        WHERE u.email = 'keyword-group-pgtap@example.invalid'
    $$,
    '23514',
    'Only the designated primary ASIN can have primary role',
    'the group cannot acquire a second primary ASIN'
);

SELECT * FROM finish();
ROLLBACK;
