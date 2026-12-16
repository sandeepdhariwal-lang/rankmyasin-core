-- Change ledger for listing edits pushed to Amazon through the Listings Items API.
-- One row per proposed change. Flow: draft -> previewed (Amazon VALIDATION_PREVIEW, nothing
-- changes on Amazon) -> submitted (live patch after a named person approves) -> verified or
-- mismatch (read back from Amazon). applied_at is the date later before/after comparisons use.
CREATE TABLE IF NOT EXISTS public.listing_changes (
  change_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id       uuid NOT NULL REFERENCES public.tenants(tenant_id),
  asin_id         uuid NOT NULL REFERENCES public.asins(asin_id),
  sku             text,
  product_type    text,
  status          text NOT NULL DEFAULT 'draft'
                  CHECK (status IN ('draft', 'previewed', 'preview_failed', 'submitted', 'rejected',
                                    'verified', 'mismatch')),
  proposed        jsonb NOT NULL,          -- the edit, in our field names (title, bullets, ...)
  before_values   jsonb,                   -- the same fields as Amazon held them before
  patches         jsonb,                   -- the JSON Patch body sent to Amazon
  preview_issues  jsonb,                   -- issues Amazon returned in VALIDATION_PREVIEW
  submit_response jsonb,                   -- status, submissionId and issues of the live patch
  readback        jsonb,                   -- per-field comparison after the live patch
  note            text,
  approved_by     text,
  approved_at     timestamptz,
  applied_at      timestamptz,
  verified_at     timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS listing_changes_asin_idx ON public.listing_changes (asin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS listing_changes_tenant_idx ON public.listing_changes (tenant_id);
ALTER TABLE public.listing_changes ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.listing_changes FROM anon, authenticated, service_role;
