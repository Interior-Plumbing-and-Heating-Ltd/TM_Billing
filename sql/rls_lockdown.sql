-- Deny-by-default lockdown for a Supabase-hosted install. Re-run after adding tables.
--
-- Supabase publishes the public schema through PostgREST, and the anon key is a
-- PUBLIC credential by design. Without RLS, anyone holding it could read employee
-- names and job titles (BC PIPA), labour and equipment charge-out rates, contract
-- values, and client billing figures.
--
-- RLS with NO policies denies every request RLS applies to. The app is unaffected:
-- it connects as the table owner over a direct Postgres connection, and ownership
-- bypasses RLS. Add policies only if something should deliberately be reachable
-- through the REST API.
DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.relname FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
    RAISE NOTICE 'RLS enabled on %', t;
  END LOOP;
END $$;

-- Belt and braces: take the schema away from the REST API roles, so a table added
-- later is not exposed before anyone remembers to enable RLS on it.
REVOKE ALL ON SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM anon, authenticated;

-- Verify: rls_missing and anon_grants must both be 0.
SELECT
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname='public' AND c.relkind='r' AND c.relrowsecurity)      AS rls_enabled,
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname='public' AND c.relkind='r' AND NOT c.relrowsecurity)  AS rls_missing,
  (SELECT count(*) FROM information_schema.role_table_grants
     WHERE table_schema='public' AND grantee IN ('anon','authenticated'))  AS anon_grants;
