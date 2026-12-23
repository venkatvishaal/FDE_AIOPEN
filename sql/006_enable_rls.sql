-- Supabase can serve tables in `public` over its web API. With row level security on and no
-- policies, that API gets nothing. The app connects as the table owner, which is not affected.
DO $$
DECLARE t text;
BEGIN
    FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
    END LOOP;
END $$;
