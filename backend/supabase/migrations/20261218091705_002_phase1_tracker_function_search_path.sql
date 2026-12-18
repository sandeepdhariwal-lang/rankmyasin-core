CREATE OR REPLACE FUNCTION public.enforce_beta_keyword_limit()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE v_count INTEGER;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.tracked_asin_id IS DISTINCT FROM OLD.tracked_asin_id THEN
        PERFORM id FROM public.tracked_asins
         WHERE id IN (OLD.tracked_asin_id, NEW.tracked_asin_id)
         ORDER BY id FOR UPDATE;
    ELSE
        PERFORM id FROM public.tracked_asins
         WHERE id = NEW.tracked_asin_id FOR UPDATE;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Tracked ASIN does not exist'
            USING ERRCODE = 'foreign_key_violation';
    END IF;

    SELECT COUNT(*) INTO v_count
      FROM public.tracked_keywords
     WHERE tracked_asin_id = NEW.tracked_asin_id
       AND (TG_OP = 'INSERT' OR id <> NEW.id);

    IF v_count >= 10 THEN
        RAISE EXCEPTION 'Maximum of 10 keywords allowed per ASIN'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.set_tracker_keyword_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$;
