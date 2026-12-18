BEGIN;

CREATE TABLE public.tracker_keyword_groups (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES public.tracker_users(id) ON DELETE CASCADE,
    keyword TEXT NOT NULL,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('US', 'UK', 'DE', 'AU')),
    search_depth SMALLINT NOT NULL DEFAULT 2 CHECK (search_depth IN (2, 5, 10)),
    primary_tracked_asin_id UUID NOT NULL REFERENCES public.tracked_asins(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT tracker_keyword_groups_keyword_not_empty CHECK (BTRIM(keyword) <> '')
);

CREATE UNIQUE INDEX tracker_keyword_groups_identity_ci
    ON public.tracker_keyword_groups(user_id, lower(keyword), marketplace);

ALTER TABLE public.tracked_keywords
    ADD COLUMN keyword_group_id UUID REFERENCES public.tracker_keyword_groups(id) ON DELETE CASCADE,
    ADD COLUMN track_role TEXT NOT NULL DEFAULT 'primary'
        CHECK (track_role IN ('primary', 'competitor'));

-- Backfill existing per-ASIN keyword rows into user-scoped groups.
-- The earliest tracked ASIN becomes the primary for each existing keyword.
WITH ranked AS (
    SELECT
        tk.id AS keyword_id,
        tk.tracked_asin_id,
        tk.keyword,
        tk.marketplace,
        ta.user_id,
        FIRST_VALUE(tk.tracked_asin_id) OVER (
            PARTITION BY ta.user_id, lower(tk.keyword), tk.marketplace
            ORDER BY ta.created_at, ta.asin
        ) AS primary_asin_id
    FROM public.tracked_keywords tk
    JOIN public.tracked_asins ta ON ta.id = tk.tracked_asin_id
),
group_sources AS (
    SELECT DISTINCT ON (user_id, lower(keyword), marketplace)
        user_id, keyword, marketplace, primary_asin_id
    FROM ranked
    ORDER BY user_id, lower(keyword), marketplace, keyword
)
INSERT INTO public.tracker_keyword_groups (
    user_id, keyword, marketplace, primary_tracked_asin_id
)
SELECT user_id, keyword, marketplace, primary_asin_id
FROM group_sources;

UPDATE public.tracked_keywords tk
SET
    keyword_group_id = g.id,
    track_role = CASE
        WHEN tk.tracked_asin_id = g.primary_tracked_asin_id THEN 'primary'
        ELSE 'competitor'
    END
FROM public.tracked_asins ta, public.tracker_keyword_groups g
WHERE ta.id = tk.tracked_asin_id
  AND g.user_id = ta.user_id
  AND lower(g.keyword) = lower(tk.keyword)
  AND g.marketplace = tk.marketplace;

ALTER TABLE public.tracked_keywords
    ALTER COLUMN keyword_group_id SET NOT NULL;

CREATE UNIQUE INDEX tracked_keywords_group_asin_unique
    ON public.tracked_keywords(keyword_group_id, tracked_asin_id);

CREATE UNIQUE INDEX tracked_keywords_one_primary_per_group
    ON public.tracked_keywords(keyword_group_id)
    WHERE track_role = 'primary';

CREATE INDEX tracked_keyword_groups_user_created
    ON public.tracker_keyword_groups(user_id, created_at DESC);

CREATE TABLE public.serp_import_result_rows (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    import_batch_id UUID NOT NULL REFERENCES public.serp_import_batches(id) ON DELETE CASCADE,
    asin TEXT NOT NULL CHECK (asin ~ '^[A-Z0-9]{10}$'),
    organic_rank INTEGER NOT NULL CHECK (organic_rank > 0),
    CONSTRAINT serp_import_result_rows_batch_asin_unique UNIQUE (import_batch_id, asin),
    CONSTRAINT serp_import_result_rows_batch_rank_unique UNIQUE (import_batch_id, organic_rank)
);

CREATE INDEX serp_import_result_rows_batch_rank
    ON public.serp_import_result_rows(import_batch_id, organic_rank);

CREATE OR REPLACE FUNCTION public.enforce_tracker_keyword_group_membership()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_group public.tracker_keyword_groups%ROWTYPE;
    v_member_user_id UUID;
    v_count INTEGER;
BEGIN
    SELECT * INTO v_group
    FROM public.tracker_keyword_groups
    WHERE id = NEW.keyword_group_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Keyword group does not exist'
            USING ERRCODE = 'foreign_key_violation';
    END IF;

    SELECT user_id INTO v_member_user_id
    FROM public.tracked_asins
    WHERE id = NEW.tracked_asin_id;

    IF NOT FOUND OR v_member_user_id <> v_group.user_id THEN
        RAISE EXCEPTION 'Tracked ASIN must belong to the keyword group owner'
            USING ERRCODE = 'check_violation';
    END IF;

    IF lower(NEW.keyword) <> lower(v_group.keyword)
       OR NEW.marketplace <> v_group.marketplace THEN
        RAISE EXCEPTION 'Tracked keyword identity must match its group'
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.track_role = 'primary' AND NEW.tracked_asin_id <> v_group.primary_tracked_asin_id THEN
        RAISE EXCEPTION 'Only the designated primary ASIN can have primary role'
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.track_role = 'competitor' AND NEW.tracked_asin_id = v_group.primary_tracked_asin_id THEN
        RAISE EXCEPTION 'The primary ASIN cannot also be a competitor'
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT COUNT(*) INTO v_count
    FROM public.tracked_keywords
    WHERE keyword_group_id = NEW.keyword_group_id
      AND (TG_OP = 'INSERT' OR id <> NEW.id);

    IF v_count >= 6 THEN
        RAISE EXCEPTION 'A keyword group supports one primary ASIN and up to five competitors'
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tracked_keyword_group_membership
BEFORE INSERT OR UPDATE OF tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
ON public.tracked_keywords
FOR EACH ROW
EXECUTE FUNCTION public.enforce_tracker_keyword_group_membership();

ALTER TABLE public.tracker_keyword_groups ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.serp_import_result_rows ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.tracker_keyword_groups, public.serp_import_result_rows
FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.tracker_keyword_groups, public.serp_import_result_rows
TO service_role;

REVOKE ALL ON FUNCTION public.enforce_tracker_keyword_group_membership()
FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.enforce_tracker_keyword_group_membership()
TO service_role;

COMMIT;
