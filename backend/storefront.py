import json
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from backend.database import dict_from_row, get_connection, rows_to_dicts

STORE_CATALOG: List[Dict[str, Any]] = [
    {
        "sku": "SKU-101",
        "name": "Nova AirBuds Lite",
        "category": "Audio",
        "price": 29.00,
        "badge": "Auto-Refund Eligible (< $50)",
        "icon": "🎧",
        "desc": "True wireless earbuds with ENC mic & 28-hour battery case.",
    },
    {
        "sku": "SKU-102",
        "name": "MagSafe Fast Wireless Pad",
        "category": "Charging",
        "price": 24.00,
        "badge": "Auto-Refund Eligible (< $50)",
        "icon": "⚡",
        "desc": "15W magnetic Qi2 aluminum desk charger with braided USB-C cable.",
    },
    {
        "sku": "SKU-103",
        "name": "Smart RGB Desk Lamp",
        "category": "Workspace",
        "price": 44.00,
        "badge": "Auto-Refund Eligible (< $50)",
        "icon": "💡",
        "desc": "Touch-dimmable eye-care LED bar with ambient backlight.",
    },
    {
        "sku": "SKU-104",
        "name": "KeyChrono Pro Mechanical Keyboard",
        "category": "Peripherals",
        "price": 119.00,
        "badge": "Triggers > $50 Guardrail",
        "icon": "⌨️",
        "desc": "Hot-swappable aluminum gasket mechanical keyboard (Wireless/USB-C).",
    },
    {
        "sku": "SKU-105",
        "name": "Nova ANC Studio Headphones",
        "category": "Audio",
        "price": 169.00,
        "badge": "Triggers > $50 Guardrail",
        "icon": "🎵",
        "desc": "45dB hybrid active noise cancellation with spatial audio.",
    },
    {
        "sku": "SKU-106",
        "name": "UltraSharp 4K 27-inch Creator Monitor",
        "category": "Displays",
        "price": 249.00,
        "badge": "Triggers > $50 Guardrail",
        "icon": "🖥️",
        "desc": "IPS Black 4K USB-C 90W hub monitor with factory color calibration.",
    },
]


class CheckoutItem(BaseModel):
    sku: str
    qty: int = 1


class StoreCheckoutRequest(BaseModel):
    customer_name: str
    customer_phone: str
    customer_email: str
    shipping_address: str
    payment_method: str = "UPI"
    scenario_mode: str = "normal"
    # scenario_mode options:
    # "normal"             -> PROCESSING + CAPTURED + NOT_DISPATCHED
    # "payment_glitch"     -> PAYMENT_PENDING + CAPTURED (webhook dropped!)
    # "in_transit"         -> IN_TRANSIT + CAPTURED (already dispatched)
    # "delivered_damaged"  -> DELIVERED today + CAPTURED (ready for refund test)
    # "delivered_expired"  -> DELIVERED 18 days ago + CAPTURED (outside 7d window)
    items: List[CheckoutItem]


class GlitchMutationRequest(BaseModel):
    glitch_type: str
    # "payment_glitch" | "dispatch_now" | "deliver_today" | "deliver_expired"


def _iso_offset(days: int = 0, hours: int = 0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(days=days, hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _date_offset(days: int = 0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return dt.strftime("%Y-%m-%d")


def get_catalog() -> List[Dict[str, Any]]:
    return STORE_CATALOG


def place_store_order(req: StoreCheckoutRequest) -> Dict[str, Any]:
    conn = get_connection()
    cur = conn.cursor()

    clean_phone = re.sub(r"\D", "", req.customer_phone.strip())
    if len(clean_phone) > 10 and clean_phone.startswith("91"):
        clean_phone = clean_phone[-10:]
    if len(clean_phone) < 10:
        conn.close()
        raise ValueError("Please enter a valid 10-digit phone number.")

    clean_email = req.customer_email.strip().lower()
    customer = dict_from_row(
        cur.execute(
            "SELECT * FROM customers WHERE phone = ? OR LOWER(email) = ?",
            (clean_phone, clean_email),
        ).fetchone()
    )

    if not customer:
        cust_count = cur.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        cust_id = f"CUST-{300 + cust_count}"
        cur.execute(
            "INSERT INTO customers (id, name, email, phone, tier, created_at) VALUES (?, ?, ?, ?, 'Gold', ?)",
            (cust_id, req.customer_name.strip(), clean_email, clean_phone, _iso_offset()),
        )
        conn.commit()
        customer = dict_from_row(cur.execute("SELECT * FROM customers WHERE id = ?", (cust_id,)).fetchone())

    sku_map = {p["sku"]: p for p in STORE_CATALOG}
    selected_products = []
    for item in req.items:
        prod = sku_map.get(item.sku)
        if not prod:
            continue
        qty = max(1, min(10, item.qty))
        selected_products.append((prod, qty))

    if not selected_products:
        conn.close()
        raise ValueError("Cart cannot be empty.")

    # Every selected product is an independent order. They still share the same
    # checkout customer, shipping address, payment method, and scenario mode.
    existing_store_orders = cur.execute("SELECT COUNT(*) FROM orders WHERE id LIKE 'ORD-3%'").fetchone()[0]
    mode = req.scenario_mode.strip().lower()
    orders = []
    for index, (prod, qty) in enumerate(selected_products):
        order_id = f"ORD-{3001 + existing_store_orders + index}"
        pay_id = f"PAY-{7001 + existing_store_orders + index}"
        shp_id = f"SHP-{9001 + existing_store_orders + index}"
        total_amount = round(prod["price"] * qty, 2)
        carrier = random.choice(["BlueDart", "Delhivery", "FedEx"])
        state = _build_store_order_state(mode, total_amount, carrier)
        created_at = state["created_at"]
        order_items = [{"name": prod["name"], "qty": qty, "price": prod["price"]}]
        cur.execute("INSERT INTO orders (id, customer_id, status, total_amount, items_json, shipping_address, created_at, delivered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (order_id, customer["id"], state["ord_status"], total_amount, json.dumps(order_items), req.shipping_address.strip(), created_at, state["delivered_at"]))
        cur.execute("INSERT INTO payments (id, order_id, gateway_ref, method, status, amount, refund_ref, updated_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)", (pay_id, order_id, f"TXN_GW_{random.randint(920000, 999999)}", req.payment_method, state["pay_status"], total_amount, created_at))
        cur.execute("INSERT INTO shipments (id, order_id, carrier, tracking_id, status, current_hub, eta) VALUES (?, ?, ?, ?, ?, ?, ?)", (shp_id, order_id, carrier, state["tracking_id"], state["shp_status"], state["hub"], state["eta"]))
        orders.append({"order_id": order_id, "total_amount": total_amount, "order_status": state["ord_status"], "payment_status": state["pay_status"], "shipment_status": state["shp_status"], "carrier": carrier, "tracking_id": state["tracking_id"], "items": order_items, "incident_note": state["incident_note"], "suggested_prompt": _suggest_prompt_for_mode(order_id, mode, total_amount)})
    conn.commit()
    conn.close()

    first = orders[0]
    return {
        "ok": True,
        "order_id": first["order_id"],
        "orders": orders,
        "customer": customer,
        "order_status": first["order_status"],
        "payment_status": first["payment_status"],
        "shipment_status": first["shipment_status"],
        "carrier": first["carrier"],
        "tracking_id": first["tracking_id"],
        "total_amount": round(sum(order["total_amount"] for order in orders), 2),
        "items": [item for order in orders for item in order["items"]],
        "incident_note": first["incident_note"],
        "suggested_prompt": first["suggested_prompt"],
    }


def _build_store_order_state(mode: str, total_amount: float, carrier: str) -> Dict[str, Any]:
    created_at = _iso_offset()
    delivered_at: Optional[str] = None
    if mode == "payment_glitch":
        return {"ord_status": "PAYMENT_PENDING", "pay_status": "CAPTURED", "shp_status": "NOT_DISPATCHED", "tracking_id": "AWB-PENDING", "hub": "Bengaluru Fulfillment Warehouse (Awaiting OMS Payment Sync)", "eta": _date_offset(3), "incident_note": "Simulated Webhook Drop: Money CAPTURED in gateway, but order stuck in PAYMENT_PENDING!", "created_at": created_at, "delivered_at": delivered_at}
    if mode == "in_transit":
        return {"ord_status": "IN_TRANSIT", "pay_status": "CAPTURED", "shp_status": "IN_TRANSIT", "tracking_id": f"{carrier[:2].upper()}-{random.randint(7100000, 7999999)}", "hub": "Mumbai Airport Sorting Hub", "eta": _date_offset(1), "incident_note": "Order already IN_TRANSIT — direct address edits & cancellations are locked by guardrail!", "created_at": _iso_offset(days=-1), "delivered_at": delivered_at}
    if mode == "delivered_damaged":
        return {"ord_status": "DELIVERED", "pay_status": "CAPTURED", "shp_status": "DELIVERED", "tracking_id": f"{carrier[:2].upper()}-{random.randint(7100000, 7999999)}", "hub": "Delivered to Customer", "eta": _date_offset(0), "incident_note": f"Delivered today (${total_amount:.2f}) — " + ("Eligible for Mira instant auto-refund (< $50)!" if total_amount <= 50 else "Exceeds $50 cap — Mira will auto-escalate to Tier-2 Supervisor!"), "created_at": _iso_offset(days=-2), "delivered_at": _iso_offset(hours=-3)}
    if mode == "delivered_expired":
        return {"ord_status": "DELIVERED", "pay_status": "CAPTURED", "shp_status": "DELIVERED", "tracking_id": f"{carrier[:2].upper()}-{random.randint(7100000, 7999999)}", "hub": "Delivered to Customer", "eta": _date_offset(-18), "incident_note": "Delivered 18 days ago — outside NovaMart's 7-day automated return window!", "created_at": _iso_offset(days=-21), "delivered_at": _iso_offset(days=-18)}
    return {"ord_status": "PROCESSING", "pay_status": "CAPTURED", "shp_status": "NOT_DISPATCHED", "tracking_id": f"{carrier[:2].upper()}-{random.randint(7100000, 7999999)}", "hub": "Bengaluru Packing Hub (Not Dispatched Yet)", "eta": _date_offset(2), "incident_note": "Normal Order (Not Dispatched) — test pre-dispatch address change or cancellation!", "created_at": created_at, "delivered_at": delivered_at}


def _suggest_prompt_for_mode(order_id: str, mode: str, amount: float) -> str:
    if mode == "payment_glitch":
        return f"Money was deducted for {order_id}, why is my order still showing payment pending?"
    if mode == "in_transit":
        return f"Change delivery address for {order_id} to 77 Residency Road, Bengaluru 560025"
    if mode == "delivered_damaged":
        return f"My item in {order_id} arrived damaged today, please issue a refund"
    if mode == "delivered_expired":
        return f"I want to return {order_id} and get a refund"
    return f"Please update delivery address for {order_id} to 102 HSR Layout Sector 2, Bengaluru 560102"


def get_customer_store_orders(phone: str) -> Dict[str, Any]:
    conn = get_connection()
    cur = conn.cursor()
    clean_phone = re.sub(r"\D", "", phone.strip())[-10:]
    customer = dict_from_row(cur.execute("SELECT * FROM customers WHERE phone = ?", (clean_phone,)).fetchone())
    if not customer:
        conn.close()
        return {"customer": None, "orders": []}

    orders = rows_to_dicts(
        cur.execute(
            """
            SELECT o.*, p.status AS payment_status, p.gateway_ref, p.refund_ref, p.method AS payment_method,
                   s.carrier, s.tracking_id, s.status AS shipment_status, s.current_hub, s.eta
            FROM orders o
            LEFT JOIN payments p ON p.order_id = o.id
            LEFT JOIN shipments s ON s.order_id = o.id
            WHERE o.customer_id = ?
            ORDER BY o.id DESC
            """,
            (customer["id"],),
        ).fetchall()
    )
    conn.close()
    return {"customer": customer, "orders": orders}


def inject_order_glitch(order_id: str, glitch_type: str) -> Dict[str, Any]:
    conn = get_connection()
    cur = conn.cursor()
    order = dict_from_row(cur.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    if not order:
        conn.close()
        raise ValueError(f"Order {order_id} not found.")

    if glitch_type == "payment_glitch":
        cur.execute("UPDATE orders SET status = 'PAYMENT_PENDING', delivered_at = NULL WHERE id = ?", (order_id,))
        cur.execute("UPDATE payments SET status = 'CAPTURED', refund_ref = NULL WHERE order_id = ?", (order_id,))
        cur.execute("UPDATE shipments SET status = 'NOT_DISPATCHED', tracking_id = 'AWB-PENDING', current_hub = 'Warehouse (Awaiting Sync)' WHERE order_id = ?", (order_id,))
    elif glitch_type == "dispatch_now":
        cur.execute("UPDATE orders SET status = 'IN_TRANSIT', delivered_at = NULL WHERE id = ?", (order_id,))
        cur.execute("UPDATE shipments SET status = 'IN_TRANSIT', current_hub = 'Regional Airport Hub' WHERE order_id = ?", (order_id,))
    elif glitch_type == "deliver_today":
        cur.execute("UPDATE orders SET status = 'DELIVERED', delivered_at = ? WHERE id = ?", (_iso_offset(hours=-1), order_id))
        cur.execute("UPDATE shipments SET status = 'DELIVERED', current_hub = 'Delivered to Customer' WHERE order_id = ?", (order_id,))
    elif glitch_type == "deliver_expired":
        cur.execute("UPDATE orders SET status = 'DELIVERED', delivered_at = ? WHERE id = ?", (_iso_offset(days=-18), order_id))
        cur.execute("UPDATE shipments SET status = 'DELIVERED', current_hub = 'Delivered to Customer' WHERE order_id = ?", (order_id,))
    else:
        conn.close()
        raise ValueError(f"Unknown glitch_type: {glitch_type}")

    conn.commit()
    conn.close()
    return {"ok": True, "order_id": order_id, "glitch_type": glitch_type}
