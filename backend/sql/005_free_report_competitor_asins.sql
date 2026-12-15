-- v3.1: optional competitor list chosen by the requester (benchmarking against a fixed set)
ALTER TABLE public.free_reports ADD COLUMN IF NOT EXISTS competitor_asins jsonb;
