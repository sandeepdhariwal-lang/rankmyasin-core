-- Keep crawled rank history permanently.
-- Ranks are stored by keyword, marketplace and ASIN, not by tracker, so removing or pausing a
-- tracker never removes them, and re-adding the tracker shows the full history again.
-- This guard also blocks DELETE and TRUNCATE on the rank tables, so nothing removes history by
-- accident. A deliberate cleanup must opt in inside its own transaction:
--   SET LOCAL rankmyasin.allow_rank_delete = 'on';

CREATE OR REPLACE FUNCTION public.keep_rank_history()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
  IF coalesce(current_setting('rankmyasin.allow_rank_delete', true), '') = 'on' THEN
    RETURN CASE WHEN TG_LEVEL = 'ROW' THEN OLD ELSE NULL END;
  END IF;
  RAISE EXCEPTION 'Rank history in %.% is kept permanently; % is not allowed', TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'insufficient_privilege',
          HINT = 'For a deliberate cleanup run SET LOCAL rankmyasin.allow_rank_delete = ''on'' in the same transaction.';
END;
$$;

REVOKE ALL ON FUNCTION public.keep_rank_history() FROM PUBLIC, anon, authenticated;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['serp_import_batches', 'serp_import_result_rows', 'public_serp_snapshots', 'rank_samples'] LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS keep_rank_history_delete ON public.%I', t);
    EXECUTE format('CREATE TRIGGER keep_rank_history_delete BEFORE DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.keep_rank_history()', t);
    EXECUTE format('DROP TRIGGER IF EXISTS keep_rank_history_truncate ON public.%I', t);
    EXECUTE format('CREATE TRIGGER keep_rank_history_truncate BEFORE TRUNCATE ON public.%I FOR EACH STATEMENT EXECUTE FUNCTION public.keep_rank_history()', t);
  END LOOP;
END;
$$;
