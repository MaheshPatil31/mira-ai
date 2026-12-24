# Mira AI — Autonomous Voice & Chat Customer Care Platform

**Mira AI** is an end-to-end autonomous Tier-1 Customer Support Executive for a simulated e-commerce company (**NovaMart**). Mira sits on top of the exact same guarded backend APIs as a human support executive—answering troubleshooting & policy queries from a live Knowledge Base, verifying identity via OTP for private account actions, reconciling payment gateway discrepancies, updating shipping addresses before dispatch, cancelling pre-dispatch orders, processing instant refunds within policy limits, sending automated confirmation receipts, and handing off live conversations to Tier-2 human supervisors.

---

## Cloud Architecture

- **Frontend (Vercel):** Multi-page static portals (`frontend/` + `frontend/vercel.json`) served globally via Vercel Edge CDN.
- **Backend API & Voice Engine (Render Docker Web Service):** FastAPI (`backend/main.py`, `Dockerfile`, `render.yaml`) powering multilingual LLM routing (`Gemini 3 Flash`, `Groq`, `OpenAI`, or zero-key `Smart Deterministic Engine`), speech-band noise-filtered STT, gibberish/fallback recovery, and Microsoft Edge Neural TTS (`en-US-AriaNeural` & `hi-IN-SwaraNeural`).
- **Database & Knowledge Base Vector Search (Supabase Postgres + `pgvector` + SQLite Fallback):**
  - Dual-mode persistence in `backend/database.py`—automatically uses **Supabase Postgres** when `DATABASE_URL` is set (with Row-Level Security enabled across all tables), and falls back to local `mira_support.db` SQLite for zero-config local dev & CI tests.
  - **Knowledge Base Semantic Search (`backend/knowledge_base.py`):** Uses `pgvector` (`kb_chunks` with HNSW cosine similarity index and 768-dim `gemini-embedding-001` / `text-embedding-3-small` embeddings) strictly for Knowledge Base retrieval (`search_knowledge_base`), returning the top 3 semantic matches with similarity scores and falling back automatically to deterministic keyword search on SQLite, CI, missing embedding keys, or embedding errors.
- **CI/CD (GitHub Actions):** `.github/workflows/ci.yml` runs secret scanning, JS & Python syntax validation, and the full in-memory ASGI E2E guardrail verification suite on every push and PR.

---

## Local Quick Start (Windows PowerShell)

```powershell
.\run.ps1
```

Open **http://127.0.0.1:8000** in Google Chrome or Microsoft Edge.

---

## Reindex Knowledge Base Embeddings (`pgvector`)

When connected to Supabase Postgres (`DATABASE_URL` + `GEMINI_API_KEY` or `OPENAI_API_KEY`), new KB articles added via `/api/kb` are embedded automatically. To backfill or reindex all existing KB articles into `kb_chunks`:

```powershell
.\.venv\Scripts\python.exe -m backend.reindex_knowledge
```

---

## Dedicated Multi-Page Portals

- **`/` — Home Launchpad (`frontend/home.html`):** Overview linking all portals and LLM engine settings.
- **`/store` — NovaMart Live Storefront (`frontend/store.html`, `backend/storefront.py`):** Place orders under custom customer profiles, inject real-world payment/shipping glitches, and deep-link straight to Mira.
- **`/support` — Customer Support Portal (`frontend/support.html`, `backend/voice.py`):** Customer Chat & continuous full-duplex Neural Voice Call with animated SVG executive avatar, vocal-band noise filtering, gibberish fallback recovery, simulated SMS OTP banner, and transactional receipt inbox.
- **`/crm` — Company CRM & Supervisor Backoffice (`frontend/crm.html`, `backend/main.py`):** Live OMS/Gateway monitoring, live supervisor chat takeover, Tier-2 `> $50` refund overrides, Knowledge Base management, and Guardrail Audit Logs.

---

## Run Automated End-to-End Verification

```powershell
.\.venv\Scripts\python.exe -m tests.test_scenarios
```
