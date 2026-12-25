import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "mira_support.db"
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

_PG_POOL: Any = None
_PG_POOL_DSN: str = ""
_PG_POOL_LOCK = threading.Lock()


def get_database_url() -> str:
    """Return Postgres DATABASE_URL when configured (unless forced to local SQLite in CI tests)."""
    if os.getenv("MIRA_TEST_FORCE_LOCAL") == "1" and os.getenv("MIRA_TEST_USE_POSTGRES") != "1":
        return ""
    return (os.getenv("DATABASE_URL") or "").strip()


def is_postgres() -> bool:
    url = get_database_url()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def _translate_qmark_sql_for_pg(sql: str, has_params: bool) -> str:
    """
    Safely convert SQLite '?' placeholders to psycopg '%s' placeholders while
    leaving '?' inside single-quoted string literals untouched and escaping literal '%'.
    """
    out: List[str] = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == "?" and not in_single:
            out.append("%s")
        elif ch == "%" and has_params:
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class CompatRow(dict):
    """Row object matching sqlite3.Row: supports row['col'], row[0], row.get(), and dict(row)."""

    def __init__(self, columns: Sequence[str], values: Sequence[Any]):
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        return super().__getitem__(key)


class PostgresCompatCursor:
    def __init__(self, pg_cur: Any):
        self._cur = pg_cur
        self.lastrowid: Optional[int] = None

    def _wrap_row(self, row: Any) -> Optional[CompatRow]:
        if row is None or not self._cur.description:
            return None
        cols = [d.name if hasattr(d, "name") else d[0] for d in self._cur.description]
        return CompatRow(cols, row)

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> "PostgresCompatCursor":
        has_params = params is not None
        pg_sql = _translate_qmark_sql_for_pg(sql, has_params=has_params)
        stripped = pg_sql.strip().rstrip(";")
        upper = stripped.upper()

        needs_returning_id = (
            upper.startswith("INSERT INTO CUSTOMER_EMAILS") or upper.startswith("INSERT INTO AUDIT_LOGS")
        ) and "RETURNING " not in upper

        if needs_returning_id:
            pg_sql = stripped + " RETURNING id"

        if has_params:
            self._cur.execute(pg_sql, tuple(params))
        else:
            self._cur.execute(pg_sql)

        if needs_returning_id:
            r = self._cur.fetchone()
            self.lastrowid = int(r[0]) if r else None
        return self

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> "PostgresCompatCursor":
        pg_sql = _translate_qmark_sql_for_pg(sql, has_params=True)
        self._cur.executemany(pg_sql, [tuple(p) for p in seq_of_params])
        return self

    def fetchone(self) -> Optional[CompatRow]:
        return self._wrap_row(self._cur.fetchone())

    def fetchall(self) -> List[CompatRow]:
        if not self._cur.description:
            return []
        cols = [d.name if hasattr(d, "name") else d[0] for d in self._cur.description]
        return [CompatRow(cols, r) for r in self._cur.fetchall()]


class PostgresCompatConnection:
    def __init__(self, pg_conn: Any, pool: Any = None):
        self._conn = pg_conn
        self._pool = pool
        self._closed = False

    def cursor(self) -> PostgresCompatCursor:
        return PostgresCompatCursor(self._conn.cursor())

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> PostgresCompatCursor:
        cur = self.cursor()
        return cur.execute(sql, params)

    def executescript(self, script: str) -> None:
        cur = self._conn.cursor()
        for stmt in script.split(";"):
            s = stmt.strip()
            if s:
                cur.execute(s)

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pool is not None:
            self._pool.putconn(self._conn)
        else:
            self._conn.close()


def _get_or_create_pg_pool(dsn: str) -> Any:
    global _PG_POOL, _PG_POOL_DSN
    if _PG_POOL is not None and _PG_POOL_DSN == dsn:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None and _PG_POOL_DSN == dsn:
            return _PG_POOL
        if _PG_POOL is not None:
            try:
                _PG_POOL.close()
            except Exception:
                pass
            _PG_POOL = None
        from psycopg_pool import ConnectionPool

        min_size = max(1, int(os.getenv("DB_POOL_MIN_SIZE", "1")))
        max_size = max(min_size, int(os.getenv("DB_POOL_MAX_SIZE", "8")))
        _PG_POOL = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            max_idle=float(os.getenv("DB_POOL_MAX_IDLE_SECONDS", "240")),
            reconnect_timeout=float(os.getenv("DB_POOL_RECONNECT_TIMEOUT_SECONDS", "15")),
            kwargs={"prepare_threshold": None},
            check=ConnectionPool.check_connection,
            open=True,
        )
        _PG_POOL_DSN = dsn
        return _PG_POOL


def close_db_pool() -> None:
    global _PG_POOL, _PG_POOL_DSN
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            try:
                _PG_POOL.close()
            except Exception:
                pass
            _PG_POOL = None
            _PG_POOL_DSN = ""


def get_connection():
    if is_postgres():
        dsn = get_database_url()
        try:
            pool = _get_or_create_pg_pool(dsn)
            return PostgresCompatConnection(pool.getconn(), pool=pool)
        except ImportError:
            import psycopg

            pg_conn = psycopg.connect(dsn, prepare_threshold=None)
            return PostgresCompatConnection(pg_conn)

    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


POSTGRES_SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA extensions;

CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT UNIQUE NOT NULL,
    phone TEXT UNIQUE NOT NULL,
    tier TEXT NOT NULL DEFAULT 'Standard',
    created_at TEXT NOT NULL,
    password_hash TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    status TEXT NOT NULL,
    total_amount DOUBLE PRECISION NOT NULL,
    items_json TEXT NOT NULL,
    shipping_address TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    gateway_ref TEXT NOT NULL,
    method TEXT NOT NULL,
    status TEXT NOT NULL,
    amount DOUBLE PRECISION NOT NULL,
    refund_ref TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shipments (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    carrier TEXT NOT NULL,
    tracking_id TEXT NOT NULL,
    status TEXT NOT NULL,
    current_hub TEXT NOT NULL,
    eta TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    customer_id TEXT,
    order_id TEXT,
    channel TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL DEFAULT 'OPEN',
    priority TEXT NOT NULL DEFAULT 'MEDIUM',
    summary TEXT NOT NULL,
    escalated_to_human INTEGER NOT NULL DEFAULT 0,
    escalation_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGSERIAL PRIMARY KEY,
    ticket_id TEXT,
    session_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    input_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL DEFAULT 'chat',
    verified_customer_id TEXT,
    pending_customer_id TEXT,
    otp_code TEXT,
    ticket_id TEXT,
    human_takeover INTEGER NOT NULL DEFAULT 0,
    supervisor_name TEXT,
    messages_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    closed_at TEXT
);

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'ACTIVE';
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS closed_at TEXT;
ALTER TABLE customers ADD COLUMN IF NOT EXISTS password_hash TEXT;

CREATE TABLE IF NOT EXISTS kb_articles (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    keywords TEXT NOT NULL,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_chunks (
    id BIGSERIAL PRIMARY KEY,
    article_id TEXT NOT NULL REFERENCES kb_articles(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding extensions.vector(768) NOT NULL,
    embedding_model TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (article_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS customer_emails (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT,
    customer_id TEXT,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    category TEXT NOT NULL,
    order_id TEXT,
    reference_id TEXT,
    amount DOUBLE PRECISION,
    body_text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_customer_id ON orders(customer_id);
CREATE INDEX IF NOT EXISTS idx_payments_order_id ON payments(order_id);
CREATE INDEX IF NOT EXISTS idx_shipments_order_id ON shipments(order_id);
CREATE INDEX IF NOT EXISTS idx_tickets_session_id ON tickets(session_id);
CREATE INDEX IF NOT EXISTS idx_tickets_updated_at ON tickets(updated_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_session_id ON audit_logs(session_id);
CREATE INDEX IF NOT EXISTS idx_customer_emails_session_id ON customer_emails(session_id);
CREATE INDEX IF NOT EXISTS idx_customer_emails_customer_id ON customer_emails(customer_id);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_article_id ON kb_chunks(article_id);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding_hnsw ON kb_chunks USING hnsw (embedding extensions.vector_cosine_ops);

ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE payments ENABLE ROW LEVEL SECURITY;
ALTER TABLE shipments ENABLE ROW LEVEL SECURITY;
ALTER TABLE tickets ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_articles ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_emails ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON customers, orders, payments, shipments, tickets, audit_logs, sessions, kb_articles, kb_chunks, customer_emails FROM anon, authenticated;

DROP POLICY IF EXISTS "service_role_all_customers" ON customers;
CREATE POLICY "service_role_all_customers" ON customers FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_orders" ON orders;
CREATE POLICY "service_role_all_orders" ON orders FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_payments" ON payments;
CREATE POLICY "service_role_all_payments" ON payments FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_shipments" ON shipments;
CREATE POLICY "service_role_all_shipments" ON shipments FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_tickets" ON tickets;
CREATE POLICY "service_role_all_tickets" ON tickets FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_audit_logs" ON audit_logs;
CREATE POLICY "service_role_all_audit_logs" ON audit_logs FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_sessions" ON sessions;
CREATE POLICY "service_role_all_sessions" ON sessions FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_kb_articles" ON kb_articles;
CREATE POLICY "service_role_all_kb_articles" ON kb_articles FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_kb_chunks" ON kb_chunks;
CREATE POLICY "service_role_all_kb_chunks" ON kb_chunks FOR ALL TO service_role USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS "service_role_all_customer_emails" ON customer_emails;
CREATE POLICY "service_role_all_customer_emails" ON customer_emails FOR ALL TO service_role USING (true) WITH CHECK (true);
"""


def init_db() -> None:
    conn = get_connection()
    if is_postgres():
        conn.executescript(POSTGRES_SCHEMA_SQL)
        conn.commit()
        conn.close()
        return

    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS customers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            tier TEXT NOT NULL DEFAULT 'Standard',
            created_at TEXT NOT NULL,
            password_hash TEXT
        );

        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL,
            status TEXT NOT NULL,
            total_amount REAL NOT NULL,
            items_json TEXT NOT NULL,
            shipping_address TEXT NOT NULL,
            created_at TEXT NOT NULL,
            delivered_at TEXT,
            FOREIGN KEY (customer_id) REFERENCES customers(id)
        );

        CREATE TABLE IF NOT EXISTS payments (
            id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            gateway_ref TEXT NOT NULL,
            method TEXT NOT NULL,
            status TEXT NOT NULL,
            amount REAL NOT NULL,
            refund_ref TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        );

        CREATE TABLE IF NOT EXISTS shipments (
            id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            carrier TEXT NOT NULL,
            tracking_id TEXT NOT NULL,
            status TEXT NOT NULL,
            current_hub TEXT NOT NULL,
            eta TEXT NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        );

        CREATE TABLE IF NOT EXISTS tickets (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            customer_id TEXT,
            order_id TEXT,
            channel TEXT NOT NULL DEFAULT 'chat',
            status TEXT NOT NULL DEFAULT 'OPEN',
            priority TEXT NOT NULL DEFAULT 'MEDIUM',
            summary TEXT NOT NULL,
            escalated_to_human INTEGER NOT NULL DEFAULT 0,
            escalation_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT,
            session_id TEXT NOT NULL,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL,
            input_json TEXT NOT NULL,
            result_json TEXT NOT NULL,
            timestamp TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            channel TEXT NOT NULL DEFAULT 'chat',
            verified_customer_id TEXT,
            pending_customer_id TEXT,
            otp_code TEXT,
            ticket_id TEXT,
            human_takeover INTEGER NOT NULL DEFAULT 0,
            supervisor_name TEXT,
            messages_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            closed_at TEXT
        );

        CREATE TABLE IF NOT EXISTS kb_articles (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            keywords TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS customer_emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            customer_id TEXT,
            to_email TEXT NOT NULL,
            subject TEXT NOT NULL,
            category TEXT NOT NULL,
            order_id TEXT,
            reference_id TEXT,
            amount REAL,
            body_text TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )

    existing_cols = {row["name"] for row in cur.execute("PRAGMA table_info(sessions)").fetchall()}
    customer_cols = {row["name"] for row in cur.execute("PRAGMA table_info(customers)").fetchall()}
    if "password_hash" not in customer_cols:
        cur.execute("ALTER TABLE customers ADD COLUMN password_hash TEXT;")
    if "human_takeover" not in existing_cols:
        cur.execute("ALTER TABLE sessions ADD COLUMN human_takeover INTEGER NOT NULL DEFAULT 0;")
    if "supervisor_name" not in existing_cols:
        cur.execute("ALTER TABLE sessions ADD COLUMN supervisor_name TEXT;")
    if "status" not in existing_cols:
        cur.execute("ALTER TABLE sessions ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE';")
    if "closed_at" not in existing_cols:
        cur.execute("ALTER TABLE sessions ADD COLUMN closed_at TEXT;")

    conn.commit()
    conn.close()


def dict_from_row(row: Optional[Any]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    data = dict(row)
    if "items_json" in data and isinstance(data["items_json"], str):
        try:
            data["items"] = json.loads(data["items_json"])
        except json.JSONDecodeError:
            data["items"] = []
    return data


def rows_to_dicts(rows: List[Any]) -> List[Dict[str, Any]]:
    return [dict_from_row(r) for r in rows if r is not None]
