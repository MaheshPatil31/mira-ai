import os
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import httpx

import backend.knowledge_base as kb
from backend.reindex_knowledge import reindex_knowledge_base
from backend.tools import (
    cancel_order,
    check_payment_status,
    get_order_details,
    list_customer_orders,
    process_refund,
    request_verification_otp,
    search_knowledge_base,
    sync_captured_payment,
    verify_customer_otp,
)


def _unit_vec(hot_index: int) -> List[float]:
    v = [0.0] * kb.EMBEDDING_DIMENSIONS
    v[hot_index % kb.EMBEDDING_DIMENSIONS] = 1.0
    return v


def run_kb_vector_tests() -> None:
    # 1. Chunking & Top-3 match schema in SQLite / CI fallback mode
    long_text = "\n".join([f"Section {i}: Troubleshooting step details for NovaMart hardware." * 3 for i in range(1, 12)])
    chunks = kb.chunk_kb_article(long_text, max_chars=300)
    assert len(chunks) >= 3 and all(len(c) <= 300 for c in chunks)

    fallback_res = search_knowledge_base("vec-test-sess", "return refund policy window bluetooth reset")
    assert fallback_res["ok"] is True
    assert 1 <= len(fallback_res["matches"]) <= 3
    for m in fallback_res["matches"]:
        assert {"id", "title", "category", "content", "similarity"}.issubset(m.keys())
        assert isinstance(m["similarity"], float) and 0.0 <= m["similarity"] <= 1.0

    # 2. Vector search path on Postgres (returns Top 3 semantic matches even without keyword overlap)
    recorded_sql: List[Tuple[str, Any]] = []

    class FakePgCursor:
        def execute(self, sql: str, params: Any = None):
            recorded_sql.append((sql, params))
            return self

        def fetchall(self):
            return [
                {
                    "id": "KB-103",
                    "category": "Troubleshooting",
                    "title": "Nova AirBuds / Nova Buds Pairing & Audio Reset Guide",
                    "content": "Hold rear button for 10 seconds.",
                    "similarity": 0.91234,
                },
                {
                    "id": "KB-105",
                    "category": "Troubleshooting",
                    "title": "KeyChrono Mechanical Keyboard Wireless & Mac/Windows Mode",
                    "content": "Hold Fn + 1 for 4 seconds.",
                    "similarity": 0.74321,
                },
                {
                    "id": "KB-101",
                    "category": "Policy",
                    "title": "NovaMart Return, Refund & Replacement Policy",
                    "content": "7 calendar days return window.",
                    "similarity": 0.61119,
                },
            ]

    class FakePgConn:
        def cursor(self):
            return FakePgCursor()

        def execute(self, sql: str, params: Any = None):
            return self.cursor().execute(sql, params)

        def commit(self):
            pass

        def close(self):
            pass

    env_pg_with_key = {
        "MIRA_TEST_FORCE_LOCAL": "0",
        "MIRA_TEST_ALLOW_EMBEDDINGS": "1",
        "EMBEDDING_PROVIDER": "gemini",
        "GEMINI_API_KEY": "AIzaFakeUnitTestKey1234567890",
        "OPENAI_API_KEY": "",
        "EMBEDDING_API_KEY": "",
    }
    with patch.dict(os.environ, env_pg_with_key, clear=False), \
         patch.object(kb, "is_postgres", return_value=True), \
         patch.object(kb, "ensure_kb_seeded", return_value=None), \
         patch.object(kb, "_request_embedding_vector", return_value=_unit_vec(2)), \
         patch.object(kb, "get_connection", return_value=FakePgConn()):
        sem_matches = kb.search_kb("wireless audio peripheral completely silent", top_k=3)
        assert len(sem_matches) == 3
        assert [m["id"] for m in sem_matches] == ["KB-103", "KB-105", "KB-101"]
        assert sem_matches[0]["similarity"] == 0.9123
        assert all({"title", "category", "content", "similarity"}.issubset(m.keys()) for m in sem_matches)
        assert any("FROM kb_chunks" in sql and "<=>" in sql for sql, _ in recorded_sql)

    # 3. Missing embedding keys -> resolve_embedding_config() is None -> automatic keyword fallback + reindex skip
    env_missing_keys = {
        "MIRA_TEST_FORCE_LOCAL": "0",
        "MIRA_TEST_ALLOW_EMBEDDINGS": "1",
        "EMBEDDING_PROVIDER": "auto",
        "GEMINI_API_KEY": "",
        "OPENAI_API_KEY": "",
        "EMBEDDING_API_KEY": "",
    }
    with patch.dict(os.environ, env_missing_keys, clear=False), \
         patch.object(kb, "ENV_PATH", kb.BASE_DIR / ".nonexistent_env_for_test"), \
         patch.object(kb, "is_postgres", return_value=True):
        assert kb.resolve_embedding_config() is None
        assert kb.generate_kb_embedding("return window policy") is None

        # Search falls back to keyword search cleanly when keys are missing
        kw_matches = kb.search_kb("Nova AirBuds bluetooth pairing reset", top_k=3)
        assert len(kw_matches) >= 1
        assert kw_matches[0]["id"] == "KB-103"
        assert "similarity" in kw_matches[0]

        # Reindex reports skipped cleanly when keys are missing
        with patch("backend.reindex_knowledge.init_db"), \
             patch("backend.reindex_knowledge.is_postgres", return_value=True):
            re_summary = reindex_knowledge_base()
            assert re_summary["ok"] is False and re_summary["skipped"] is True
            assert "No embedding API key" in re_summary["reason"]

    # 4. Embedding API failures (timeout / HTTP 500) -> fallback to keyword search & non-blocking add_kb_article
    with patch.dict(os.environ, env_pg_with_key, clear=False), \
         patch.object(kb, "is_postgres", return_value=True), \
         patch.object(kb, "_request_embedding_vector", side_effect=httpx.ConnectTimeout("Embedding API timeout")):
        assert kb.generate_kb_embedding("monitor usb-c no signal") is None
        fail_fallback = kb.search_kb("UltraSharp monitor USB-C no signal", top_k=3)
        assert len(fail_fallback) >= 1
        assert fail_fallback[0]["id"] == "KB-104"
        assert isinstance(fail_fallback[0]["similarity"], float)

    # Also verify add_kb_article succeeds on SQLite/embedding failure and indexes chunks when Postgres + embeddings succeed
    upserted_chunks: List[Any] = []

    class FakeWriteConn:
        def cursor(self):
            return self

        def execute(self, sql: str, params: Any = None):
            if "INSERT INTO kb_chunks" in sql:
                upserted_chunks.append(params)
            return self

        def commit(self):
            pass

        def close(self):
            pass

    with patch.dict(os.environ, env_pg_with_key, clear=False), \
         patch.object(kb, "is_postgres", return_value=True), \
         patch.object(kb, "_request_embedding_vector", return_value=_unit_vec(5)), \
         patch.object(kb, "get_connection", return_value=FakeWriteConn()):
        n_indexed = kb.index_kb_article_chunks(
            {
                "id": "KB-199",
                "category": "Policy",
                "title": "Express Replacement Policy",
                "keywords": "express swap replacement",
                "content": "Gold & Platinum members receive doorstep swap within 48 hours.",
            }
        )
        assert n_indexed == 1 and len(upserted_chunks) == 1
        assert upserted_chunks[0][0] == "KB-199"

        # Verify reindex_knowledge_base() indexes all articles when Postgres + embeddings are active
        with patch("backend.reindex_knowledge.init_db"), \
             patch("backend.reindex_knowledge.ensure_kb_seeded"), \
             patch("backend.reindex_knowledge.is_postgres", return_value=True), \
             patch("backend.reindex_knowledge.list_kb_articles", return_value=kb.DEFAULT_KB_ARTICLES[:2]):
            ok_summary = reindex_knowledge_base()
            assert ok_summary["ok"] is True
            assert ok_summary["articles_indexed"] == 2
            assert ok_summary["chunks_indexed"] == 2

    # 5. Strict isolation: non-KB tools (OTP, orders, payments, cancellations, refunds) NEVER invoke embeddings
    from backend.database import get_connection
    from backend.tools import utc_now_iso

    sconn = get_connection()
    sconn.execute(
        "INSERT INTO sessions (session_id, channel, messages_json, created_at) VALUES (?, 'chat', '[]', ?)",
        ("isolation-check-sess", utc_now_iso()),
    )
    sconn.commit()
    sconn.close()

    with patch.object(kb, "generate_kb_embedding", side_effect=AssertionError("Vector search must NOT run outside KB!")) as guard_mock:
        sid = "isolation-check-sess"
        otp_res = request_verification_otp(sid, "9876543210")
        assert otp_res.get("ok") is True and otp_res.get("_demo_otp")
        ver_res = verify_customer_otp(sid, otp_res["_demo_otp"])
        assert ver_res.get("verified") is True
        assert list_customer_orders(sid)["ok"] is True
        assert get_order_details(sid, "ORD-1002")["ok"] is True
        assert check_payment_status(sid, "ORD-1001")["ok"] is True
        assert sync_captured_payment(sid, "ORD-1001")["ok"] is True
        assert cancel_order(sid, "ORD-1003")["ok"] is False  # IN_TRANSIT guardrail
        assert process_refund(sid, "ORD-1006", "Test isolation")["ok"] is False  # 7-day window guardrail
        assert guard_mock.call_count == 0


if __name__ == "__main__":
    os.environ["MIRA_TEST_FORCE_LOCAL"] = "1"
    run_kb_vector_tests()
    print("KB VECTOR SEARCH + FALLBACK + ISOLATION TESTS PASSED!")
