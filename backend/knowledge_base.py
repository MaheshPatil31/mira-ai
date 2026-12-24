import math
import os
import re
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from dotenv import dotenv_values

from backend.database import BASE_DIR, get_connection, is_postgres, rows_to_dicts

EMBEDDING_DIMENSIONS = 768
DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"
ENV_PATH = BASE_DIR / ".env"

# Persistent HTTP client (reuses TLS socket across KB embedding requests) + LRU query embedding cache
_EMBED_HTTP_CLIENT = httpx.Client(timeout=10.0)
_QUERY_EMBED_CACHE: "OrderedDict[Tuple[str, str, str, str], List[float]]" = OrderedDict()
_QUERY_EMBED_CACHE_MAX = 64
_KB_SEEDED_VERIFIED = False

DEFAULT_KB_ARTICLES: List[Dict[str, str]] = [
    {
        "id": "KB-101",
        "category": "Policy",
        "title": "NovaMart Return, Refund & Replacement Policy",
        "keywords": "return policy refund window days damaged warranty money back limit",
        "content": (
            "1. Return Window: Customers can request a return or refund within 7 calendar days of delivery.\n"
            "2. Instant Automated Refunds: Orders up to $50.00 delivered within the last 7 days are eligible for instant Tier-1 automated refund by Mira AI.\n"
            "3. High-Value Orders (> $50.00): Refund claims over $50.00 are automatically escalated to a Tier-2 Human Supervisor for rapid review.\n"
            "4. Refund Timeline: Approved UPI refunds reflect in 24-48 hours; Credit/Debit Card refunds take 2-4 business days."
        ),
    },
    {
        "id": "KB-102",
        "category": "Policy",
        "title": "Shipping, Address Change & Cancellation Rules",
        "keywords": "shipping delivery address change update cancel cancellation courier dispatch transit",
        "content": (
            "1. Pre-Dispatch Changes: While an order is in PAYMENT_PENDING, CONFIRMED, or PROCESSING (Not Dispatched), customers can freely update the shipping address or cancel the order.\n"
            "2. Post-Dispatch Lock: Once an order is IN_TRANSIT with BlueDart, Delhivery, or FedEx, direct database edits and cancellations are locked. Mira can log an official courier reroute ticket, or the customer can refuse doorstep delivery for Return-to-Origin (RTO)."
        ),
    },
    {
        "id": "KB-103",
        "category": "Troubleshooting",
        "title": "Nova AirBuds / Nova Buds Pairing & Audio Reset Guide",
        "keywords": "airbuds buds earphones earbuds bluetooth pairing left right one side not working charging reset audio sound",
        "content": (
            "Troubleshooting Nova AirBuds Lite / Nova Buds Wireless Earphones:\n"
            "1. Forget Device: Remove 'Nova AirBuds' from your phone's Bluetooth list.\n"
            "2. Factory Reset: Place both earbuds inside the charging case, keep the lid open, and hold the rear pairing button for 10 seconds until the LED flashes amber 3 times.\n"
            "3. Clean Contacts: Wipe the gold charging pins with a dry cotton swab if one side isn't charging.\n"
            "4. Warranty Claim: Covered by a 1-year hardware warranty; if within 7 days of delivery, Mira can process a damaged/defective refund."
        ),
    },
    {
        "id": "KB-104",
        "category": "Troubleshooting",
        "title": "UltraSharp 4K / UltraWide Monitor No Signal & USB-C Charging Fix",
        "keywords": "monitor screen display no signal flickering usb-c hdmi dp charging black dead pixel",
        "content": (
            "Troubleshooting Nova Monitors (UltraWide 29-inch & UltraSharp 4K 27-inch):\n"
            "1. USB-C Video + 90W Power: Use only the bundled USB-C 3.2 Gen2 / Thunderbolt cable plugged into the port labeled 'USB-C 90W DP-Alt' (not the downstream data-only USB-C port).\n"
            "2. Input Source: Press the joystick button under the bottom bezel -> Input Source -> switch from Auto to USB-C or HDMI-1.\n"
            "3. Physical Damage / Cracked Panel: Do NOT power on a cracked monitor. Contact Mira immediately within 7 days of delivery to escalate a priority Tier-2 damage claim."
        ),
    },
    {
        "id": "KB-105",
        "category": "Troubleshooting",
        "title": "KeyChrono Mechanical Keyboard Wireless & Mac/Windows Mode",
        "keywords": "keyboard keychrono keys typing bluetooth 2.4g dongle mac windows switch backlight",
        "content": (
            "Troubleshooting Ergonomic & KeyChrono Mechanical Keyboards:\n"
            "1. Mode Toggle: Check the top-left physical switch (BT / Cable / 2.4G). In Cable mode, Bluetooth is disabled.\n"
            "2. Bluetooth Pairing: Hold Fn + 1 for 4 seconds until Key '1' blinks rapidly blue.\n"
            "3. Factory Reset: Hold Fn + J + Z for 4 seconds until the RGB backlight flashes red."
        ),
    },
    {
        "id": "KB-106",
        "category": "Warranty & Payments",
        "title": "UPI / Card Payment Deducted But Order Pending FAQ",
        "keywords": "payment deducted money charged failed pending upi bank webhook gateway double charge",
        "content": (
            "Why an order shows PAYMENT_PENDING after money is deducted:\n"
            "1. Occasionally a bank/UPI callback webhook experiences network delay even though our Payment Gateway has CAPTURED the transaction.\n"
            "2. Resolution: Verify your phone/email via OTP with Mira AI and share the Order ID. Mira cross-checks the live Payment Gateway ledger and reconciles CAPTURED payments into CONFIRMED orders immediately."
        ),
    },
]


def _get_cfg_value(key: str, default: str = "") -> str:
    """Resolve configuration from OS environment first, falling back to .env file."""
    if key in os.environ:
        return (os.environ.get(key) or "").strip().strip("\"'")
    if ENV_PATH.exists():
        vals = dotenv_values(ENV_PATH)
        if key in vals and vals[key] is not None:
            return str(vals[key]).strip().strip("\"'")
    return default


def resolve_embedding_config() -> Optional[Tuple[str, str, str]]:
    """
    Resolve active embedding (provider, api_key, model) for Knowledge Base semantic search.
    Returns None in local deterministic CI mode or when no embedding API key is configured.
    """
    if os.getenv("MIRA_TEST_FORCE_LOCAL") == "1" and os.getenv("MIRA_TEST_ALLOW_EMBEDDINGS") != "1":
        return None

    provider = _get_cfg_value("EMBEDDING_PROVIDER", "auto").lower()
    explicit_key = _get_cfg_value("EMBEDDING_API_KEY", "")
    gemini_key = _get_cfg_value("GEMINI_API_KEY", "")
    openai_key = _get_cfg_value("OPENAI_API_KEY", "")

    gemini_model = _get_cfg_value("GEMINI_EMBEDDING_MODEL", DEFAULT_GEMINI_EMBEDDING_MODEL) or DEFAULT_GEMINI_EMBEDDING_MODEL
    openai_model = _get_cfg_value("OPENAI_EMBEDDING_MODEL", DEFAULT_OPENAI_EMBEDDING_MODEL) or DEFAULT_OPENAI_EMBEDDING_MODEL

    if provider == "none" or provider == "disabled":
        return None

    if provider == "gemini":
        k = explicit_key or gemini_key
        return ("gemini", k, gemini_model) if k else None

    if provider == "openai":
        k = explicit_key or openai_key
        return ("openai", k, openai_model) if k else None

    # Auto-detect from explicit EMBEDDING_API_KEY, then GEMINI_API_KEY, then OPENAI_API_KEY
    if explicit_key:
        if explicit_key.startswith(("AIza", "AQ.")):
            return ("gemini", explicit_key, gemini_model)
        return ("openai", explicit_key, openai_model)
    if gemini_key:
        return ("gemini", gemini_key, gemini_model)
    if openai_key:
        return ("openai", openai_key, openai_model)
    return None


def _normalize_l2(values: List[float]) -> List[float]:
    norm = math.sqrt(sum(float(v) * float(v) for v in values))
    if norm <= 1e-12:
        return [float(v) for v in values]
    return [float(v) / norm for v in values]


def format_pgvector(values: List[float]) -> str:
    try:
        from pgvector import Vector

        vals = Vector(values).to_list()
    except Exception:
        vals = [float(v) for v in values]
    return "[" + ",".join(f"{float(v):.6f}" for v in vals) + "]"


def _request_embedding_vector(
    provider: str,
    api_key: str,
    model: str,
    text: str,
    task_type: str = "RETRIEVAL_QUERY",
    title: Optional[str] = None,
) -> List[float]:
    """Perform the synchronous HTTP request to Gemini or OpenAI embeddings endpoint."""
    if provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent?key={api_key}"
        payload: Dict[str, Any] = {
            "content": {"parts": [{"text": text}]},
            "taskType": task_type,
            "outputDimensionality": EMBEDDING_DIMENSIONS,
        }
        if title and task_type == "RETRIEVAL_DOCUMENT":
            payload["title"] = title
        resp = _EMBED_HTTP_CLIENT.post(url, json=payload)
        resp.raise_for_status()
        values = (resp.json().get("embedding") or {}).get("values") or []
    elif provider == "openai":
        url = "https://api.openai.com/v1/embeddings"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        payload = {
            "model": model,
            "input": text,
            "dimensions": EMBEDDING_DIMENSIONS,
        }
        resp = _EMBED_HTTP_CLIENT.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json().get("data") or []
        values = data[0].get("embedding") if data else []
    else:
        raise ValueError(f"Unsupported embedding provider: {provider}")

    if not isinstance(values, list) or len(values) != EMBEDDING_DIMENSIONS:
        raise ValueError(f"Expected {EMBEDDING_DIMENSIONS}-dim embedding, got {len(values) if isinstance(values, list) else type(values)}")

    return _normalize_l2(values)


def generate_kb_embedding(
    text: str,
    *,
    task_type: str = "RETRIEVAL_QUERY",
    title: Optional[str] = None,
) -> Optional[Tuple[List[float], str]]:
    """
    Generate a normalized 768-dim vector embedding for KB indexing or KB search.
    Returns None cleanly if keys are missing or if the embedding API fails.
    """
    clean = (text or "").strip()
    if not clean:
        return None
    cfg = resolve_embedding_config()
    if not cfg:
        return None
    provider, api_key, model = cfg
    cache_key = (provider, model, task_type, clean)
    if task_type == "RETRIEVAL_QUERY" and cache_key in _QUERY_EMBED_CACHE:
        _QUERY_EMBED_CACHE.move_to_end(cache_key)
        return _QUERY_EMBED_CACHE[cache_key], f"{provider}:{model}"

    try:
        vec = _request_embedding_vector(provider, api_key, model, clean, task_type=task_type, title=title)
        if task_type == "RETRIEVAL_QUERY":
            _QUERY_EMBED_CACHE[cache_key] = vec
            if len(_QUERY_EMBED_CACHE) > _QUERY_EMBED_CACHE_MAX:
                _QUERY_EMBED_CACHE.popitem(last=False)
        return vec, f"{provider}:{model}"
    except Exception:
        return None


def chunk_kb_article(content: str, max_chars: int = 750) -> List[str]:
    """Split a KB article's content into clean paragraph/line chunks for pgvector indexing."""
    clean = (content or "").strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]

    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    chunks: List[str] = []
    buf = ""
    for ln in lines:
        if not buf:
            buf = ln
        elif len(buf) + 1 + len(ln) <= max_chars:
            buf = f"{buf}\n{ln}"
        else:
            chunks.append(buf)
            buf = ln
    if buf:
        chunks.append(buf)
    return chunks or [clean[:max_chars]]


def index_kb_article_chunks(article: Dict[str, Any]) -> int:
    """
    Chunk and upsert pgvector embeddings for a single KB article into public.kb_chunks.
    No-op on SQLite or when embedding keys are unavailable. Returns number of chunks indexed.
    """
    if not is_postgres():
        return 0

    chunks = chunk_kb_article(article.get("content", ""))
    if not chunks:
        return 0

    prepared: List[Tuple[int, str, str, str]] = []
    for idx, chunk_text in enumerate(chunks):
        embed_input = (
            f"Category: {article.get('category', '')}\n"
            f"Title: {article.get('title', '')}\n"
            f"Keywords: {article.get('keywords', '')}\n\n"
            f"{chunk_text}"
        )
        emb = generate_kb_embedding(
            embed_input,
            task_type="RETRIEVAL_DOCUMENT",
            title=article.get("title"),
        )
        if emb is None:
            return 0
        vec, model_tag = emb
        prepared.append((idx, chunk_text, format_pgvector(vec), model_tag))

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_connection()
    try:
        cur = conn.cursor()
        for idx, chunk_text, vec_literal, model_tag in prepared:
            cur.execute(
                """
                INSERT INTO kb_chunks (article_id, chunk_index, category, title, chunk_text, embedding, embedding_model, updated_at)
                VALUES (?, ?, ?, ?, ?, ?::extensions.vector, ?, ?)
                ON CONFLICT (article_id, chunk_index) DO UPDATE SET
                    category = EXCLUDED.category,
                    title = EXCLUDED.title,
                    chunk_text = EXCLUDED.chunk_text,
                    embedding = EXCLUDED.embedding,
                    embedding_model = EXCLUDED.embedding_model,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    article["id"],
                    idx,
                    article["category"],
                    article["title"],
                    chunk_text,
                    vec_literal,
                    model_tag,
                    now,
                ),
            )
        cur.execute(
            "DELETE FROM kb_chunks WHERE article_id = ? AND chunk_index >= ?",
            (article["id"], len(prepared)),
        )
        conn.commit()
        return len(prepared)
    finally:
        conn.close()


def reset_kb_seed_cache() -> None:
    global _KB_SEEDED_VERIFIED
    _KB_SEEDED_VERIFIED = False


def ensure_kb_seeded() -> None:
    global _KB_SEEDED_VERIFIED
    if _KB_SEEDED_VERIFIED:
        return
    conn = get_connection()
    try:
        cur = conn.cursor()
        count = cur.execute("SELECT COUNT(*) FROM kb_articles").fetchone()[0]
        if count == 0:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for art in DEFAULT_KB_ARTICLES:
                cur.execute(
                    """
                    INSERT INTO kb_articles (id, category, title, keywords, content, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (art["id"], art["category"], art["title"], art["keywords"], art["content"], now),
                )
            conn.commit()
        _KB_SEEDED_VERIFIED = True
    finally:
        conn.close()


def list_kb_articles() -> List[Dict[str, Any]]:
    ensure_kb_seeded()
    conn = get_connection()
    rows = rows_to_dicts(conn.execute("SELECT * FROM kb_articles ORDER BY id ASC").fetchall())
    conn.close()
    return rows


def add_kb_article(category: str, title: str, keywords: str, content: str) -> Dict[str, Any]:
    ensure_kb_seeded()
    conn = get_connection()
    cur = conn.cursor()
    count = cur.execute("SELECT COUNT(*) FROM kb_articles").fetchone()[0]
    art_id = f"KB-{101 + count}"
    while cur.execute("SELECT 1 FROM kb_articles WHERE id = ?", (art_id,)).fetchone():
        count += 1
        art_id = f"KB-{101 + count}"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_art = {
        "id": art_id,
        "category": category.strip(),
        "title": title.strip(),
        "keywords": keywords.strip().lower(),
        "content": content.strip(),
        "updated_at": now,
    }
    cur.execute(
        """
        INSERT INTO kb_articles (id, category, title, keywords, content, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            clean_art["id"],
            clean_art["category"],
            clean_art["title"],
            clean_art["keywords"],
            clean_art["content"],
            now,
        ),
    )
    conn.commit()
    conn.close()

    # Best-effort automatic pgvector embedding indexing on Postgres (never blocks article creation on failure)
    try:
        index_kb_article_chunks(clean_art)
    except Exception:
        pass

    return clean_art


def search_kb_keyword(query: str, top_k: int = 3) -> List[Dict[str, Any]]:
    """Deterministic keyword fallback search for SQLite, CI, missing keys, or embedding errors."""
    ensure_kb_seeded()
    tokens = [
        t
        for t in re.findall(r"[a-z0-9\u0900-\u097F]+", (query or "").lower())
        if len(t) >= 2 and t not in {"the", "and", "for", "how", "what", "why", "can", "you", "my", "is", "not", "with"}
    ]
    articles = list_kb_articles()
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for art in articles:
        hay_title = art["title"].lower()
        hay_kw = art["keywords"].lower()
        hay_body = art["content"].lower()
        score = 0
        for tok in tokens:
            if tok in hay_title:
                score += 4
            if tok in hay_kw:
                score += 3
            if tok in hay_body:
                score += 1
        if score > 0:
            scored.append((score, art))

    scored.sort(key=lambda x: x[0], reverse=True)
    results: List[Dict[str, Any]] = []
    for score, art in scored[:top_k]:
        results.append(
            {
                "id": art["id"],
                "category": art["category"],
                "title": art["title"],
                "content": art["content"],
                "similarity": round(score / (score + 4.0), 4),
            }
        )
    return results


def _vector_search_pg(vec_literal: str, top_k: int = 3) -> List[Dict[str, Any]]:
    """Query Supabase Postgres kb_chunks using pgvector cosine distance (<=>)."""
    conn = get_connection()
    try:
        rows = rows_to_dicts(
            conn.execute(
                """
                SELECT id, category, title, content, similarity
                FROM (
                    SELECT DISTINCT ON (article_id)
                           article_id AS id,
                           category,
                           title,
                           chunk_text AS content,
                           (1.0 - (embedding <=> ?::extensions.vector)) AS similarity,
                           (embedding <=> ?::extensions.vector) AS dist
                    FROM kb_chunks
                    ORDER BY article_id, (embedding <=> ?::extensions.vector) ASC
                ) best_chunks
                ORDER BY dist ASC
                LIMIT ?
                """,
                (vec_literal, vec_literal, vec_literal, top_k),
            ).fetchall()
        )
        return [
            {
                "id": r["id"],
                "category": r["category"],
                "title": r["title"],
                "content": r["content"],
                "similarity": round(max(0.0, min(1.0, float(r["similarity"]))), 4),
            }
            for r in rows
        ]
    finally:
        conn.close()


def search_kb(query: str, top_k: int = 3) -> List[Dict[str, Any]]:
    """
    Semantic KB search via Supabase Postgres + pgvector (Top 3 matches with similarity score),
    falling back automatically to keyword search for SQLite, CI, missing keys, empty index, or API failure.
    """
    ensure_kb_seeded()
    if is_postgres():
        emb = generate_kb_embedding(query, task_type="RETRIEVAL_QUERY")
        if emb is not None:
            vec, _ = emb
            try:
                matches = _vector_search_pg(format_pgvector(vec), top_k=top_k)
                if matches:
                    return matches
            except Exception:
                pass

    return search_kb_keyword(query, top_k=top_k)
