-- Manual migration. This repository has no Supabase migration runner, and
-- nothing in GitHub Actions applies this file. Run it in the Supabase SQL
-- editor for project jhreeyesdtnmanolmjqu (schema public) before the next
-- scrape if engagement labels should be stored.
--
-- The scraper does not require the column to run. When PostgREST reports that
-- engagement_type is missing, that run omits the field and keeps writing jobs.
-- Downstream filters see no labels until this has been applied AND a scrape
-- has written the column (inserts and re-seen updates both set it).
--
-- Values written by job_scraper.py:
--   perm        full-time, and part-time / temporary / intern with no
--               fractional, interim, or contract signal
--   fractional  title or ATS says fractional
--   interim     title or ATS says interim (title wins over the ATS value)
--   contract    title or ATS says contract / contractor / fixed-term / freelance
-- NULL means the row has not been labeled yet. Treat NULL like perm.

alter table public.jobs
  add column if not exists engagement_type text;

comment on column public.jobs.engagement_type is
  'perm | fractional | interim | contract. NULL means not labeled yet; treat NULL like perm. Written by job_scraper.py.';

alter table public.vc_jobs
  add column if not exists engagement_type text;

comment on column public.vc_jobs.engagement_type is
  'Same values as jobs.engagement_type. VC scrapes mirror into jobs, which is what the dashboard, search_roles, and the morning brief read.';

notify pgrst, 'reload schema';
