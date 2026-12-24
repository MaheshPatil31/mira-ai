import json
from typing import Any, Dict

from backend.database import init_db, is_postgres
from backend.knowledge_base import (
    ensure_kb_seeded,
    index_kb_article_chunks,
    list_kb_articles,
    resolve_embedding_config,
)


def reindex_knowledge_base() -> Dict[str, Any]:
    """
    Generate and upsert pgvector embeddings for all Knowledge Base articles into kb_chunks.
    Safe and non-destructive: never deletes or resets existing orders, sessions, or KB articles.
    """
    init_db()
    ensure_kb_seeded()
    articles = list_kb_articles()

    if not is_postgres():
        return {
            "ok": False,
            "skipped": True,
            "database": "sqlite",
            "articles_total": len(articles),
            "articles_indexed": 0,
            "chunks_indexed": 0,
            "reason": "DATABASE_URL is not set; SQLite uses keyword search fallback automatically.",
        }

    cfg = resolve_embedding_config()
    if not cfg:
        return {
            "ok": False,
            "skipped": True,
            "database": "postgres",
            "articles_total": len(articles),
            "articles_indexed": 0,
            "chunks_indexed": 0,
            "reason": "No embedding API key configured (set GEMINI_API_KEY, OPENAI_API_KEY, or EMBEDDING_API_KEY).",
        }

    provider, _, model = cfg
    articles_indexed = 0
    chunks_indexed = 0
    failed_ids = []

    for art in articles:
        count = index_kb_article_chunks(art)
        if count > 0:
            articles_indexed += 1
            chunks_indexed += count
        else:
            failed_ids.append(art["id"])

    return {
        "ok": len(failed_ids) == 0 and articles_indexed > 0,
        "skipped": False,
        "database": "postgres",
        "embedding_model": f"{provider}:{model}",
        "articles_total": len(articles),
        "articles_indexed": articles_indexed,
        "chunks_indexed": chunks_indexed,
        "failed_article_ids": failed_ids,
    }


def main() -> None:
    summary = reindex_knowledge_base()
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
