-- Seed for local, CI and preview databases only (never production): the HippoToys tenant
-- and its 5 monitored ASINs, as in sql/002_seed_hippotoys.sql. The smoke tests need them.

WITH t AS (
  INSERT INTO public.tenants (brand_name, plan_tier)
  SELECT 'HippoToys', 'internal_pro'
  WHERE NOT EXISTS (SELECT 1 FROM public.tenants WHERE brand_name = 'HippoToys')
  RETURNING tenant_id
), tid AS (
  SELECT tenant_id FROM t
  UNION ALL
  SELECT tenant_id FROM public.tenants WHERE brand_name = 'HippoToys'
  LIMIT 1
)
INSERT INTO public.asins (tenant_id, asin, marketplace_id, product_group, is_monitored)
SELECT tid.tenant_id, v.asin, 'ATVPDKIKX0DER', v.product_group, true
FROM tid
CROSS JOIN (VALUES
  ('B0DH4KZMP5', 'Baby Teether'),
  ('B0DH4HZN2Z', NULL),
  ('B0DH4K3G2B', NULL),
  ('B0DH4LSX6C', NULL),
  ('B0CD42KQ3K', NULL)
) AS v(asin, product_group)
ON CONFLICT (tenant_id, asin, marketplace_id) DO NOTHING;
