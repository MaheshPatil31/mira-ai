import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from faker import Faker

from backend.database import DB_PATH, get_connection, init_db, is_postgres


def iso_days_ago(days: int, hours: int = 0) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days, hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def future_date_str(days: int) -> str:
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return dt.strftime("%Y-%m-%d")


def seed_database(reset: bool = False) -> dict:
    if reset and (is_postgres() or DB_PATH.exists()):
        conn = get_connection()
        cascade = " CASCADE" if is_postgres() else ""
        conn.executescript(
            f"""
            DROP TABLE IF EXISTS customer_emails{cascade};
            DROP TABLE IF EXISTS kb_chunks{cascade};
            DROP TABLE IF EXISTS kb_articles{cascade};
            DROP TABLE IF EXISTS audit_logs{cascade};
            DROP TABLE IF EXISTS tickets{cascade};
            DROP TABLE IF EXISTS sessions{cascade};
            DROP TABLE IF EXISTS shipments{cascade};
            DROP TABLE IF EXISTS payments{cascade};
            DROP TABLE IF EXISTS orders{cascade};
            DROP TABLE IF EXISTS customers{cascade};
            """
        )
        conn.commit()
        conn.close()

    init_db()
    conn = get_connection()
    cur = conn.cursor()

    existing = cur.execute("SELECT COUNT(*) AS cnt FROM customers").fetchone()["cnt"]
    if existing > 0 and not reset:
        conn.close()
        return {"seeded": False, "message": "Database already seeded. Use reset=True to re-seed."}

    # -------------------------------------------------------------------------
    # 1. HERO CUSTOMER + SECONDARY DEMO CUSTOMER
    # -------------------------------------------------------------------------
    hero_customers = [
        (
            "CUST-101",
            "Aarav Sharma",
            "aarav@example.com",
            "9876543210",
            "Gold",
            iso_days_ago(180),
        ),
        (
            "CUST-102",
            "Priya Nair",
            "priya@example.com",
            "9123456780",
            "Platinum",
            iso_days_ago(300),
        ),
    ]
    cur.executemany(
        "INSERT INTO customers (id, name, email, phone, tier, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        hero_customers,
    )

    # -------------------------------------------------------------------------
    # 2. THE 6 HERO SCENARIOS (All owned by Aarav Sharma - Phone: 9876543210)
    # -------------------------------------------------------------------------
    # ORD-1001: Payment CAPTURED in gateway, but order stuck in PAYMENT_PENDING
    # ORD-1002: Order PROCESSING (not dispatched), address change allowed
    # ORD-1003: Order IN_TRANSIT (already dispatched), direct address edit blocked -> courier request
    # ORD-1004: Delivered 2 days ago, damaged item, $28 (< $50 limit) -> auto-refund allowed
    # ORD-1005: Delivered 2 days ago, $240 (> $50 limit) -> guardrail blocks auto-refund -> human escalation
    # ORD-1006: Delivered 20 days ago (outside 7-day return window) -> policy blocks auto-refund
    hero_orders = [
        (
            "ORD-1001",
            "CUST-101",
            "PAYMENT_PENDING",
            42.00,
            json.dumps([{"name": "Nova Buds Wireless Earphones", "qty": 1, "price": 42.00}]),
            "42 MG Road, Indiranagar, Bengaluru 560038",
            iso_days_ago(0, hours=3),
            None,
        ),
        (
            "ORD-1002",
            "CUST-101",
            "PROCESSING",
            65.00,
            json.dumps([{"name": "Ergonomic Mechanical Keyboard", "qty": 1, "price": 65.00}]),
            "42 MG Road, Indiranagar, Bengaluru 560038",
            iso_days_ago(0, hours=6),
            None,
        ),
        (
            "ORD-1003",
            "CUST-101",
            "IN_TRANSIT",
            89.00,
            json.dumps([{"name": "USB-C 7-in-1 Docking Station", "qty": 1, "price": 89.00}]),
            "42 MG Road, Indiranagar, Bengaluru 560038",
            iso_days_ago(2),
            None,
        ),
        (
            "ORD-1004",
            "CUST-101",
            "DELIVERED",
            28.00,
            json.dumps([{"name": "Tempered Glass Desk Mat", "qty": 1, "price": 28.00}]),
            "42 MG Road, Indiranagar, Bengaluru 560038",
            iso_days_ago(5),
            iso_days_ago(2),
        ),
        (
            "ORD-1005",
            "CUST-101",
            "DELIVERED",
            240.00,
            json.dumps([{"name": "Nova UltraWide 29-inch Monitor", "qty": 1, "price": 240.00}]),
            "42 MG Road, Indiranagar, Bengaluru 560038",
            iso_days_ago(5),
            iso_days_ago(2),
        ),
        (
            "ORD-1006",
            "CUST-101",
            "DELIVERED",
            35.00,
            json.dumps([{"name": "Smart LED Desk Lamp", "qty": 1, "price": 35.00}]),
            "42 MG Road, Indiranagar, Bengaluru 560038",
            iso_days_ago(24),
            iso_days_ago(20),
        ),
    ]
    cur.executemany(
        """
        INSERT INTO orders (id, customer_id, status, total_amount, items_json, shipping_address, created_at, delivered_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        hero_orders,
    )

    hero_payments = [
        ("PAY-5001", "ORD-1001", "TXN_GW_884120", "UPI", "CAPTURED", 42.00, None, iso_days_ago(0, hours=3)),
        ("PAY-5002", "ORD-1002", "TXN_GW_884199", "Credit Card", "CAPTURED", 65.00, None, iso_days_ago(0, hours=6)),
        ("PAY-5003", "ORD-1003", "TXN_GW_883510", "Credit Card", "CAPTURED", 89.00, None, iso_days_ago(2)),
        ("PAY-5004", "ORD-1004", "TXN_GW_881904", "UPI", "CAPTURED", 28.00, None, iso_days_ago(5)),
        ("PAY-5005", "ORD-1005", "TXN_GW_881955", "Credit Card", "CAPTURED", 240.00, None, iso_days_ago(5)),
        ("PAY-5006", "ORD-1006", "TXN_GW_870112", "Debit Card", "CAPTURED", 35.00, None, iso_days_ago(24)),
    ]
    cur.executemany(
        """
        INSERT INTO payments (id, order_id, gateway_ref, method, status, amount, refund_ref, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        hero_payments,
    )

    hero_shipments = [
        ("SHP-7001", "ORD-1001", "BlueDart", "AWB-PENDING", "NOT_DISPATCHED", "Bengaluru Fulfillment Warehouse", future_date_str(3)),
        ("SHP-7002", "ORD-1002", "Delhivery", "DLV-992011", "NOT_DISPATCHED", "Bengaluru Packing Hub", future_date_str(2)),
        ("SHP-7003", "ORD-1003", "BlueDart", "BD-7748129", "IN_TRANSIT", "Bengaluru Airport Sorting Hub", future_date_str(1)),
        ("SHP-7004", "ORD-1004", "Delhivery", "DLV-881204", "DELIVERED", "Delivered to Customer", iso_days_ago(2)[:10]),
        ("SHP-7005", "ORD-1005", "FedEx", "FDX-4410982", "DELIVERED", "Delivered to Customer", iso_days_ago(2)[:10]),
        ("SHP-7006", "ORD-1006", "BlueDart", "BD-6619001", "DELIVERED", "Delivered to Customer", iso_days_ago(20)[:10]),
    ]
    cur.executemany(
        """
        INSERT INTO shipments (id, order_id, carrier, tracking_id, status, current_hub, eta)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        hero_shipments,
    )

    # -------------------------------------------------------------------------
    # 3. REALISTIC BACKGROUND COMPANY DATA (45 Extra Customers & Orders)
    # -------------------------------------------------------------------------
    fake = Faker("en_IN")
    Faker.seed(42)
    random.seed(42)

    catalog = [
        ("Wireless Mouse Pro", 19.00),
        ("Noise Cancelling Headphones", 129.00),
        ("Laptop Aluminum Stand", 32.00),
        ("1080p Webcam HD", 48.00),
        ("Portable SSD 1TB", 95.00),
        ("Braided Fast Charge Cable", 14.00),
        ("Smart Fitness Band", 54.00),
    ]
    tiers = ["Standard", "Standard", "Gold", "Platinum"]
    statuses = ["CONFIRMED", "PROCESSING", "IN_TRANSIT", "DELIVERED", "DELIVERED"]
    carriers = ["BlueDart", "Delhivery", "FedEx", "EcomExpress"]
    methods = ["UPI", "Credit Card", "Debit Card", "NetBanking"]

    for i in range(1, 46):
        cust_id = f"CUST-{200 + i}"
        name = fake.name()
        email = f"user{200 + i}@novamart.demo"
        phone = f"98100{10000 + i}"
        tier = random.choice(tiers)
        cur.execute(
            "INSERT INTO customers (id, name, email, phone, tier, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cust_id, name, email, phone, tier, iso_days_ago(random.randint(30, 365))),
        )

        ord_id = f"ORD-{2000 + i}"
        prod_name, price = random.choice(catalog)
        qty = random.choice([1, 1, 2])
        total = round(price * qty, 2)
        st = random.choice(statuses)
        days_old = random.randint(1, 18)
        created = iso_days_ago(days_old)
        delivered = iso_days_ago(max(0, days_old - 2)) if st == "DELIVERED" else None
        addr = fake.address().replace("\n", ", ")

        cur.execute(
            """
            INSERT INTO orders (id, customer_id, status, total_amount, items_json, shipping_address, created_at, delivered_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ord_id,
                cust_id,
                st,
                total,
                json.dumps([{"name": prod_name, "qty": qty, "price": price}]),
                addr,
                created,
                delivered,
            ),
        )

        cur.execute(
            """
            INSERT INTO payments (id, order_id, gateway_ref, method, status, amount, refund_ref, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"PAY-{6000 + i}",
                ord_id,
                f"TXN_GW_{910000 + i}",
                random.choice(methods),
                "CAPTURED",
                total,
                None,
                created,
            ),
        )

        shp_status = "DELIVERED" if st == "DELIVERED" else ("IN_TRANSIT" if st == "IN_TRANSIT" else "NOT_DISPATCHED")
        cur.execute(
            """
            INSERT INTO shipments (id, order_id, carrier, tracking_id, status, current_hub, eta)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"SHP-{8000 + i}",
                ord_id,
                random.choice(carriers),
                f"TRK-{770000 + i}",
                shp_status,
                "Delivered to Customer" if shp_status == "DELIVERED" else "Regional Hub",
                delivered[:10] if delivered else future_date_str(random.randint(1, 4)),
            ),
        )

    # Seed one historical resolved ticket + audit log so Admin Dashboard isn't blank initially
    cur.execute(
        """
        INSERT INTO tickets (id, session_id, customer_id, order_id, channel, status, priority, summary, escalated_to_human, escalation_reason, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "TKT-9000",
            "seed-session-0",
            "CUST-102",
            "ORD-2001",
            "voice",
            "RESOLVED_BY_MIRA",
            "LOW",
            "Customer checked delivery ETA via voice call; Mira verified OTP and provided live tracking.",
            0,
            None,
            iso_days_ago(0, hours=1),
            iso_days_ago(0, hours=1),
        ),
    )
    cur.execute(
        """
        INSERT INTO audit_logs (ticket_id, session_id, actor, action, status, input_json, result_json, timestamp)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "TKT-9000",
            "seed-session-0",
            "Mira AI (Tier-1)",
            "get_order_details",
            "SUCCESS",
            json.dumps({"order_id": "ORD-2001"}),
            json.dumps({"status": "IN_TRANSIT", "verified": True}),
            iso_days_ago(0, hours=1),
        ),
    )

    conn.commit()
    counts = {
        "customers": cur.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
        "orders": cur.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "payments": cur.execute("SELECT COUNT(*) FROM payments").fetchone()[0],
        "shipments": cur.execute("SELECT COUNT(*) FROM shipments").fetchone()[0],
    }
    conn.close()

    from backend.knowledge_base import ensure_kb_seeded, reset_kb_seed_cache
    if reset:
        reset_kb_seed_cache()
    ensure_kb_seeded()

    return {"seeded": True, "counts": counts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed Mira AI Customer Support database.")
    parser.add_argument("--reset", action="store_true", help="Drop and re-create all demo tables & scenarios.")
    args = parser.parse_args()
    result = seed_database(reset=args.reset)
    print(json.dumps(result, indent=2))
