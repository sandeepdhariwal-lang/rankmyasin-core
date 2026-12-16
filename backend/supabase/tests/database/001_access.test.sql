-- Access rules that production relies on. Runs with `supabase test db`.
-- The backend connects as postgres; the browser-facing API roles must not
-- reach any table in public, and every table keeps row level security on.
begin;
create extension if not exists pgtap with schema extensions;

select plan(4);

select is(
  (select count(*)::int from pg_tables
    where schemaname = 'public' and not rowsecurity),
  0,
  'every table in public has row level security on'
);

select is(
  (select count(*)::int from pg_class c
     join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind in ('r', 'v', 'm', 'p')
      and has_table_privilege('anon', c.oid, 'SELECT')),
  0,
  'anon cannot read any table or view in public'
);

select is(
  (select count(*)::int from pg_class c
     join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind in ('r', 'v', 'm', 'p')
      and (has_table_privilege('authenticated', c.oid, 'SELECT')
        or has_table_privilege('authenticated', c.oid, 'INSERT')
        or has_table_privilege('authenticated', c.oid, 'UPDATE')
        or has_table_privilege('authenticated', c.oid, 'DELETE'))),
  0,
  'authenticated cannot read or write any table or view in public'
);

set local role anon;
select throws_ok(
  'select 1 from public.tenants limit 1',
  '42501',
  null,
  'anon gets permission denied on tenants'
);
reset role;

select * from finish();
rollback;
