"""Small, dependency-free JWT account layer for NovaMart customers."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from typing import Any, Dict, Optional

from backend.database import dict_from_row, get_connection


JWT_SECRET = os.getenv("MIRA_JWT_SECRET", "change-this-mira-secret-in-production")
JWT_TTL_SECONDS = 60 * 60 * 24 * 30


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 180_000)
    return f"pbkdf2_sha256$180000${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt, expected = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), _unb64(salt), int(rounds))
        return hmac.compare_digest(_b64(digest), expected)
    except (TypeError, ValueError):
        return False


def create_access_token(customer_id: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps({"sub": customer_id, "exp": int(time.time()) + JWT_TTL_SECONDS}, separators=(",", ":")).encode())
    signature = _b64(hmac.new(JWT_SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def customer_from_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        header, payload, signature = token.split(".", 2)
        expected = _b64(hmac.new(JWT_SECRET.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        claims = json.loads(_unb64(payload))
        if int(claims.get("exp", 0)) < int(time.time()):
            return None
        conn = get_connection()
        customer = dict_from_row(conn.execute("SELECT id, name, email, phone, tier, created_at FROM customers WHERE id = ?", (claims.get("sub"),)).fetchone())
        conn.close()
        return customer
    except Exception:
        return None


def create_customer_account(name: str, email: str, phone: str, password: str) -> Dict[str, Any]:
    customer_id = f"CUST-NEW-{uuid.uuid4().hex[:10].upper()}"
    conn = get_connection()
    try:
        existing = conn.execute("SELECT id FROM customers WHERE LOWER(email) = LOWER(?) OR phone = ?", (email, phone)).fetchone()
        if existing:
            raise ValueError("An account already exists with that email or phone number.")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        conn.execute(
            "INSERT INTO customers (id, name, email, phone, tier, created_at, password_hash) VALUES (?, ?, ?, ?, 'Standard', ?, ?)",
            (customer_id, name, email, phone, now, hash_password(password)),
        )
        conn.commit()
        customer = dict_from_row(conn.execute("SELECT id, name, email, phone, tier, created_at FROM customers WHERE id = ?", (customer_id,)).fetchone())
        return customer
    finally:
        conn.close()


def login_customer(email: str, password: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    customer = dict_from_row(conn.execute("SELECT * FROM customers WHERE LOWER(email) = LOWER(?)", (email,)).fetchone())
    conn.close()
    if not customer or not customer.get("password_hash") or not verify_password(password, customer["password_hash"]):
        return None
    customer.pop("password_hash", None)
    customer.pop("items", None)
    return customer
