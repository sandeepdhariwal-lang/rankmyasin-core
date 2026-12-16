-- Record why a pipeline run failed. Before this, a failed run kept only status='failed',
-- and the reason was only in the worker's logs.
--   error:        exception type and message, URLs' query strings removed, at most 2000 characters
--   failed_layer: the layer that raised (1A to 4C)
-- Both columns are nullable, so adding them doesn't rewrite the table.
ALTER TABLE public.pipeline_runs
  ADD COLUMN IF NOT EXISTS error text,
  ADD COLUMN IF NOT EXISTS failed_layer varchar(4);
