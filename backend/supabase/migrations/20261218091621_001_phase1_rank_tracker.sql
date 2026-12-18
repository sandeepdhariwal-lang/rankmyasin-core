BEGIN;

CREATE TABLE tracker_users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email TEXT NOT NULL UNIQUE,
    alerts_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT tracker_users_email_normalized
        CHECK (email = LOWER(BTRIM(email)) AND email <> '')
);

CREATE TABLE tracked_asins (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES tracker_users(id) ON DELETE CASCADE,
    asin TEXT NOT NULL,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('US', 'UK', 'DE', 'AU')),
    label TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT tracked_asins_asin_format CHECK (asin ~ '^[A-Z0-9]{10}$'),
    CONSTRAINT tracked_asins_user_asin_marketplace_unique UNIQUE (user_id, asin, marketplace),
    CONSTRAINT tracked_asins_id_marketplace_unique UNIQUE (id, marketplace)
);

CREATE INDEX idx_tracked_asins_user_id ON tracked_asins(user_id);

CREATE TABLE tracked_keywords (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tracked_asin_id UUID NOT NULL,
    keyword TEXT NOT NULL,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('US', 'UK', 'DE', 'AU')),
    status TEXT NOT NULL DEFAULT 'holding_strong'
        CHECK (status IN ('holding_strong', 'paying_twice', 'slipping')),
    last_organic_rank INTEGER,
    last_sponsored_rank INTEGER,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT tracked_keywords_parent_marketplace_fk
        FOREIGN KEY (tracked_asin_id, marketplace)
        REFERENCES tracked_asins(id, marketplace) ON DELETE CASCADE,
    CONSTRAINT tracked_keywords_keyword_not_empty CHECK (BTRIM(keyword) <> ''),
    CONSTRAINT tracked_keywords_organic_rank_positive
        CHECK (last_organic_rank IS NULL OR last_organic_rank > 0),
    CONSTRAINT tracked_keywords_sponsored_rank_positive
        CHECK (last_sponsored_rank IS NULL OR last_sponsored_rank > 0),
    CONSTRAINT tracked_keywords_asin_keyword_unique UNIQUE (tracked_asin_id, keyword)
);

CREATE INDEX idx_tracked_keywords_asin_id ON tracked_keywords(tracked_asin_id);
CREATE INDEX idx_tracked_keywords_status ON tracked_keywords(status);

CREATE TABLE public_serp_snapshots (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    keyword TEXT NOT NULL,
    marketplace TEXT NOT NULL CHECK (marketplace IN ('US', 'UK', 'DE', 'AU')),
    asin TEXT NOT NULL,
    organic_rank INTEGER,
    sponsored_rank INTEGER,
    captured_date DATE NOT NULL DEFAULT CURRENT_DATE,
    CONSTRAINT public_serp_snapshots_keyword_not_empty CHECK (BTRIM(keyword) <> ''),
    CONSTRAINT public_serp_snapshots_asin_format CHECK (asin ~ '^[A-Z0-9]{10}$'),
    CONSTRAINT public_serp_snapshots_organic_rank_positive
        CHECK (organic_rank IS NULL OR organic_rank > 0),
    CONSTRAINT public_serp_snapshots_sponsored_rank_positive
        CHECK (sponsored_rank IS NULL OR sponsored_rank > 0),
    CONSTRAINT public_serp_snapshots_unique_daily
        UNIQUE (keyword, marketplace, asin, captured_date)
);

CREATE INDEX idx_public_serp_keyword_marketplace_date
    ON public_serp_snapshots(keyword, marketplace, captured_date DESC);
CREATE INDEX idx_public_serp_asin_marketplace_date
    ON public_serp_snapshots(asin, marketplace, captured_date DESC);

CREATE OR REPLACE FUNCTION enforce_beta_keyword_limit()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE v_count INTEGER;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.tracked_asin_id IS DISTINCT FROM OLD.tracked_asin_id THEN
        PERFORM id FROM tracked_asins
         WHERE id IN (OLD.tracked_asin_id, NEW.tracked_asin_id)
         ORDER BY id FOR UPDATE;
    ELSE
        PERFORM id FROM tracked_asins
         WHERE id = NEW.tracked_asin_id FOR UPDATE;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Tracked ASIN does not exist'
            USING ERRCODE = 'foreign_key_violation';
    END IF;

    SELECT COUNT(*) INTO v_count
      FROM tracked_keywords
     WHERE tracked_asin_id = NEW.tracked_asin_id
       AND (TG_OP = 'INSERT' OR id <> NEW.id);

    IF v_count >= 10 THEN
        RAISE EXCEPTION 'Maximum of 10 keywords allowed per ASIN'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tracked_keywords_limit
BEFORE INSERT OR UPDATE OF tracked_asin_id ON tracked_keywords
FOR EACH ROW EXECUTE FUNCTION enforce_beta_keyword_limit();

CREATE OR REPLACE FUNCTION set_tracker_keyword_updated_at()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tracked_keywords_updated_at
BEFORE UPDATE ON tracked_keywords
FOR EACH ROW EXECUTE FUNCTION set_tracker_keyword_updated_at();

ALTER TABLE tracker_users ENABLE ROW LEVEL SECURITY;
ALTER TABLE tracked_asins ENABLE ROW LEVEL SECURITY;
ALTER TABLE tracked_keywords ENABLE ROW LEVEL SECURITY;
ALTER TABLE public_serp_snapshots ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE tracker_users, tracked_asins, tracked_keywords, public_serp_snapshots
FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE tracker_users, tracked_asins, tracked_keywords, public_serp_snapshots
TO service_role;

COMMIT;
