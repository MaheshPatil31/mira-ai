import re
from datetime import datetime, timezone
from typing import Any, Dict, List

from backend.database import get_connection, rows_to_dicts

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


def ensure_kb_seeded() -> None:
    conn = get_connection()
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
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur.execute(
        """
        INSERT INTO kb_articles (id, category, title, keywords, content, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (art_id, category.strip(), title.strip(), keywords.strip().lower(), content.strip(), now),
    )
    conn.commit()
    conn.close()
    return {"id": art_id, "category": category, "title": title, "keywords": keywords, "content": content, "updated_at": now}


def search_kb(query: str, top_k: int = 2) -> List[Dict[str, Any]]:
    ensure_kb_seeded()
    tokens = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) >= 2 and t not in {"the", "and", "for", "how", "what", "why", "can", "you", "my", "is", "not", "with"}]
    articles = list_kb_articles()
    scored = []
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
    return [item[1] for item in scored[:top_k]]
