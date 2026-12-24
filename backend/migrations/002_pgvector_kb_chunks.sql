-- Enable pgvector in Supabase's dedicated extensions schema
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;

-- Knowledge base semantic chunks table (Knowledge Base ONLY)
CREATE TABLE IF NOT EXISTS public.kb_chunks (
    id BIGSERIAL PRIMARY KEY,
    article_id TEXT NOT NULL REFERENCES public.kb_articles(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding extensions.vector(768) NOT NULL,
    embedding_model TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (article_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_article_id ON public.kb_chunks(article_id);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding_hnsw
    ON public.kb_chunks USING hnsw (embedding extensions.vector_cosine_ops);

ALTER TABLE public.kb_chunks ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.kb_chunks FROM anon, authenticated;

DROP POLICY IF EXISTS "service_role_all_kb_chunks" ON public.kb_chunks;
CREATE POLICY "service_role_all_kb_chunks" ON public.kb_chunks
    FOR ALL TO service_role USING (true) WITH CHECK (true);
