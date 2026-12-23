# SP-API response shapes

Each file is one SP-API response with every field the backend reads, laid out as
Amazon documents it, filled with made-up values. No real seller, sales or search
data goes in this folder, because the repository is public.

- `sqp_report_asin_view.json`: GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT,
  reportOptions reportPeriod=WEEK and asin=... (field names from Amazon's Analytics
  Reports page, checked 16 Dec 2026).
- `sales_traffic_report_child.json`: GET_SALES_AND_TRAFFIC_REPORT with
  dateGranularity=WEEK, asinGranularity=CHILD.
- `listings_item.json`: one item from Listings Items API 2021-08-01
  searchListingsItems with includedData=summaries,attributes.
- `product_type_schema.json`: Amazon's own TEETHER schema from Product Type
  Definitions 2020-09-01, cut down to 15 attributes, 3 conditional rules and short
  value lists. It has no seller data in it.

When Amazon changes a report, update the shape here; the contract tests then show
which parser or column has to change.
