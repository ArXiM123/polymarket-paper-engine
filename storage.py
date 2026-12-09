"""SQLite ledger for the two paper accounts."""

from pathlib import Path
import sqlite3

from config import INITIAL_EQUITY, POCKETS

ACTIVE = ("OPEN", "PENDING_MAKER")
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    pocket TEXT PRIMARY KEY, cash REAL NOT NULL, peak_equity REAL NOT NULL,
    paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY, pocket TEXT NOT NULL REFERENCES accounts(pocket),
    condition_id TEXT NOT NULL, token_id TEXT NOT NULL,
    title TEXT NOT NULL, event_slug TEXT NOT NULL, category TEXT NOT NULL,
    correlation_group TEXT NOT NULL, outcome TEXT NOT NULL,
    outcome_index INTEGER NOT NULL CHECK(outcome_index IN (0,1)),
    status TEXT NOT NULL CHECK(status IN ('PENDING_MAKER','OPEN','SETTLED','EXPIRED')),
    stake_usdc REAL NOT NULL CHECK(stake_usdc > 0),
    limit_price REAL, fill_price REAL, shares REAL,
    created_at INTEGER NOT NULL, expires_at INTEGER, filled_at INTEGER, closed_at INTEGER,
    mark_price REAL, payout_usdc REAL, pnl_usdc REAL, reason TEXT,
    wallet TEXT, tier TEXT, whale_price REAL, slippage_cents REAL,
    UNIQUE(pocket, condition_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_cluster
ON orders(pocket, correlation_group) WHERE status IN ('OPEN','PENDING_MAKER');
CREATE INDEX IF NOT EXISTS order_status ON orders(status);
CREATE TABLE IF NOT EXISTS skipped_signals (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, pocket TEXT NOT NULL REFERENCES accounts(pocket),
    condition_id TEXT, title TEXT, reason TEXT NOT NULL, detail TEXT, wallet TEXT
);
CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, pocket TEXT NOT NULL REFERENCES accounts(pocket),
    cash REAL NOT NULL, reserved REAL NOT NULL, open_value REAL NOT NULL,
    equity REAL NOT NULL, peak_equity REAL NOT NULL, drawdown_pct REAL NOT NULL,
    paused INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, duration_sec REAL NOT NULL,
    status TEXT NOT NULL, summary TEXT NOT NULL
);
"""
ORDER_COLUMNS = frozenset("""
    pocket condition_id token_id title event_slug category correlation_group
    outcome outcome_index status stake_usdc limit_price fill_price shares created_at
    expires_at filled_at closed_at mark_price payout_usdc pnl_usdc reason wallet tier
    whale_price slippage_cents
""".split())


def init_db(db_path):
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        with conn:
            conn.executemany("INSERT OR IGNORE INTO accounts VALUES (?, ?, ?, 0)",
                             ((p, INITIAL_EQUITY, INITIAL_EQUITY) for p in POCKETS))
    except BaseException:
        conn.close()
        raise
    return conn


def get_account(conn, pocket):
    return conn.execute("SELECT * FROM accounts WHERE pocket=?", (pocket,)).fetchone()


def list_orders(conn, pocket=None, statuses=()):
    sql = "SELECT * FROM orders WHERE 1=1"
    args = []
    if pocket is not None:
        sql += " AND pocket=?"
        args.append(pocket)
    if statuses:
        sql += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
        args.extend(statuses)
    return conn.execute(sql + " ORDER BY id", args).fetchall()


def has_active_cluster(conn, pocket, correlation_group):
    return conn.execute("""
        SELECT 1 FROM orders WHERE pocket=? AND correlation_group=?
        AND status IN ('OPEN','PENDING_MAKER')
    """, (pocket, correlation_group)).fetchone() is not None


def has_order_for_market(conn, pocket, condition_id):
    return conn.execute("SELECT 1 FROM orders WHERE pocket=? AND condition_id=?",
                        (pocket, condition_id)).fetchone() is not None


def open_exposure_usdc(conn, pocket):
    return conn.execute("""
        SELECT coalesce(sum(stake_usdc), 0) FROM orders
        WHERE pocket=? AND status IN ('OPEN','PENDING_MAKER')
    """, (pocket,)).fetchone()[0]


def insert_order(conn, **fields):
    if not fields or fields.keys() - ORDER_COLUMNS:
        raise ValueError("Invalid order columns")
    columns = ", ".join(fields)
    values = ", ".join("?" for _ in fields)
    return conn.execute(f"INSERT INTO orders ({columns}) VALUES ({values})",
                        tuple(fields.values())).lastrowid


def update_order(conn, order_id, **fields):
    if not fields or fields.keys() - ORDER_COLUMNS:
        raise ValueError("Invalid order columns")
    assignments = ", ".join(f"{key}=?" for key in fields)
    conn.execute(f"UPDATE orders SET {assignments} WHERE id=?",
                 (*fields.values(), order_id))


def log_skipped(conn, ts, pocket, condition_id, title, reason, detail=None, wallet=None):
    conn.execute("""
        INSERT INTO skipped_signals(ts,pocket,condition_id,title,reason,detail,wallet)
        VALUES (?,?,?,?,?,?,?)
    """, (ts, pocket, condition_id, title, reason, detail, wallet))


def record_snapshot(conn, ts, pocket, cash, reserved, open_value, equity, peak, drawdown, paused):
    conn.execute("""
        INSERT INTO equity_snapshots(ts,pocket,cash,reserved,open_value,equity,
                                     peak_equity,drawdown_pct,paused)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (ts, pocket, cash, reserved, open_value, equity, peak, drawdown, paused))


def record_scan_run(conn, ts, duration_sec, status, summary):
    conn.execute("INSERT INTO scan_runs(ts,duration_sec,status,summary) VALUES (?,?,?,?)",
                 (ts, duration_sec, status, summary))
