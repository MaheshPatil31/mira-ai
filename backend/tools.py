import json
import os
import random
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from backend.database import dict_from_row, get_connection, rows_to_dicts
from backend.knowledge_base import search_kb

AUTO_REFUND_MAX_LIMIT = float(os.getenv("AUTO_REFUND_MAX_LIMIT", "50.0"))
RETURN_WINDOW_DAYS = int(os.getenv("RETURN_WINDOW_DAYS", "7"))


DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

SPOKEN_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "shunya": "0",
    "one": "1", "won": "1", "ek": "1",
    "two": "2", "to": "2", "too": "2", "do": "2",
    "three": "3", "teen": "3",
    "four": "4", "for": "4", "char": "4", "chaar": "4",
    "five": "5", "paanch": "5", "panch": "5",
    "six": "6", "chhe": "6", "che": "6",
    "seven": "7", "saat": "7",
    "eight": "8", "ate": "8", "aath": "8",
    "nine": "9", "nau": "9",
}


def normalize_digits(text: str) -> str:
    """Normalize Devanagari digits, comma-formatted numbers ('1,001'->'1001'), spoken digit words, and spaced OTPs."""
    s = str(text or "").translate(DEVANAGARI_DIGITS)
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)

    # Convert sequences of 3+ consecutive spoken number words into digits (so 'for' in normal prose isn't touched!)
    tokens = re.split(r"(\s+)", s)
    word_indices = [i for i, tok in enumerate(tokens) if not tok.isspace() and tok]
    run: list[int] = []

    def flush_run(r_idx: list[int]) -> None:
        if len(r_idx) >= 3:
            first_i, last_i = r_idx[0], r_idx[-1]
            digit_str = "".join(
                SPOKEN_DIGIT_WORDS.get(re.sub(r"[^\w]", "", tokens[i].lower()), re.sub(r"\D", "", tokens[i]))
                for i in r_idx
            )
            tokens[first_i] = digit_str
            for i in range(first_i + 1, last_i + 1):
                tokens[i] = ""

    for wi in word_indices:
        clean_w = re.sub(r"[^\w]", "", tokens[wi].lower())
        if clean_w in SPOKEN_DIGIT_WORDS or re.fullmatch(r"\d+", clean_w):
            run.append(wi)
        else:
            flush_run(run)
            run = []
    flush_run(run)
    s = "".join(tokens)

    # Collapse spaced/hyphenated 6-digit OTPs (e.g. '482 910' or '4 8 2 9 1 0') and 10-digit phones ('987 654 3210')
    # Only match spaces/hyphens BETWEEN digits so trailing spaces before words are never consumed!
    s = re.sub(
        r"(?<!\d)\d(?:[\s-]*\d){5,11}(?!\d)",
        lambda m: re.sub(r"[\s-]+", "", m.group(0))
        if len(re.sub(r"\D", "", m.group(0))) in (6, 10, 12)
        else m.group(0),
        s,
    )
    # Collapse spoken spaced 4-digit order numbers right after 'order' / 'ord' (e.g. 'order 10 04' -> 'order 1004')
    s = re.sub(
        r"\b(ord|order|ऑर्डर)[\s-]*(\d)[\s-]*(\d)[\s-]*(\d)[\s-]*(\d)\b",
        r"\1-\2\3\4\5",
        s,
        flags=re.IGNORECASE,
    )
    return s


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def ensure_ticket(
    conn,
    session_id: str,
    channel: str = "chat",
    customer_id: Optional[str] = None,
    order_id: Optional[str] = None,
    summary: Optional[str] = None,
) -> str:
    cur = conn.cursor()
    session = cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    ticket_id = session["ticket_id"] if session and session["ticket_id"] else None

    now = utc_now_iso()
    if not ticket_id:
        count = cur.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        ticket_id = f"TKT-{9001 + count}"
        cur.execute(
            """
            INSERT INTO tickets (id, session_id, customer_id, order_id, channel, status, priority, summary, escalated_to_human, escalation_reason, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'OPEN', 'MEDIUM', ?, 0, NULL, ?, ?)
            """,
            (
                ticket_id,
                session_id,
                customer_id,
                order_id,
                channel,
                summary or f"Active {channel} support session handled by Mira AI.",
                now,
                now,
            ),
        )
        cur.execute("UPDATE sessions SET ticket_id = ? WHERE session_id = ?", (ticket_id, session_id))
    else:
        if customer_id:
            cur.execute("UPDATE tickets SET customer_id = ?, updated_at = ? WHERE id = ?", (customer_id, now, ticket_id))
        if order_id:
            cur.execute("UPDATE tickets SET order_id = ?, updated_at = ? WHERE id = ?", (order_id, now, ticket_id))
        if summary:
            cur.execute("UPDATE tickets SET summary = ?, updated_at = ? WHERE id = ?", (summary, now, ticket_id))

    conn.commit()
    return ticket_id


def log_audit(
    conn,
    session_id: str,
    ticket_id: Optional[str],
    actor: str,
    action: str,
    status: str,
    inputs: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (ticket_id, session_id, actor, action, status, input_json, result_json, timestamp)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ticket_id,
            session_id,
            actor,
            action,
            status,
            json.dumps(inputs),
            json.dumps(result),
            utc_now_iso(),
        ),
    )
    conn.commit()


def send_transactional_email(
    conn,
    session_id: Optional[str],
    customer: Dict[str, Any],
    subject: str,
    category: str,
    body_text: str,
    order_id: Optional[str] = None,
    reference_id: Optional[str] = None,
    amount: Optional[float] = None,
) -> Dict[str, Any]:
    now = utc_now_iso()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO customer_emails (session_id, customer_id, to_email, subject, category, order_id, reference_id, amount, body_text, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            customer.get("id"),
            customer.get("email", "customer@novamart.demo"),
            subject,
            category,
            order_id,
            reference_id,
            amount,
            body_text,
            now,
        ),
    )
    email_id = cur.lastrowid
    conn.commit()
    return {
        "id": email_id,
        "to_email": customer.get("email"),
        "subject": subject,
        "category": category,
        "order_id": order_id,
        "reference_id": reference_id,
        "amount": amount,
        "created_at": now,
    }


def _require_verified_customer(conn, session_id: str, action_name: str, inputs: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    cur = conn.cursor()
    session = cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    ticket_id = session["ticket_id"] if session else None

    if not session or not session["verified_customer_id"]:
        err = {
            "ok": False,
            "error_code": "UNVERIFIED_SESSION",
            "message": "Security Guardrail: Customer identity is NOT verified yet. Ask the customer for their registered phone number or email, call request_verification_otp, and verify the 6-digit OTP before accessing or modifying any order data.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", action_name, "BLOCKED", inputs, err)
        return None, err

    customer = dict_from_row(
        cur.execute("SELECT * FROM customers WHERE id = ?", (session["verified_customer_id"],)).fetchone()
    )
    return customer, None


def _require_owned_order(conn, session_id: str, customer_id: str, order_id: str, action_name: str, inputs: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    cur = conn.cursor()
    norm_id = normalize_digits(order_id).strip().upper()
    if re.fullmatch(r"\d{4}", norm_id):
        norm_id = f"ORD-{norm_id}"

    order = dict_from_row(cur.execute("SELECT * FROM orders WHERE id = ?", (norm_id,)).fetchone())
    session = cur.execute("SELECT ticket_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    ticket_id = session["ticket_id"] if session else None

    if not order:
        err = {
            "ok": False,
            "error_code": "ORDER_NOT_FOUND",
            "message": f"No order found with ID '{norm_id}'.",
        }
        log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", action_name, "BLOCKED", inputs, err)
        return None, err

    if order["customer_id"] != customer_id:
        err = {
            "ok": False,
            "error_code": "ACCESS_DENIED_NOT_OWNER",
            "message": f"Security Guardrail: Order {norm_id} does not belong to the verified customer ({customer_id}). Access denied.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", action_name, "BLOCKED", inputs, err)
        return None, err

    return order, None


# =============================================================================
# GUARDED CUSTOMER SUPPORT TOOLS
# =============================================================================

def request_verification_otp(session_id: str, identifier: str) -> Dict[str, Any]:
    """Send a 6-digit OTP to a customer's registered phone number or email."""
    conn = get_connection()
    cur = conn.cursor()
    clean = normalize_digits(identifier).strip()
    digits = re.sub(r"\D", "", clean)
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]

    customer = None
    if "@" in clean:
        customer = dict_from_row(
            cur.execute("SELECT * FROM customers WHERE LOWER(email) = LOWER(?)", (clean,)).fetchone()
        )
    elif digits:
        customer = dict_from_row(
            cur.execute("SELECT * FROM customers WHERE phone = ?", (digits,)).fetchone()
        )

    session = cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    channel = session["channel"] if session else "chat"
    ticket_id = ensure_ticket(conn, session_id, channel=channel)

    if not customer:
        res = {
            "ok": False,
            "error_code": "CUSTOMER_NOT_FOUND",
            "message": f"No customer account found matching '{identifier}'. For the demo, try Aarav Sharma's phone '9876543210' or email 'aarav@example.com'.",
        }
        log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "request_verification_otp", "BLOCKED", {"identifier": identifier}, res)
        conn.close()
        return res

    otp = str(random.randint(100000, 999999))
    cur.execute(
        "UPDATE sessions SET pending_customer_id = ?, otp_code = ? WHERE session_id = ?",
        (customer["id"], otp, session_id),
    )
    conn.commit()

    masked_phone = f"******{customer['phone'][-4:]}"
    res = {
        "ok": True,
        "customer_name": customer["name"],
        "masked_phone": masked_phone,
        "masked_email": customer["email"],
        "message": f"6-digit OTP dispatched to {masked_phone} ({customer['email']}). Ask the customer to share the OTP to complete verification.",
    }
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "request_verification_otp", "SUCCESS", {"identifier": identifier}, res)
    conn.close()
    # Attach _demo_otp purely for the frontend Simulated Phone SMS Notification banner (never exposed in LLM tool output)
    return {**res, "_demo_otp": otp, "_demo_customer": customer["name"]}


def verify_customer_otp(session_id: str, otp: str) -> Dict[str, Any]:
    """Verify the 6-digit OTP provided by the customer to unlock account & order access."""
    conn = get_connection()
    cur = conn.cursor()
    session = cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    ticket_id = ensure_ticket(conn, session_id, channel=session["channel"] if session else "chat")

    clean_otp = re.sub(r"\D", "", normalize_digits(str(otp)))
    if not session or not session["pending_customer_id"] or not session["otp_code"]:
        res = {
            "ok": False,
            "error_code": "NO_OTP_REQUESTED",
            "message": "No OTP request is pending. Ask for the customer's phone or email and call request_verification_otp first.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "verify_customer_otp", "BLOCKED", {"otp": otp}, res)
        conn.close()
        return res

    if clean_otp != session["otp_code"]:
        res = {
            "ok": False,
            "error_code": "INVALID_OTP",
            "message": "Incorrect OTP entered. Verification failed; account access remains locked.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "verify_customer_otp", "BLOCKED", {"otp": clean_otp}, res)
        conn.close()
        return res

    cust_id = session["pending_customer_id"]
    cur.execute(
        "UPDATE sessions SET verified_customer_id = ?, otp_code = NULL WHERE session_id = ?",
        (cust_id, session_id),
    )
    conn.commit()
    ensure_ticket(conn, session_id, customer_id=cust_id)

    customer = dict_from_row(cur.execute("SELECT * FROM customers WHERE id = ?", (cust_id,)).fetchone())
    orders = rows_to_dicts(
        cur.execute("SELECT id, status, total_amount FROM orders WHERE customer_id = ? ORDER BY id ASC", (cust_id,)).fetchall()
    )

    res = {
        "ok": True,
        "verified": True,
        "customer": {
            "id": customer["id"],
            "name": customer["name"],
            "tier": customer["tier"],
            "email": customer["email"],
        },
        "recent_orders": orders,
        "message": f"Identity verified for {customer['name']} ({customer['tier']} tier). Session now has Tier-1 read/write permissions.",
    }
    log_audit(conn, session_id, ticket_id, "Guardrail Engine", "verify_customer_otp", "SUCCESS", {"otp": "******"}, res)
    conn.close()
    return res


def list_customer_orders(session_id: str) -> Dict[str, Any]:
    """List all orders belonging to the verified customer."""
    conn = get_connection()
    customer, err = _require_verified_customer(conn, session_id, "list_customer_orders", {})
    if err:
        conn.close()
        return err

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"])
    orders = rows_to_dicts(
        cur.execute("SELECT * FROM orders WHERE customer_id = ? ORDER BY id ASC", (customer["id"],)).fetchall()
    )
    summary_list = [
        {
            "order_id": o["id"],
            "status": o["status"],
            "total_amount": o["total_amount"],
            "items": o["items"],
            "shipping_address": o["shipping_address"],
            "delivered_at": o["delivered_at"],
        }
        for o in orders
    ]
    res = {"ok": True, "customer_name": customer["name"], "orders": summary_list}
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "list_customer_orders", "SUCCESS", {}, {"order_count": len(summary_list)})
    conn.close()
    return res


def get_order_details(session_id: str, order_id: str) -> Dict[str, Any]:
    """Fetch complete OMS order record and live logistics shipment tracking for an order."""
    conn = get_connection()
    inputs = {"order_id": order_id}
    customer, err = _require_verified_customer(conn, session_id, "get_order_details", inputs)
    if err:
        conn.close()
        return err

    order, err = _require_owned_order(conn, session_id, customer["id"], order_id, "get_order_details", inputs)
    if err:
        conn.close()
        return err

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"], order_id=order["id"])
    shipment = dict_from_row(cur.execute("SELECT * FROM shipments WHERE order_id = ?", (order["id"],)).fetchone())
    payment = dict_from_row(cur.execute("SELECT * FROM payments WHERE order_id = ?", (order["id"],)).fetchone())

    res = {
        "ok": True,
        "order": {
            "id": order["id"],
            "status": order["status"],
            "total_amount": order["total_amount"],
            "items": order["items"],
            "shipping_address": order["shipping_address"],
            "created_at": order["created_at"],
            "delivered_at": order["delivered_at"],
        },
        "shipment": shipment,
        "payment_summary": {
            "status": payment["status"] if payment else "UNKNOWN",
            "gateway_ref": payment["gateway_ref"] if payment else None,
            "method": payment["method"] if payment else None,
        },
    }
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "get_order_details", "SUCCESS", inputs, {"order_status": order["status"], "shipment_status": shipment["status"] if shipment else None})
    conn.close()
    return res


def check_payment_status(session_id: str, order_id: str) -> Dict[str, Any]:
    """Cross-check Payment Gateway ledger vs Order Management System (OMS) status."""
    conn = get_connection()
    inputs = {"order_id": order_id}
    customer, err = _require_verified_customer(conn, session_id, "check_payment_status", inputs)
    if err:
        conn.close()
        return err

    order, err = _require_owned_order(conn, session_id, customer["id"], order_id, "check_payment_status", inputs)
    if err:
        conn.close()
        return err

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"], order_id=order["id"])
    payment = dict_from_row(cur.execute("SELECT * FROM payments WHERE order_id = ?", (order["id"],)).fetchone())

    discrepancy = bool(payment and payment["status"] == "CAPTURED" and order["status"] == "PAYMENT_PENDING")
    res = {
        "ok": True,
        "order_id": order["id"],
        "oms_order_status": order["status"],
        "gateway_payment_status": payment["status"] if payment else "NOT_FOUND",
        "gateway_ref": payment["gateway_ref"] if payment else None,
        "payment_method": payment["method"] if payment else None,
        "amount": payment["amount"] if payment else order["total_amount"],
        "refund_ref": payment["refund_ref"] if payment else None,
        "discrepancy_detected": discrepancy,
        "recommended_action": "Call sync_captured_payment to reconcile OMS and confirm the order." if discrepancy else "No gateway discrepancy.",
    }
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "check_payment_status", "SUCCESS", inputs, res)
    conn.close()
    return res


def sync_captured_payment(session_id: str, order_id: str) -> Dict[str, Any]:
    """Reconcile a CAPTURED gateway payment with a stuck PAYMENT_PENDING order in OMS."""
    conn = get_connection()
    inputs = {"order_id": order_id}
    customer, err = _require_verified_customer(conn, session_id, "sync_captured_payment", inputs)
    if err:
        conn.close()
        return err

    order, err = _require_owned_order(conn, session_id, customer["id"], order_id, "sync_captured_payment", inputs)
    if err:
        conn.close()
        return err

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"], order_id=order["id"])
    payment = dict_from_row(cur.execute("SELECT * FROM payments WHERE order_id = ?", (order["id"],)).fetchone())
    shipment = dict_from_row(cur.execute("SELECT * FROM shipments WHERE order_id = ?", (order["id"],)).fetchone())

    if order["status"] == "CONFIRMED":
        res = {
            "ok": True,
            "idempotent": True,
            "order_id": order["id"],
            "new_status": "CONFIRMED",
            "tracking_id": shipment["tracking_id"] if shipment else None,
            "eta": shipment["eta"] if shipment else None,
            "message": f"Order {order['id']} is already CONFIRMED (idempotent check).",
        }
        log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "sync_captured_payment", "INFO", inputs, res)
        conn.close()
        return res

    if not payment or payment["status"] != "CAPTURED":
        res = {
            "ok": False,
            "error_code": "PAYMENT_NOT_CAPTURED",
            "message": f"Cannot confirm order {order['id']} because payment status is '{payment['status'] if payment else 'NONE'}'.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "sync_captured_payment", "BLOCKED", inputs, res)
        conn.close()
        return res

    if order["status"] != "PAYMENT_PENDING":
        res = {
            "ok": False,
            "error_code": "INVALID_ORDER_STATE",
            "message": f"Order {order['id']} is currently '{order['status']}' and does not require payment sync.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "sync_captured_payment", "BLOCKED", inputs, res)
        conn.close()
        return res

    new_tracking = f"BD-{random.randint(8100000, 8999999)}"
    cur.execute("UPDATE orders SET status = 'CONFIRMED' WHERE id = ?", (order["id"],))
    cur.execute("UPDATE shipments SET tracking_id = ? WHERE order_id = ?", (new_tracking, order["id"]))
    ensure_ticket(
        conn,
        session_id,
        customer_id=customer["id"],
        order_id=order["id"],
        summary=f"Synced captured payment ({payment['gateway_ref']}) for {order['id']}; confirmed order and generated tracking {new_tracking}.",
    )
    cur.execute("UPDATE tickets SET status = 'RESOLVED_BY_MIRA', updated_at = ? WHERE id = ?", (utc_now_iso(), ticket_id))
    conn.commit()

    res = {
        "ok": True,
        "order_id": order["id"],
        "previous_status": "PAYMENT_PENDING",
        "new_status": "CONFIRMED",
        "gateway_ref": payment["gateway_ref"],
        "amount": payment["amount"],
        "carrier": shipment["carrier"] if shipment else "BlueDart",
        "tracking_id": new_tracking,
        "eta": shipment["eta"] if shipment else "Within 3 days",
        "ticket_id": ticket_id,
        "message": f"Payment {payment['gateway_ref']} ($ {payment['amount']:.2f}) synced! Order {order['id']} is now CONFIRMED with tracking {new_tracking}.",
    }
    email_meta = send_transactional_email(
        conn,
        session_id=session_id,
        customer=customer,
        subject=f"[NovaMart] Order Confirmed & Tracking Assigned — {order['id']}",
        category="PAYMENT_CONFIRMED",
        order_id=order["id"],
        reference_id=payment["gateway_ref"],
        amount=payment["amount"],
        body_text=(
            f"Hi {customer['name']},\n\n"
            f"Great news! Mira AI reconciled your captured {payment['method']} payment ({payment['gateway_ref']} — ${payment['amount']:.2f}).\n\n"
            f"• Order ID: {order['id']}\n"
            f"• New Status: CONFIRMED\n"
            f"• Courier: {res['carrier']} (Tracking: {new_tracking})\n"
            f"• Estimated Delivery: {res['eta']}\n"
            f"• Shipping Address: {order['shipping_address']}\n\n"
            f"Thank you for shopping with NovaMart!"
        ),
    )
    res["email_sent"] = email_meta
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "sync_captured_payment", "SUCCESS", inputs, res)
    conn.close()
    return res


def update_delivery_address(session_id: str, order_id: str, new_address: str) -> Dict[str, Any]:
    """Update the shipping address on an order ONLY if it has not been dispatched yet."""
    conn = get_connection()
    inputs = {"order_id": order_id, "new_address": new_address}
    customer, err = _require_verified_customer(conn, session_id, "update_delivery_address", inputs)
    if err:
        conn.close()
        return err

    order, err = _require_owned_order(conn, session_id, customer["id"], order_id, "update_delivery_address", inputs)
    if err:
        conn.close()
        return err

    if len(new_address.strip()) < 8:
        res = {
            "ok": False,
            "error_code": "INVALID_ADDRESS",
            "message": "Please provide a complete street address (at least 8 characters).",
        }
        conn.close()
        return res

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"], order_id=order["id"])
    shipment = dict_from_row(cur.execute("SELECT * FROM shipments WHERE order_id = ?", (order["id"],)).fetchone())

    # Guardrail: Block direct database edit if shipment is already dispatched / in transit / delivered!
    if order["status"] in ("IN_TRANSIT", "DELIVERED", "CANCELLED", "REFUNDED") or (
        shipment and shipment["status"] not in ("NOT_DISPATCHED",)
    ):
        if order["status"] == "IN_TRANSIT" and shipment:
            cur.execute(
                "UPDATE shipments SET status = 'ADDRESS_CHANGE_REQUESTED' WHERE order_id = ?",
                (order["id"],),
            )
            ensure_ticket(
                conn,
                session_id,
                customer_id=customer["id"],
                order_id=order["id"],
                summary=f"Order {order['id']} already IN_TRANSIT via {shipment['carrier']} ({shipment['tracking_id']}). Direct address edit blocked; logged courier reroute request to '{new_address}'.",
            )
            conn.commit()
            res = {
                "ok": False,
                "error_code": "ALREADY_DISPATCHED_COURIER_REQUEST_LOGGED",
                "order_id": order["id"],
                "order_status": order["status"],
                "carrier": shipment["carrier"],
                "tracking_id": shipment["tracking_id"],
                "current_hub": shipment["current_hub"],
                "ticket_id": ticket_id,
                "message": (
                    f"Logistics Guardrail: Direct address modification is locked because {order['id']} is already IN_TRANSIT "
                    f"with {shipment['carrier']} (Tracking: {shipment['tracking_id']} at {shipment['current_hub']}). "
                    f"A courier delivery-reroute request has been logged under Ticket {ticket_id}."
                ),
            }
        else:
            res = {
                "ok": False,
                "error_code": "ADDRESS_EDIT_NOT_ALLOWED",
                "message": f"Logistics Guardrail: Cannot change address for order {order['id']} in status '{order['status']}'.",
            }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "update_delivery_address", "BLOCKED", inputs, res)
        conn.close()
        return res

    old_address = order["shipping_address"]
    cur.execute("UPDATE orders SET shipping_address = ? WHERE id = ?", (new_address.strip(), order["id"]))
    ensure_ticket(
        conn,
        session_id,
        customer_id=customer["id"],
        order_id=order["id"],
        summary=f"Updated shipping address on {order['id']} prior to dispatch.",
    )
    cur.execute("UPDATE tickets SET status = 'RESOLVED_BY_MIRA', updated_at = ? WHERE id = ?", (utc_now_iso(), ticket_id))
    conn.commit()

    res = {
        "ok": True,
        "order_id": order["id"],
        "previous_address": old_address,
        "new_address": new_address.strip(),
        "eta": shipment["eta"] if shipment else None,
        "ticket_id": ticket_id,
        "message": f"Shipping address for {order['id']} updated successfully before dispatch.",
    }
    email_meta = send_transactional_email(
        conn,
        session_id=session_id,
        customer=customer,
        subject=f"[NovaMart] Delivery Address Updated — {order['id']}",
        category="ADDRESS_UPDATED",
        order_id=order["id"],
        reference_id=ticket_id,
        amount=order["total_amount"],
        body_text=(
            f"Hi {customer['name']},\n\n"
            f"Your shipping address for Order {order['id']} has been updated prior to courier dispatch:\n\n"
            f"• Previous Address: {old_address}\n"
            f"• Updated Address: {new_address.strip()}\n"
            f"• Expected Delivery: {res['eta'] or 'On Schedule'}\n\n"
            f"— NovaMart Customer Operations"
        ),
    )
    res["email_sent"] = email_meta
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "update_delivery_address", "SUCCESS", inputs, res)
    conn.close()
    return res


def process_refund(session_id: str, order_id: str, reason: str) -> Dict[str, Any]:
    """Process an automated Tier-1 refund subject to return-window (7 days) and monetary ($50) guardrails."""
    conn = get_connection()
    inputs = {"order_id": order_id, "reason": reason}
    customer, err = _require_verified_customer(conn, session_id, "process_refund", inputs)
    if err:
        conn.close()
        return err

    order, err = _require_owned_order(conn, session_id, customer["id"], order_id, "process_refund", inputs)
    if err:
        conn.close()
        return err

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"], order_id=order["id"])
    payment = dict_from_row(cur.execute("SELECT * FROM payments WHERE order_id = ?", (order["id"],)).fetchone())

    # Guardrail 1: Idempotency (never double-refund!)
    if order["status"] == "REFUNDED" or (payment and payment["status"] == "REFUNDED"):
        res = {
            "ok": True,
            "idempotent": True,
            "order_id": order["id"],
            "refund_ref": payment["refund_ref"] if payment else "EXISTING",
            "amount": order["total_amount"],
            "message": f"Order {order['id']} was already refunded (Ref: {payment['refund_ref'] if payment else 'EXISTING'}). Duplicate refund prevented.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "process_refund", "INFO", inputs, res)
        conn.close()
        return res

    # Guardrail 2: Must be DELIVERED for return/damage refund
    if order["status"] != "DELIVERED" or not order["delivered_at"]:
        res = {
            "ok": False,
            "error_code": "ORDER_NOT_DELIVERED",
            "message": f"Order {order['id']} has status '{order['status']}' and has not been delivered yet.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "process_refund", "BLOCKED", inputs, res)
        conn.close()
        return res

    # Guardrail 3: Return Window Check (7 days from delivery)
    delivered_dt = parse_iso(order["delivered_at"])
    days_since = (datetime.now(timezone.utc) - delivered_dt).days
    if days_since > RETURN_WINDOW_DAYS:
        ensure_ticket(
            conn,
            session_id,
            customer_id=customer["id"],
            order_id=order["id"],
            summary=f"Auto-refund denied on {order['id']}: delivered {days_since} days ago (policy window is {RETURN_WINDOW_DAYS} days).",
        )
        res = {
            "ok": False,
            "error_code": "RETURN_WINDOW_EXPIRED",
            "order_id": order["id"],
            "delivered_date": order["delivered_at"][:10],
            "days_since_delivery": days_since,
            "policy_window_days": RETURN_WINDOW_DAYS,
            "ticket_id": ticket_id,
            "message": (
                f"Policy Guardrail: Order {order['id']} was delivered on {order['delivered_at'][:10]} ({days_since} days ago), "
                f"which is outside the {RETURN_WINDOW_DAYS}-day return/refund window. Automated refund blocked. "
                f"Offer to escalate to a human supervisor if the customer wants a warranty/exception review."
            ),
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "process_refund", "BLOCKED", inputs, res)
        conn.close()
        return res

    # Guardrail 4: Tier-1 Monetary Cap ($50.00) -> Auto-escalate high-value refunds to Human Supervisor!
    amount = float(order["total_amount"])
    if amount > AUTO_REFUND_MAX_LIMIT:
        now = utc_now_iso()
        esc_summary = (
            f"High-value refund request (${amount:.2f}) for {order['id']} ({reason}). "
            f"Exceeds Mira Tier-1 auto-refund cap (${AUTO_REFUND_MAX_LIMIT:.2f}); escalated for Tier-2 Supervisor approval."
        )
        cur.execute(
            """
            UPDATE tickets
            SET status = 'ESCALATED_TO_HUMAN', priority = 'HIGH', escalated_to_human = 1,
                escalation_reason = ?, summary = ?, order_id = ?, customer_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (f"Amount ${amount:.2f} > Tier-1 limit ${AUTO_REFUND_MAX_LIMIT:.2f}", esc_summary, order["id"], customer["id"], now, ticket_id),
        )
        conn.commit()
        res = {
            "ok": False,
            "error_code": "EXCEEDS_TIER1_REFUND_LIMIT_ESCALATED",
            "order_id": order["id"],
            "amount": amount,
            "tier1_limit": AUTO_REFUND_MAX_LIMIT,
            "ticket_id": ticket_id,
            "escalated_to_human": True,
            "message": (
                f"RBAC Guardrail: Refund amount ${amount:.2f} exceeds Tier-1 automated refund limit (${AUTO_REFUND_MAX_LIMIT:.2f}). "
                f"Auto-refund blocked and Ticket {ticket_id} has been escalated to the Tier-2 Human Supervisor queue with priority HIGH."
            ),
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "process_refund", "BLOCKED", inputs, res)
        conn.close()
        return res

    # Passed all guardrails -> Execute instant refund!
    refund_ref = f"RFD_{uuid.uuid4().hex[:8].upper()}"
    now = utc_now_iso()
    cur.execute("UPDATE orders SET status = 'REFUNDED' WHERE id = ?", (order["id"],))
    cur.execute(
        "UPDATE payments SET status = 'REFUNDED', refund_ref = ?, updated_at = ? WHERE order_id = ?",
        (refund_ref, now, order["id"]),
    )
    ensure_ticket(
        conn,
        session_id,
        customer_id=customer["id"],
        order_id=order["id"],
        summary=f"Approved & processed instant Tier-1 refund of ${amount:.2f} ({refund_ref}) for {order['id']}. Reason: {reason}",
    )
    cur.execute("UPDATE tickets SET status = 'RESOLVED_BY_MIRA', updated_at = ? WHERE id = ?", (now, ticket_id))
    conn.commit()

    res = {
        "ok": True,
        "order_id": order["id"],
        "refund_amount": amount,
        "refund_ref": refund_ref,
        "payment_method": payment["method"] if payment else "Original Payment Method",
        "ticket_id": ticket_id,
        "message": f"Refund of ${amount:.2f} approved and processed (Ref: {refund_ref}) back to {payment['method'] if payment else 'original method'}.",
    }
    email_meta = send_transactional_email(
        conn,
        session_id=session_id,
        customer=customer,
        subject=f"[NovaMart] Refund Receipt (${amount:.2f}) — {order['id']}",
        category="REFUND_RECEIPT",
        order_id=order["id"],
        reference_id=refund_ref,
        amount=amount,
        body_text=(
            f"Hi {customer['name']},\n\n"
            f"Your refund for Order {order['id']} has been approved and processed:\n\n"
            f"• Refund Amount: ${amount:.2f}\n"
            f"• Refund Reference: {refund_ref}\n"
            f"• Destination: {res['payment_method']}\n"
            f"• Settlement Timeline: 2–4 Business Days\n"
            f"• Ticket ID: {ticket_id}\n\n"
            f"Thank you for shopping with NovaMart."
        ),
    )
    res["email_sent"] = email_meta
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "process_refund", "SUCCESS", inputs, res)
    conn.close()
    return res


def cancel_order(session_id: str, order_id: str, reason: str = "Customer requested cancellation") -> Dict[str, Any]:
    """Cancel an order before dispatch and auto-refund if within Tier-1 $50 cap (escalates > $50)."""
    conn = get_connection()
    inputs = {"order_id": order_id, "reason": reason}
    customer, err = _require_verified_customer(conn, session_id, "cancel_order", inputs)
    if err:
        conn.close()
        return err

    order, err = _require_owned_order(conn, session_id, customer["id"], order_id, "cancel_order", inputs)
    if err:
        conn.close()
        return err

    cur = conn.cursor()
    ticket_id = ensure_ticket(conn, session_id, customer_id=customer["id"], order_id=order["id"])
    payment = dict_from_row(cur.execute("SELECT * FROM payments WHERE order_id = ?", (order["id"],)).fetchone())
    shipment = dict_from_row(cur.execute("SELECT * FROM shipments WHERE order_id = ?", (order["id"],)).fetchone())

    if order["status"] in ("CANCELLED", "REFUNDED"):
        res = {
            "ok": True,
            "idempotent": True,
            "order_id": order["id"],
            "status": order["status"],
            "refund_ref": payment["refund_ref"] if payment else None,
            "message": f"Order {order['id']} is already {order['status']}.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "cancel_order", "INFO", inputs, res)
        conn.close()
        return res

    if order["status"] in ("IN_TRANSIT", "DELIVERED") or (shipment and shipment["status"] not in ("NOT_DISPATCHED",)):
        res = {
            "ok": False,
            "error_code": "CANNOT_CANCEL_AFTER_DISPATCH",
            "order_id": order["id"],
            "order_status": order["status"],
            "message": (
                f"Logistics Guardrail: Order {order['id']} is already '{order['status']}' and cannot be cancelled pre-dispatch. "
                + ("Use process_refund if it has been delivered and needs a return." if order["status"] == "DELIVERED" else "Customer may refuse doorstep delivery for return-to-origin.")
            ),
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "cancel_order", "BLOCKED", inputs, res)
        conn.close()
        return res

    amount = float(order["total_amount"])
    now = utc_now_iso()
    if payment and payment["status"] == "CAPTURED" and amount > AUTO_REFUND_MAX_LIMIT:
        esc_summary = (
            f"Cancellation + refund requested for {order['id']} (${amount:.2f}). "
            f"Exceeds Tier-1 auto-refund cap (${AUTO_REFUND_MAX_LIMIT:.2f}); escalated to Tier-2 Supervisor."
        )
        cur.execute(
            """
            UPDATE tickets
            SET status = 'ESCALATED_TO_HUMAN', priority = 'HIGH', escalated_to_human = 1,
                escalation_reason = ?, summary = ?, order_id = ?, customer_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (f"Cancellation refund ${amount:.2f} > ${AUTO_REFUND_MAX_LIMIT:.2f}", esc_summary, order["id"], customer["id"], now, ticket_id),
        )
        conn.commit()
        res = {
            "ok": False,
            "error_code": "EXCEEDS_TIER1_REFUND_LIMIT_ESCALATED",
            "order_id": order["id"],
            "amount": amount,
            "tier1_limit": AUTO_REFUND_MAX_LIMIT,
            "ticket_id": ticket_id,
            "message": f"RBAC Guardrail: Cancelling {order['id']} requires refunding ${amount:.2f} (> ${AUTO_REFUND_MAX_LIMIT:.2f} Tier-1 cap). Escalated under Ticket {ticket_id}.",
        }
        log_audit(conn, session_id, ticket_id, "Guardrail Engine", "cancel_order", "BLOCKED", inputs, res)
        conn.close()
        return res

    refund_ref = None
    if payment and payment["status"] == "CAPTURED":
        refund_ref = f"RFD_CXL_{uuid.uuid4().hex[:6].upper()}"
        cur.execute(
            "UPDATE payments SET status = 'REFUNDED', refund_ref = ?, updated_at = ? WHERE order_id = ?",
            (refund_ref, now, order["id"]),
        )

    cur.execute("UPDATE orders SET status = 'CANCELLED' WHERE id = ?", (order["id"],))
    cur.execute("UPDATE shipments SET status = 'CANCELLED', current_hub = 'Cancelled Before Dispatch' WHERE order_id = ?", (order["id"],))
    ensure_ticket(
        conn,
        session_id,
        customer_id=customer["id"],
        order_id=order["id"],
        summary=f"Cancelled order {order['id']} pre-dispatch" + (f" and refunded ${amount:.2f} ({refund_ref})." if refund_ref else "."),
    )
    cur.execute("UPDATE tickets SET status = 'RESOLVED_BY_MIRA', updated_at = ? WHERE id = ?", (now, ticket_id))
    conn.commit()

    res = {
        "ok": True,
        "order_id": order["id"],
        "new_status": "CANCELLED",
        "refund_amount": amount if refund_ref else 0.0,
        "refund_ref": refund_ref,
        "ticket_id": ticket_id,
        "message": f"Order {order['id']} cancelled before dispatch" + (f" and ${amount:.2f} refunded (Ref: {refund_ref})." if refund_ref else "."),
    }
    email_meta = send_transactional_email(
        conn,
        session_id=session_id,
        customer=customer,
        subject=f"[NovaMart] Order Cancelled — {order['id']}",
        category="ORDER_CANCELLED",
        order_id=order["id"],
        reference_id=refund_ref or ticket_id,
        amount=amount if refund_ref else 0.0,
        body_text=(
            f"Hi {customer['name']},\n\n"
            f"Your Order {order['id']} has been cancelled prior to dispatch.\n"
            + (f"• Refund Processed: ${amount:.2f} (Ref: {refund_ref})\n" if refund_ref else "")
            + f"• Ticket ID: {ticket_id}\n\n— NovaMart Customer Operations"
        ),
    )
    res["email_sent"] = email_meta
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "cancel_order", "SUCCESS", inputs, res)
    conn.close()
    return res


def search_knowledge_base(session_id: str, query: str) -> Dict[str, Any]:
    """Search public company policies, warranty rules, and product troubleshooting guides (no OTP required)."""
    conn = get_connection()
    cur = conn.cursor()
    session = cur.execute("SELECT ticket_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    ticket_id = session["ticket_id"] if session else None

    matches = search_kb(query, top_k=3)
    res = {
        "ok": True,
        "query": query,
        "matches": [
            {
                "id": m["id"],
                "category": m["category"],
                "title": m["title"],
                "content": m["content"],
                "similarity": m["similarity"],
            }
            for m in matches
        ],
        "message": f"Found {len(matches)} relevant knowledge base article(s)." if matches else "No matching KB articles found.",
    }
    log_audit(
        conn,
        session_id,
        ticket_id,
        "Mira AI (Tier-1)",
        "search_knowledge_base",
        "SUCCESS",
        {"query": query},
        {"matched_ids": [m["id"] for m in matches]},
    )
    conn.close()
    return res


def escalate_to_human(session_id: str, reason: str, order_id: Optional[str] = None) -> Dict[str, Any]:
    """Escalate the current conversation to a Tier-2 Human Customer Care Supervisor with a structured summary."""
    conn = get_connection()
    cur = conn.cursor()
    session = cur.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    cust_id = session["verified_customer_id"] if session else None
    ticket_id = ensure_ticket(
        conn,
        session_id,
        channel=session["channel"] if session else "chat",
        customer_id=cust_id,
        order_id=order_id,
    )
    now = utc_now_iso()
    cur.execute(
        """
        UPDATE tickets
        SET status = 'ESCALATED_TO_HUMAN', priority = 'HIGH', escalated_to_human = 1,
            escalation_reason = ?, summary = ?, updated_at = ?
        WHERE id = ?
        """,
        (reason, f"Escalated to Human Supervisor: {reason}", now, ticket_id),
    )
    conn.commit()

    res = {
        "ok": True,
        "ticket_id": ticket_id,
        "status": "ESCALATED_TO_HUMAN",
        "priority": "HIGH",
        "reason": reason,
        "message": f"Conversation escalated to Tier-2 Human Supervisor under Ticket {ticket_id}.",
    }
    log_audit(conn, session_id, ticket_id, "Mira AI (Tier-1)", "escalate_to_human", "SUCCESS", {"reason": reason, "order_id": order_id}, res)
    conn.close()
    return res


# =============================================================================
# TOOL REGISTRY & JSON SCHEMAS FOR LLM FUNCTION CALLING
# =============================================================================

TOOL_FUNCTIONS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "request_verification_otp": request_verification_otp,
    "verify_customer_otp": verify_customer_otp,
    "list_customer_orders": list_customer_orders,
    "get_order_details": get_order_details,
    "check_payment_status": check_payment_status,
    "sync_captured_payment": sync_captured_payment,
    "update_delivery_address": update_delivery_address,
    "process_refund": process_refund,
    "cancel_order": cancel_order,
    "search_knowledge_base": search_knowledge_base,
    "escalate_to_human": escalate_to_human,
}

OPENAI_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "request_verification_otp",
            "description": "Send a 6-digit verification OTP to the customer's registered phone number or email address. Always do this first before accessing any order data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "identifier": {"type": "string", "description": "Customer's phone number (e.g. 9876543210) or email address."}
                },
                "required": ["identifier"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_customer_otp",
            "description": "Verify the 6-digit OTP code given by the customer to unlock session permissions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "otp": {"type": "string", "description": "The 6-digit OTP code provided by the customer."}
                },
                "required": ["otp"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_customer_orders",
            "description": "List all orders belonging to the currently verified customer.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_details",
            "description": "Fetch full order items, status, shipping address, and courier tracking details for a specific order ID (e.g. ORD-1001).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID such as ORD-1001."}
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_payment_status",
            "description": "Check payment gateway transaction status and compare with OMS order status to spot payment discrepancies.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID such as ORD-1001."}
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sync_captured_payment",
            "description": "Sync a CAPTURED gateway payment with a stuck PAYMENT_PENDING order so the order becomes CONFIRMED with tracking.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID such as ORD-1001."}
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_delivery_address",
            "description": "Update the shipping address of an order if it has not been dispatched yet.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID such as ORD-1002."},
                    "new_address": {"type": "string", "description": "Complete new shipping address provided by the customer."},
                },
                "required": ["order_id", "new_address"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "process_refund",
            "description": "Process an automated refund for a delivered order (subject to 7-day return window and $50 Tier-1 refund cap).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID such as ORD-1004."},
                    "reason": {"type": "string", "description": "Reason for refund, e.g. 'Damaged item delivered'."},
                },
                "required": ["order_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_order",
            "description": "Cancel an order before it has been dispatched and issue an instant refund (within $50 Tier-1 cap).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order ID such as ORD-3001 or ORD-1002."},
                    "reason": {"type": "string", "description": "Reason for cancellation."},
                },
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge_base",
            "description": "Search NovaMart's official company return/refund/shipping policies, warranty terms, and device troubleshooting guides (earbuds Bluetooth reset, monitor USB-C/no-signal, keyboard pairing). Does NOT require OTP.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords or customer question, e.g. 'airbuds bluetooth pairing reset' or 'return window policy'."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": "Escalate the ticket to a human supervisor when requested by the customer or when a policy exception review is needed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Concise summary of why human intervention is required."},
                    "order_id": {"type": "string", "description": "Optional related order ID."},
                },
                "required": ["reason"],
            },
        },
    },
]
