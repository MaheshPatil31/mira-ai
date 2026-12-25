import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.database import dict_from_row, get_connection, is_postgres, rows_to_dicts
from backend.auth import create_access_token, create_customer_account, customer_from_token, login_customer
from backend.knowledge_base import add_kb_article, ensure_kb_seeded, list_kb_articles
from backend.mira_agent import (
    detect_target_language,
    get_active_engine,
    get_key_status,
    run_mira_turn,
    stream_mira_turn,
    validate_and_save_api_key,
)
from backend.seed import seed_database
from backend.storefront import (
    GlitchMutationRequest,
    StoreCheckoutRequest,
    get_catalog,
    get_customer_store_orders,
    inject_order_glitch,
    place_store_order,
)
from backend.tools import AUTO_REFUND_MAX_LIMIT, RETURN_WINDOW_DAYS, log_audit, send_transactional_email, utc_now_iso
from backend.voice import (
    analyze_wav_signal,
    build_interrupted_resume_reply,
    build_unclear_repeat_prompt,
    is_gibberish_or_unclear_transcript,
    synthesize_mira_tts_base64,
    synthesize_streaming_first_chunk,
    transcribe_wav_bytes,
)

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from backend.database import close_db_pool, init_db
    init_db()
    seed_database(reset=False)
    ensure_kb_seeded()
    try:
        yield
    finally:
        close_db_pool()


app = FastAPI(
    title="Mira AI — Autonomous Voice & Chat Customer Support Platform",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def disable_static_cache_in_dev(request, call_next):
    response = await call_next(request)
    if request.url.path in ("/", "/store", "/support", "/login", "/crm") or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


class NewSessionRequest(BaseModel):
    channel: str = "chat"
    access_token: Optional[str] = None


class SignupRequest(BaseModel):
    name: str
    email: str
    phone: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class ChatTurnRequest(BaseModel):
    session_id: str
    message: str
    channel: str = "chat"
    lang: str = "auto"


class TtsRequest(BaseModel):
    text: str
    lang: str = "auto"


class ApiKeyConfigRequest(BaseModel):
    provider: str  # "gemini" | "openai" | "local"
    api_key: str = ""
    model: Optional[str] = None


class SupervisorActionRequest(BaseModel):
    action: str  # "approve_refund" | "resolve"
    note: str = "Approved by Tier-2 Human Supervisor"


class SupervisorTakeoverRequest(BaseModel):
    active: bool = True
    supervisor_name: str = "Rahul (Tier-2 Supervisor)"


class SupervisorReplyRequest(BaseModel):
    message: str
    supervisor_name: str = "Rahul (Tier-2 Supervisor)"


class KbArticleCreateRequest(BaseModel):
    category: str = "Policy"
    title: str
    keywords: str
    content: str


@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "agent": "Mira AI",
        "database": "postgres" if is_postgres() else "sqlite",
        "engine": get_active_engine(),
        "policies": {
            "auto_refund_max_limit": AUTO_REFUND_MAX_LIMIT,
            "return_window_days": RETURN_WINDOW_DAYS,
            "otp_required": True,
        },
    }


@app.post("/api/session/new")
def create_session(req: NewSessionRequest):
    session_id = f"sess-{uuid.uuid4().hex[:10]}"
    conn = get_connection()
    customer = customer_from_token(req.access_token)
    conn.execute(
        "INSERT INTO sessions (session_id, channel, verified_customer_id, messages_json, created_at) VALUES (?, ?, ?, '[]', ?)",
        (session_id, req.channel, customer["id"] if customer else None, utc_now_iso()),
    )
    conn.commit()
    conn.close()
    return {
        "session_id": session_id,
        "channel": req.channel,
        "engine": get_active_engine(),
        "customer": customer,
    }


@app.post("/api/auth/signup")
def signup(req: SignupRequest):
    name = req.name.strip()
    email = req.email.strip().lower()
    phone = "".join(ch for ch in req.phone if ch.isdigit())[-10:]
    if len(name) < 2 or "@" not in email or len(phone) != 10 or len(req.password) < 8:
        raise HTTPException(status_code=400, detail="Enter a name, valid email, 10-digit phone, and password of at least 8 characters.")
    try:
        customer = create_customer_account(name, email, phone, req.password)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"access_token": create_access_token(customer["id"]), "token_type": "bearer", "customer": customer}


@app.post("/api/auth/login")
def login(req: LoginRequest):
    customer = login_customer(req.email.strip().lower(), req.password)
    if not customer:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return {"access_token": create_access_token(customer["id"]), "token_type": "bearer", "customer": customer}


@app.get("/api/auth/me")
def auth_me(authorization: Optional[str] = Header(default=None)):
    token = authorization.removeprefix("Bearer ").strip() if authorization else None
    customer = customer_from_token(token)
    if not customer:
        raise HTTPException(status_code=401, detail="Not logged in.")
    return {"customer": customer}


def _ensure_active_session(session_id: str) -> None:
    conn = get_connection()
    row = conn.execute("SELECT status FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Session not found")
    if row["status"] != "ACTIVE":
        raise HTTPException(status_code=410, detail="Session has ended")


@app.post("/api/session/{session_id}/close")
def close_session(session_id: str):
    """Mark a browser session closed when its support page is unloaded."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "UPDATE sessions SET status = 'CLOSED', closed_at = ? WHERE session_id = ? AND status = 'ACTIVE'",
        (utc_now_iso(), session_id),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/session/{session_id}")
def get_session_state(session_id: str):
    conn = get_connection()
    cur = conn.cursor()
    session = dict_from_row(cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())
    if not session:
        conn.close()
        raise HTTPException(status_code=404, detail="Session not found")
    if session.get("status", "ACTIVE") != "ACTIVE":
        conn.close()
        raise HTTPException(status_code=410, detail="Session has ended")

    verified_customer = None
    if session.get("verified_customer_id"):
        verified_customer = dict_from_row(
            cur.execute("SELECT id, name, email, phone, tier FROM customers WHERE id = ?", (session["verified_customer_id"],)).fetchone()
        )
    ticket = None
    if session.get("ticket_id"):
        ticket = dict_from_row(cur.execute("SELECT * FROM tickets WHERE id = ?", (session["ticket_id"],)).fetchone())

    try:
        messages = json.loads(session.get("messages_json") or "[]")
    except Exception:
        messages = []

    if verified_customer:
        email_count = cur.execute(
            "SELECT COUNT(*) FROM customer_emails WHERE customer_id = ? OR session_id = ?",
            (verified_customer["id"], session_id),
        ).fetchone()[0]
    else:
        email_count = cur.execute("SELECT COUNT(*) FROM customer_emails WHERE session_id = ?", (session_id,)).fetchone()[0]

    conn.close()
    return {
        "session_id": session["session_id"],
        "channel": session["channel"],
        "messages": messages,
        "email_count": email_count,
        "human_takeover": bool(session.get("human_takeover")),
        "supervisor_name": session.get("supervisor_name"),
        "verified_customer": verified_customer,
        "ticket": ticket,
        "engine": get_active_engine(),
    }


@app.post("/api/chat")
async def chat_turn(req: ChatTurnRequest):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    _ensure_active_session(req.session_id)
    return await run_mira_turn(
        session_id=req.session_id,
        user_message=req.message.strip(),
        channel=req.channel,
        lang=req.lang,
    )


@app.post("/api/chat/stream")
async def chat_turn_stream(req: ChatTurnRequest):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    _ensure_active_session(req.session_id)
    return StreamingResponse(
        stream_mira_turn(
            session_id=req.session_id,
            user_message=req.message.strip(),
            channel=req.channel,
            lang=req.lang,
        ),
        media_type="application/x-ndjson",
    )


def _resolve_session_voice_context(session_id: str, preferred_lang: str = "auto"):
    """Inspect session history to resolve active language and any unanswered/previous clear messages."""
    conn = get_connection()
    cur = conn.cursor()
    sess = dict_from_row(cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone())
    conn.close()

    messages = []
    human_takeover = False
    if sess:
        human_takeover = bool(sess.get("human_takeover"))
        try:
            messages = json.loads(sess.get("messages_json") or "[]")
        except Exception:
            messages = []

    unanswered_user_msg = ""
    if messages and messages[-1].get("role") == "user":
        cand = (messages[-1].get("content") or "").strip()
        if cand and not is_gibberish_or_unclear_transcript(cand)[0]:
            unanswered_user_msg = cand

    last_user_msg = ""
    last_assistant_reply = ""
    for m in reversed(messages):
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if not last_assistant_reply and role in ("assistant", "supervisor") and content:
            last_assistant_reply = content
        if not last_user_msg and role == "user" and content and not is_gibberish_or_unclear_transcript(content)[0]:
            last_user_msg = content
        if last_user_msg and last_assistant_reply:
            break

    pref = (preferred_lang or "auto").lower().strip()
    if pref in ("en", "hi", "hinglish"):
        resolved_lang = pref
    else:
        resolved_lang = detect_target_language(last_user_msg or "", "auto")

    return {
        "resolved_lang": resolved_lang,
        "unanswered_user_msg": unanswered_user_msg,
        "last_user_msg": last_user_msg,
        "last_assistant_reply": last_assistant_reply,
        "human_takeover": human_takeover,
    }


@app.post("/api/voice/stream_talk")
async def voice_stream_talk(
    session_id: str = Form(...),
    lang: str = Form("auto"),
    audio: UploadFile = File(...),
):
    """
    Ultra-low-latency streaming voice endpoint with background-noise & gibberish protection.
    """
    _ensure_active_session(session_id)
    wav_bytes = await audio.read()
    sig = analyze_wav_signal(wav_bytes)
    transcript = await transcribe_wav_bytes(wav_bytes, lang=lang) if sig.get("valid_speech_like", True) else ""
    is_unclear, _ = is_gibberish_or_unclear_transcript(transcript)

    async def event_gen():
        if is_unclear:
            ctx = _resolve_session_voice_context(session_id, lang)
            if ctx["unanswered_user_msg"]:
                fallback_msg = ctx["unanswered_user_msg"]
                yield json.dumps({"type": "transcript", "text": fallback_msg, "fallback": True}) + "\n"
                async for chunk_line in stream_mira_turn(
                    session_id=session_id,
                    user_message=fallback_msg,
                    channel="voice",
                    lang=lang,
                ):
                    yield chunk_line
                return
            if not transcript and sig.get("duration_sec", 0.0) < 0.55:
                yield json.dumps({"type": "empty"}) + "\n"
                return
            repeat_msg = build_unclear_repeat_prompt(ctx["resolved_lang"])
            yield json.dumps({"type": "sentence", "text": repeat_msg, "language": ctx["resolved_lang"]}) + "\n"
            yield json.dumps({"type": "done", "unclear_input": True, "fallback_mode": "ask_repeat", "reply": repeat_msg, "language": ctx["resolved_lang"]}) + "\n"
            return

        yield json.dumps({"type": "transcript", "text": transcript}) + "\n"
        async for chunk_line in stream_mira_turn(
            session_id=session_id,
            user_message=transcript,
            channel="voice",
            lang=lang,
        ):
            yield chunk_line

    return StreamingResponse(event_gen(), media_type="application/x-ndjson")


@app.post("/api/voice/talk")
async def voice_talk(
    session_id: str = Form(...),
    lang: str = Form("auto"),
    interrupted_mira: str = Form("false"),
    previous_clear_message: str = Form(""),
    previous_message_unanswered: str = Form("false"),
    interrupted_reply: str = Form(""),
    audio: UploadFile = File(...),
):
    _ensure_active_session(session_id)
    wav_bytes = await audio.read()
    sig = analyze_wav_signal(wav_bytes)
    transcript = await transcribe_wav_bytes(wav_bytes, lang=lang) if sig.get("valid_speech_like", True) else ""
    is_unclear, unclear_reason = is_gibberish_or_unclear_transcript(transcript)

    if is_unclear:
        ctx = _resolve_session_voice_context(session_id, lang)
        if ctx["human_takeover"]:
            return {"ok": False, "ignored_noise": True, "transcript": "", "reply": ""}

        was_interrupted = str(interrupted_mira).lower() == "true"
        was_prev_unanswered = str(previous_message_unanswered).lower() == "true"
        clean_prev_msg = (previous_clear_message or "").strip()
        if clean_prev_msg and is_gibberish_or_unclear_transcript(clean_prev_msg)[0]:
            clean_prev_msg = ""

        # 1. Fallback to an unanswered previous clear message (aborted/cut off before getting a reply)
        pending_clear_msg = (clean_prev_msg if was_prev_unanswered and clean_prev_msg else "") or ctx["unanswered_user_msg"]
        if pending_clear_msg:
            turn = await run_mira_turn(
                session_id=session_id,
                user_message=pending_clear_msg,
                channel="voice",
                lang=lang,
            )
            resolved_lang = turn.get("language") or ctx["resolved_lang"]
            first_audio_b64, remaining_sentences = (
                await synthesize_streaming_first_chunk(turn["reply"], lang=resolved_lang)
                if turn.get("reply")
                else (None, [])
            )
            return {
                "ok": True,
                "unclear_input": True,
                "unclear_reason": unclear_reason,
                "fallback_mode": "replayed_previous_message",
                "transcript": pending_clear_msg,
                "audio_base64": first_audio_b64,
                "remaining_sentences": remaining_sentences,
                **turn,
            }

        # 2. Fallback to resuming Mira's interrupted reply for the previous clear message
        resume_reply_target = (interrupted_reply or "").strip() or (ctx["last_assistant_reply"] if was_interrupted else "")
        if was_interrupted and resume_reply_target:
            spoken_resume = build_interrupted_resume_reply(resume_reply_target, lang=ctx["resolved_lang"])
            first_audio_b64, remaining_sentences = await synthesize_streaming_first_chunk(
                spoken_resume, lang=ctx["resolved_lang"]
            )
            return {
                "ok": True,
                "unclear_input": True,
                "unclear_reason": unclear_reason,
                "fallback_mode": "resumed_interrupted_reply",
                "transcript": "",
                "reply": spoken_resume,
                "language": ctx["resolved_lang"],
                "audio_base64": first_audio_b64,
                "remaining_sentences": remaining_sentences,
            }

        # 3. Silently ignore tiny sub-speech click/tap blips (< 0.55s with zero recognized text)
        if not transcript and sig.get("duration_sec", 0.0) < 0.55:
            return {"ok": False, "ignored_noise": True, "transcript": "", "reply": ""}

        # 4. Speak out loud asking the user to repeat because the audio was unclear/gibberish
        repeat_reply = build_unclear_repeat_prompt(lang=ctx["resolved_lang"])
        first_audio_b64, remaining_sentences = await synthesize_streaming_first_chunk(
            repeat_reply, lang=ctx["resolved_lang"]
        )
        return {
            "ok": True,
            "unclear_input": True,
            "unclear_reason": unclear_reason,
            "fallback_mode": "ask_repeat",
            "heard_raw": transcript,
            "transcript": "",
            "reply": repeat_reply,
            "language": ctx["resolved_lang"],
            "audio_base64": first_audio_b64,
            "remaining_sentences": remaining_sentences,
        }

    turn = await run_mira_turn(
        session_id=session_id,
        user_message=transcript,
        channel="voice",
        lang=lang,
    )
    resolved_lang = turn.get("language") or lang
    if turn.get("reply"):
        first_audio_b64, remaining_sentences = await synthesize_streaming_first_chunk(turn["reply"], lang=resolved_lang)
    else:
        first_audio_b64, remaining_sentences = None, []
    return {
        "ok": True,
        "unclear_input": False,
        "transcript": transcript,
        "audio_base64": first_audio_b64,
        "remaining_sentences": remaining_sentences,
        **turn,
    }


@app.post("/api/voice/tts")
async def voice_tts(req: TtsRequest):
    audio_b64 = await synthesize_mira_tts_base64(req.text, lang=req.lang)
    return {"ok": bool(audio_b64), "audio_base64": audio_b64}


@app.get("/api/store/catalog")
def store_catalog():
    return {"products": get_catalog()}


@app.post("/api/store/checkout")
def store_checkout(req: StoreCheckoutRequest, authorization: Optional[str] = Header(default=None)):
    try:
        token = authorization.removeprefix("Bearer ").strip() if authorization else None
        account = customer_from_token(token)
        if account:
            req = req.model_copy(update={"customer_name": account["name"], "customer_email": account["email"], "customer_phone": account["phone"]})
        return place_store_order(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/store/orders")
def store_customer_orders(phone: str = "9876543210"):
    return get_customer_store_orders(phone)


@app.post("/api/store/orders/{order_id}/glitch")
def store_inject_glitch(order_id: str, req: GlitchMutationRequest):
    try:
        return inject_order_glitch(order_id, req.glitch_type)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/settings/key")
def read_api_key_status():
    return get_key_status()


@app.post("/api/settings/key")
async def update_api_key(req: ApiKeyConfigRequest):
    return await validate_and_save_api_key(req.provider, req.api_key, req.model)


@app.get("/api/admin/overview")
def admin_overview():
    conn = get_connection()
    cur = conn.cursor()

    total_customers = cur.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    total_orders = cur.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    resolved_by_mira = cur.execute("SELECT COUNT(*) FROM tickets WHERE status = 'RESOLVED_BY_MIRA'").fetchone()[0]
    escalated_count = cur.execute("SELECT COUNT(*) FROM tickets WHERE status = 'ESCALATED_TO_HUMAN'").fetchone()[0]
    blocked_guardrails = cur.execute("SELECT COUNT(*) FROM audit_logs WHERE status = 'BLOCKED'").fetchone()[0]

    hero_orders = rows_to_dicts(
        cur.execute(
            """
            SELECT o.*, p.status AS payment_status, p.gateway_ref, p.refund_ref, p.method AS payment_method,
                   s.carrier, s.tracking_id, s.status AS shipment_status, s.current_hub, s.eta,
                   c.name AS customer_name, c.phone AS customer_phone
            FROM orders o
            LEFT JOIN payments p ON p.order_id = o.id
            LEFT JOIN shipments s ON s.order_id = o.id
            LEFT JOIN customers c ON c.id = o.customer_id
            WHERE o.id LIKE 'ORD-3%' OR o.id IN ('ORD-1001', 'ORD-1002', 'ORD-1003', 'ORD-1004', 'ORD-1005', 'ORD-1006')
            ORDER BY CASE WHEN o.id LIKE 'ORD-3%' THEN 0 ELSE 1 END, o.id ASC
            """
        ).fetchall()
    )

    recent_orders = rows_to_dicts(
        cur.execute(
            """
            SELECT o.id, o.status, o.total_amount, o.shipping_address, c.name AS customer_name,
                   p.status AS payment_status, s.status AS shipment_status, s.carrier
            FROM orders o
            LEFT JOIN customers c ON c.id = o.customer_id
            LEFT JOIN payments p ON p.order_id = o.id
            LEFT JOIN shipments s ON s.order_id = o.id
            WHERE o.id NOT IN ('ORD-1001', 'ORD-1002', 'ORD-1003', 'ORD-1004', 'ORD-1005', 'ORD-1006')
            ORDER BY o.id ASC
            LIMIT 15
            """
        ).fetchall()
    )

    tickets = rows_to_dicts(
        cur.execute(
            """
            SELECT t.*, c.name AS customer_name, s.human_takeover, s.supervisor_name
            FROM tickets t
            LEFT JOIN customers c ON c.id = t.customer_id
            LEFT JOIN sessions s ON s.session_id = t.session_id
            ORDER BY t.updated_at DESC, t.id DESC
            LIMIT 25
            """
        ).fetchall()
    )

    raw_logs = rows_to_dicts(
        cur.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 40").fetchall()
    )
    for log in raw_logs:
        try:
            log["input"] = json.loads(log["input_json"])
        except Exception:
            log["input"] = {}
        try:
            log["result"] = json.loads(log["result_json"])
        except Exception:
            log["result"] = {}

    conn.close()
    return {
        "engine": get_active_engine(),
        "policies": {
            "auto_refund_max_limit": AUTO_REFUND_MAX_LIMIT,
            "return_window_days": RETURN_WINDOW_DAYS,
            "otp_verification_required": True,
        },
        "metrics": {
            "total_customers": total_customers,
            "total_orders": total_orders,
            "resolved_by_mira": resolved_by_mira,
            "escalated_to_human": escalated_count,
            "guardrail_blocks": blocked_guardrails,
        },
        "hero_orders": hero_orders,
        "recent_orders": recent_orders,
        "tickets": tickets,
        "audit_logs": raw_logs,
    }


@app.post("/api/admin/tickets/{ticket_id}/action")
def supervisor_ticket_action(ticket_id: str, req: SupervisorActionRequest):
    conn = get_connection()
    cur = conn.cursor()
    ticket = dict_from_row(cur.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone())
    if not ticket:
        conn.close()
        raise HTTPException(status_code=404, detail="Ticket not found.")

    now = utc_now_iso()
    result_payload = {"ticket_id": ticket_id, "action": req.action, "note": req.note}

    if req.action == "approve_refund" and ticket.get("order_id"):
        ord_id = ticket["order_id"]
        refund_ref = f"RFD_SUP_{uuid.uuid4().hex[:6].upper()}"
        cur.execute("UPDATE orders SET status = 'REFUNDED' WHERE id = ?", (ord_id,))
        cur.execute(
            "UPDATE payments SET status = 'REFUNDED', refund_ref = ?, updated_at = ? WHERE order_id = ?",
            (refund_ref, now, ord_id),
        )
        cur.execute(
            "UPDATE tickets SET status = 'RESOLVED_BY_SUPERVISOR', escalated_to_human = 0, summary = ?, updated_at = ? WHERE id = ?",
            (f"Tier-2 Supervisor approved high-value refund ({refund_ref}) for {ord_id}. Note: {req.note}", now, ticket_id),
        )
        result_payload["refund_ref"] = refund_ref
        result_payload["order_id"] = ord_id

        # Also send an official refund receipt email to the customer when Tier-2 Supervisor approves!
        ord_row = dict_from_row(cur.execute("SELECT * FROM orders WHERE id = ?", (ord_id,)).fetchone())
        cust_row = (
            dict_from_row(cur.execute("SELECT * FROM customers WHERE id = ?", (ticket.get("customer_id"),)).fetchone())
            if ticket.get("customer_id")
            else None
        )
        if ord_row and cust_row:
            send_transactional_email(
                conn,
                session_id=ticket["session_id"],
                customer=cust_row,
                subject=f"[NovaMart] Tier-2 Supervisor Refund Approved (${ord_row['total_amount']:.2f}) — {ord_id}",
                category="SUPERVISOR_REFUND_RECEIPT",
                order_id=ord_id,
                reference_id=refund_ref,
                amount=ord_row["total_amount"],
                body_text=(
                    f"Hi {cust_row['name']},\n\n"
                    f"Our Tier-2 Customer Care Supervisor reviewed Ticket {ticket_id} and approved your full refund:\n\n"
                    f"• Order ID: {ord_id}\n"
                    f"• Refund Amount: ${ord_row['total_amount']:.2f}\n"
                    f"• Supervisor Refund Ref: {refund_ref}\n"
                    f"• Reviewer Note: {req.note}\n\n"
                    f"The amount will reflect in 2–4 business days.\n— NovaMart Escalations Team"
                ),
            )
    else:
        cur.execute(
            "UPDATE tickets SET status = 'RESOLVED_BY_SUPERVISOR', escalated_to_human = 0, summary = ?, updated_at = ? WHERE id = ?",
            (f"Resolved by Tier-2 Supervisor: {req.note}", now, ticket_id),
        )
    # Also release human_takeover when supervisor resolves the ticket so Mira can assist on future questions
    cur.execute("UPDATE sessions SET human_takeover = 0 WHERE session_id = ?", (ticket["session_id"],))

    conn.commit()
    log_audit(
        conn,
        session_id=ticket["session_id"],
        ticket_id=ticket_id,
        actor="Tier-2 Human Supervisor",
        action=f"supervisor_{req.action}",
        status="SUCCESS",
        inputs={"ticket_id": ticket_id, "note": req.note},
        result=result_payload,
    )
    conn.close()
    return {"ok": True, **result_payload}


@app.post("/api/admin/reset")
def reset_demo_database():
    res = seed_database(reset=True)
    return {"ok": True, **res}


@app.get("/api/admin/tickets/{ticket_id}/conversation")
def get_ticket_conversation(ticket_id: str):
    conn = get_connection()
    cur = conn.cursor()
    ticket = dict_from_row(cur.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone())
    if not ticket:
        conn.close()
        raise HTTPException(status_code=404, detail="Ticket not found")

    session = dict_from_row(cur.execute("SELECT * FROM sessions WHERE session_id = ?", (ticket["session_id"],)).fetchone())
    customer = None
    if ticket.get("customer_id"):
        customer = dict_from_row(cur.execute("SELECT * FROM customers WHERE id = ?", (ticket["customer_id"],)).fetchone())

    messages = []
    if session and session.get("messages_json"):
        try:
            messages = json.loads(session["messages_json"])
        except Exception:
            messages = []
    conn.close()
    return {
        "ticket": ticket,
        "customer": customer,
        "human_takeover": bool(session and session.get("human_takeover")),
        "supervisor_name": session.get("supervisor_name") if session else None,
        "messages": messages,
    }


@app.post("/api/admin/tickets/{ticket_id}/takeover")
def toggle_supervisor_takeover(ticket_id: str, req: SupervisorTakeoverRequest):
    conn = get_connection()
    cur = conn.cursor()
    ticket = dict_from_row(cur.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone())
    if not ticket:
        conn.close()
        raise HTTPException(status_code=404, detail="Ticket not found")

    session = dict_from_row(cur.execute("SELECT * FROM sessions WHERE session_id = ?", (ticket["session_id"],)).fetchone())
    if not session:
        conn.close()
        raise HTTPException(status_code=404, detail="Session for ticket not found (seeded historical ticket)")

    messages = json.loads(session.get("messages_json") or "[]")
    if req.active:
        messages.append(
            {
                "role": "supervisor",
                "sender": req.supervisor_name,
                "content": f"Hi! This is {req.supervisor_name}. I've reviewed your case history from Mira and taken over this conversation—how can I help finalize this for you?",
            }
        )
        cur.execute(
            "UPDATE sessions SET human_takeover = 1, supervisor_name = ?, messages_json = ? WHERE session_id = ?",
            (req.supervisor_name, json.dumps(messages[-40:]), session["session_id"]),
        )
    else:
        messages.append(
            {
                "role": "assistant",
                "content": f"{req.supervisor_name} has handed the session back to Mira AI. Let me know if you need anything else!",
            }
        )
        cur.execute(
            "UPDATE sessions SET human_takeover = 0, messages_json = ? WHERE session_id = ?",
            (json.dumps(messages[-40:]), session["session_id"]),
        )

    cur.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (utc_now_iso(), ticket_id))
    conn.commit()
    log_audit(
        conn,
        session_id=session["session_id"],
        ticket_id=ticket_id,
        actor=req.supervisor_name,
        action="supervisor_takeover_start" if req.active else "supervisor_handback_to_mira",
        status="SUCCESS",
        inputs={"ticket_id": ticket_id, "active": req.active},
        result={"human_takeover": req.active},
    )
    conn.close()
    return {"ok": True, "human_takeover": req.active, "supervisor_name": req.supervisor_name, "messages": messages}


@app.post("/api/admin/tickets/{ticket_id}/reply")
def supervisor_send_reply(ticket_id: str, req: SupervisorReplyRequest):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Reply cannot be empty")
    conn = get_connection()
    cur = conn.cursor()
    ticket = dict_from_row(cur.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone())
    if not ticket:
        conn.close()
        raise HTTPException(status_code=404, detail="Ticket not found")

    session = dict_from_row(cur.execute("SELECT * FROM sessions WHERE session_id = ?", (ticket["session_id"],)).fetchone())
    if not session:
        conn.close()
        raise HTTPException(status_code=404, detail="Live session not found")

    messages = json.loads(session.get("messages_json") or "[]")
    messages.append(
        {
            "role": "supervisor",
            "sender": req.supervisor_name,
            "content": req.message.strip(),
        }
    )
    cur.execute(
        "UPDATE sessions SET human_takeover = 1, supervisor_name = ?, messages_json = ? WHERE session_id = ?",
        (req.supervisor_name, json.dumps(messages[-40:]), session["session_id"]),
    )
    cur.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (utc_now_iso(), ticket_id))
    conn.commit()
    log_audit(
        conn,
        session_id=session["session_id"],
        ticket_id=ticket_id,
        actor=req.supervisor_name,
        action="supervisor_live_reply",
        status="SUCCESS",
        inputs={"ticket_id": ticket_id, "message": req.message.strip()},
        result={"delivered": True},
    )
    conn.close()
    return {"ok": True, "messages": messages}


@app.get("/api/kb")
def get_knowledge_base():
    return {"articles": list_kb_articles()}


@app.get("/api/emails")
def list_customer_emails(session_id: Optional[str] = None):
    conn = get_connection()
    cur = conn.cursor()
    if session_id:
        sess = dict_from_row(cur.execute("SELECT verified_customer_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone())
        cust_id = sess["verified_customer_id"] if sess and sess.get("verified_customer_id") else None
        if cust_id:
            rows = rows_to_dicts(
                cur.execute(
                    "SELECT * FROM customer_emails WHERE customer_id = ? OR session_id = ? ORDER BY id DESC LIMIT 25",
                    (cust_id, session_id),
                ).fetchall()
            )
        else:
            rows = rows_to_dicts(
                cur.execute("SELECT * FROM customer_emails WHERE session_id = ? ORDER BY id DESC LIMIT 25", (session_id,)).fetchall()
            )
    else:
        rows = rows_to_dicts(cur.execute("SELECT * FROM customer_emails ORDER BY id DESC LIMIT 25").fetchall())
    conn.close()
    return {"emails": rows}


@app.post("/api/kb")
def create_knowledge_base_article(req: KbArticleCreateRequest):
    if not req.title.strip() or not req.content.strip():
        raise HTTPException(status_code=400, detail="Title and content are required")
    article = add_kb_article(req.category, req.title, req.keywords, req.content)
    return {"ok": True, "article": article}


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_home():
    return FileResponse(str(FRONTEND_DIR / "home.html"))


@app.get("/store")
def serve_store():
    return FileResponse(str(FRONTEND_DIR / "store.html"))


@app.get("/support")
def serve_support():
    return FileResponse(str(FRONTEND_DIR / "support.html"))


@app.get("/login")
def serve_login():
    return FileResponse(str(FRONTEND_DIR / "login.html"))


@app.get("/crm")
def serve_crm():
    return FileResponse(str(FRONTEND_DIR / "crm.html"))
