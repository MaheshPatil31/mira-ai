# Mira AI — Autonomous Voice & Chat Customer Care Platform

**Mira AI** is an end-to-end autonomous Tier-1 Customer Support Executive for a simulated e-commerce company (**NovaMart**). Mira sits on top of the exact same guarded backend APIs as a human support executive—answering troubleshooting & policy queries from a live Knowledge Base, verifying identity via OTP for private account actions, reconciling payment gateway discrepancies, updating shipping addresses before dispatch, cancelling pre-dispatch orders, processing instant refunds within policy limits, sending automated confirmation receipts, and handing off live conversations to Tier-2 human supervisors.

---

## Cloud Architecture

- **Frontend (Vercel):** Multi-page static portals (`frontend/` + `frontend/vercel.json`) served globally via Vercel Edge CDN.
- **Backend API & Voice Engine (Render Docker Web Service):** FastAPI (`backend/main.py`, `Dockerfile`, `render.yaml`) powering multilingual LLM routing (`Gemini 3 Flash`, `Groq`, `OpenAI`, or zero-key `Smart Deterministic Engine`), speech-band noise-filtered STT, gibberish/fallback recovery, and Microsoft Edge Neural TTS (`en-US-AriaNeural` & `hi-IN-SwaraNeural`).
- **Database (Supabase Postgres + Local SQLite Fallback):** Dual-mode persistence in `backend/database.py`—automatically uses **Supabase Postgres** when `DATABASE_URL` is set (with Row-Level Security enabled on all 9 tables), and falls back to local `mira_support.db` SQLite for zero-config local dev & CI tests.
- **CI/CD (GitHub Actions):** `.github/workflows/ci.yml` runs secret scanning, JS & Python syntax validation, and the full in-memory ASGI E2E guardrail verification suite on every push and PR.

---

## Local Quick Start (Windows PowerShell)

```powershell
.\run.ps1
```

Open **http://127.0.0.1:8000** in Google Chrome or Microsoft Edge.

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
