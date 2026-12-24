-- Amazon Ads search terms and advertised products per Sunday-Saturday week (read-only reports), and the
-- paid vs organic click split next to Search Query Performance.
CREATE TABLE IF NOT EXISTS public.ads_search_term_weekly (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
    profile_id bigint NOT NULL,
    week_start_date date NOT NULL,
    search_term text NOT NULL,
    campaign_id text NOT NULL DEFAULT '',
    ad_group_id text NOT NULL DEFAULT '',
    keyword text NOT NULL DEFAULT '',
    match_type text NOT NULL DEFAULT '',
    impressions integer NOT NULL DEFAULT 0,
    clicks integer NOT NULL DEFAULT 0,
    cost numeric(12,2) NOT NULL DEFAULT 0,
    purchases_7d integer NOT NULL DEFAULT 0,
    sales_7d numeric(12,2) NOT NULL DEFAULT 0,
    units_7d integer NOT NULL DEFAULT 0,
    report_id text,
    loaded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ads_st_week ON public.ads_search_term_weekly (tenant_id, week_start_date, search_term);
CREATE INDEX IF NOT EXISTS idx_ads_st_adgroup ON public.ads_search_term_weekly (tenant_id, week_start_date, ad_group_id);

CREATE TABLE IF NOT EXISTS public.ads_advertised_product_weekly (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES public.tenants(tenant_id) ON DELETE CASCADE,
    profile_id bigint NOT NULL,
    week_start_date date NOT NULL,
    advertised_asin text NOT NULL,
    advertised_sku text NOT NULL DEFAULT '',
    campaign_id text NOT NULL DEFAULT '',
    ad_group_id text NOT NULL DEFAULT '',
    impressions integer NOT NULL DEFAULT 0,
    clicks integer NOT NULL DEFAULT 0,
    cost numeric(12,2) NOT NULL DEFAULT 0,
    purchases_7d integer NOT NULL DEFAULT 0,
    sales_7d numeric(12,2) NOT NULL DEFAULT 0,
    units_7d integer NOT NULL DEFAULT 0,
    report_id text,
    loaded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ads_ap_week ON public.ads_advertised_product_weekly (tenant_id, week_start_date, ad_group_id);
CREATE INDEX IF NOT EXISTS idx_ads_ap_asin ON public.ads_advertised_product_weekly (tenant_id, advertised_asin, week_start_date);

ALTER TABLE public.ads_search_term_weekly ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ads_advertised_product_weekly ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.ads_search_term_weekly FROM anon, authenticated, service_role;
REVOKE ALL ON public.ads_advertised_product_weekly FROM anon, authenticated, service_role;

-- Paid clicks count only from ad groups that advertise exactly one ASIN; clicks from ad groups with several
-- ASINs can't be attributed and are shown separately.
CREATE OR REPLACE VIEW public.ads_paid_organic_weekly WITH (security_invoker = true) AS
WITH ag AS (
    SELECT tenant_id, week_start_date, ad_group_id, array_agg(DISTINCT advertised_asin) AS asins
    FROM public.ads_advertised_product_weekly GROUP BY 1, 2, 3
), st AS (
    SELECT s.tenant_id, s.week_start_date, s.search_term, ag.asins, sum(s.clicks) AS clicks,
           sum(s.purchases_7d) AS purchases, sum(s.cost) AS cost, sum(s.impressions) AS impressions
    FROM public.ads_search_term_weekly s
    JOIN ag ON ag.tenant_id = s.tenant_id AND ag.week_start_date = s.week_start_date AND ag.ad_group_id = s.ad_group_id
    GROUP BY 1, 2, 3, 4
), paid AS (
    SELECT tenant_id, week_start_date, search_term, asins[1] AS asin, sum(clicks) AS clicks,
           sum(purchases) AS purchases, sum(cost) AS cost, sum(impressions) AS impressions
    FROM st WHERE cardinality(asins) = 1 GROUP BY 1, 2, 3, 4
), shared AS (
    SELECT st.tenant_id, st.week_start_date, st.search_term, a.asin, sum(st.clicks) AS clicks
    FROM st CROSS JOIN LATERAL unnest(st.asins) AS a(asin)
    WHERE cardinality(st.asins) > 1 GROUP BY 1, 2, 3, 4
)
SELECT q.tenant_id, q.week_start_date, a.asin, q.search_query,
       q.asin_impressions AS sqp_impressions, q.asin_clicks AS sqp_clicks, q.asin_purchases AS sqp_purchases,
       coalesce(p.impressions, 0) AS paid_impressions, coalesce(p.clicks, 0) AS paid_clicks,
       coalesce(p.purchases, 0) AS paid_purchases_7d, coalesce(p.cost, 0) AS paid_cost,
       coalesce(sh.clicks, 0) AS shared_ad_group_clicks,
       greatest(coalesce(q.asin_clicks, 0) - coalesce(p.clicks, 0), 0) AS organic_clicks_est
FROM public.sp_api_sqp_weekly q
JOIN public.asins a ON a.asin_id = q.asin_id
LEFT JOIN paid p ON p.tenant_id = q.tenant_id AND p.week_start_date = q.week_start_date
                AND p.search_term = lower(q.search_query) AND p.asin = a.asin
LEFT JOIN shared sh ON sh.tenant_id = q.tenant_id AND sh.week_start_date = q.week_start_date
                   AND sh.search_term = lower(q.search_query) AND sh.asin = a.asin;

REVOKE ALL ON public.ads_paid_organic_weekly FROM anon, authenticated, service_role;
