-- Early rule checks (app/draft_checks.py, app/schema_cache.py). Nothing here changes a listing.
--
-- 1. product_type_schemas: Amazon's schema per product type and marketplace. A new row only when Amazon
--    changes it, with what changed and which of our listings that affects.
-- 2. amazon_rejected_phrases: wording Amazon has rejected, so the same phrase is caught while drafting.
CREATE TABLE IF NOT EXISTS public.product_type_schemas (
  schema_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id        uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  marketplace_id   text NOT NULL,
  product_type     text NOT NULL,
  amazon_version   text,                          -- productTypeVersion.version
  schema_hash      text NOT NULL,                 -- sha256 of the canonical schema
  schema           jsonb NOT NULL,
  changes          jsonb,                         -- against the previous row; NULL on the first
  affected         jsonb NOT NULL DEFAULT '[]'::jsonb,  -- our listings those changes touch
  is_current       boolean NOT NULL DEFAULT true,
  first_seen_at    timestamptz NOT NULL DEFAULT now(),
  last_checked_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS product_type_schemas_one_current
  ON public.product_type_schemas (tenant_id, marketplace_id, product_type) WHERE is_current;

CREATE TABLE IF NOT EXISTS public.amazon_rejected_phrases (
  tenant_id       uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
  marketplace_id  text NOT NULL,
  attribute       text NOT NULL,                  -- Amazon's attribute name, e.g. title_differentiation
  phrase          text NOT NULL,                  -- lowercase
  code            text NOT NULL,
  message         text NOT NULL,                  -- Amazon's own words
  first_seen_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, marketplace_id, attribute, phrase)
);

-- Start from the rejections already recorded on past changes.
INSERT INTO public.amazon_rejected_phrases (tenant_id, marketplace_id, attribute, phrase, code, message, first_seen_at, last_seen_at)
SELECT c.tenant_id, a.marketplace_id, attr.name, lower(btrim(p.phrase)), i.issue->>'code', min(i.issue->>'message'),
       min(c.created_at), max(c.created_at)
FROM public.listing_changes c
JOIN public.asins a USING (asin_id)
CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(c.preview_issues) = 'array' THEN c.preview_issues
                                             ELSE '[]'::jsonb END) AS i(issue)
CROSS JOIN LATERAL jsonb_array_elements_text(coalesce(i.issue->'attributeNames', '[]'::jsonb)) AS attr(name)
CROSS JOIN LATERAL regexp_split_to_table(substring(i.issue->>'message' FROM 'prohibited phrases? *\[([^]]+)\]'), ',') AS p(phrase)
WHERE i.issue->>'code' = '100473' AND btrim(p.phrase) <> ''
GROUP BY 1, 2, 3, 4, 5
ON CONFLICT DO NOTHING;

ALTER TABLE public.product_type_schemas    ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.amazon_rejected_phrases ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.product_type_schemas, public.amazon_rejected_phrases FROM anon, authenticated, service_role;
