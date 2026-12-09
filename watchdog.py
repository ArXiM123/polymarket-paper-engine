"""Monitor a paper engine and deliver Telegram alerts and daily digests."""

import argparse
from contextlib import closing
from html import escape
import json
import math
from pathlib import Path
import signal
import sqlite3
import sys
import time

from config import POCKETS
from dashboard import atomic_write, utc
from notifier import send_telegram

DAY = 86400
ALERT_COOLDOWN = 6 * 3600
STATUSES = ("OK", "STALE", "ERROR_STREAK")


def inspect_db(path, now):
    health = dict(runs_24h=0, errors_24h=0, last_run_ts=None,
                  last_run_age_sec=None, consecutive_errors=0, pockets={})
    path = Path(path).resolve()
    if not path.exists():
        return health

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        counts = conn.execute("""
            SELECT count(*), count(CASE WHEN status != 'OK' THEN 1 END)
            FROM scan_runs WHERE ts BETWEEN ? AND ?
        """, (now - DAY, now)).fetchone()
        health["runs_24h"], health["errors_24h"] = counts
        recent = conn.execute("""
            SELECT ts, status FROM scan_runs ORDER BY ts DESC, id DESC
        """)
        for index, (ts, status) in enumerate(recent):
            if index == 0:
                health.update(last_run_ts=ts, last_run_age_sec=now - ts)
            if status == "OK":
                break
            health["consecutive_errors"] += 1

        for pocket in POCKETS:
            account = conn.execute(
                "SELECT cash, paused FROM accounts WHERE pocket=?", (pocket,)
            ).fetchone()
            if account is None:
                continue
            snapshot = conn.execute("""
                SELECT equity, drawdown_pct FROM equity_snapshots
                WHERE pocket=? ORDER BY ts DESC, id DESC LIMIT 1
            """, (pocket,)).fetchone()
            pending, opened, settled, pnl = conn.execute("""
                SELECT count(CASE WHEN status='PENDING_MAKER' THEN 1 END),
                       count(CASE WHEN status='OPEN' THEN 1 END),
                       count(CASE WHEN status='SETTLED' THEN 1 END),
                       coalesce(sum(CASE WHEN status='SETTLED' THEN pnl_usdc END), 0)
                FROM orders WHERE pocket=?
            """, (pocket,)).fetchone()
            equity, drawdown = snapshot if snapshot else (account["cash"], 0)
            health["pockets"][pocket] = dict(
                equity=equity, drawdown_pct=drawdown, paused=bool(account["paused"]),
                pending_count=pending, open_count=opened, settled_count=settled,
                realized_pnl=pnl,
            )
    return health


def load_state(path):
    try:
        with path.open(encoding="utf-8") as handle:
            state = json.load(handle)
    except FileNotFoundError:
        return dict(alert_status="OK", last_alert_ts=None, last_heartbeat_ts=None)
    if not isinstance(state, dict) or state.get("alert_status") not in STATUSES:
        raise ValueError("Invalid watchdog state")
    for key in ("last_alert_ts", "last_heartbeat_ts"):
        if key not in state or (state[key] is not None and type(state[key]) is not int):
            raise ValueError("Invalid watchdog timestamp")
    return state


def format_message(label, heading, health):
    age = health["last_run_age_sec"]
    lines = [
        f"<b>{escape(label[:180], quote=True)} · {escape(heading, quote=True)}</b>",
        f"Last scan {utc(health['last_run_ts'])}" + (f" ({age:,} s ago)" if age is not None else ""),
        f"Past 24h · {health['runs_24h']:,} cycles · {health['errors_24h']:,} errors",
        f"Consecutive errors {health['consecutive_errors']:,}",
    ]
    for pocket in POCKETS:
        name = escape(pocket, quote=True)
        ledger = health["pockets"].get(pocket)
        if ledger is None:
            lines.append(f"<b>{name}</b> · Ledger unavailable")
            continue
        access = "paused" if ledger["paused"] else "enabled"
        lines.append(
            f"<b>{name}</b> · Equity {ledger['equity']:,.2f} USDC · "
            f"Drawdown {ledger['drawdown_pct']:.2f}% · Entries {access}\n"
            f"Open {ledger['open_count']:,} · Pending {ledger['pending_count']:,} · "
            f"Settled {ledger['settled_count']:,} · Realized PnL {ledger['realized_pnl']:+,.2f} USDC"
        )
    return "\n".join(lines)


def check(args, now):
    health = inspect_db(args.db, now)
    age = health["last_run_age_sec"]
    status = "OK"
    if age is None or age > args.stale_sec:
        status = "STALE"
    elif health["consecutive_errors"] >= args.error_streak:
        status = "ERROR_STREAK"

    def deliver(heading, *, silent=False):
        message = format_message(args.label, heading, health)
        if args.dry_run:
            print(message)
            return True
        return send_telegram(message, silent=True) if silent else send_telegram(message)

    if args.test:
        sent = deliver(f"Test status · {status}")
        if not args.dry_run:
            print("Telegram test succeeded" if sent else "Telegram test failed")
        return sent

    state = load_state(args.state_file)

    def persist(**changes):
        state.update(changes)
        if not args.dry_run:
            args.state_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(args.state_file, json.dumps(state) + "\n")

    previous = state["alert_status"]
    if status != "OK":
        last = state["last_alert_ts"]
        if status != previous or last is None or now - last >= ALERT_COOLDOWN:
            if not deliver(f"🚨 {status}"):
                return False
            persist(alert_status=status, last_alert_ts=now)
        return True

    if previous != "OK":
        if not deliver("✅ RECOVERED"):
            return False
        persist(alert_status="OK")

    last = state["last_heartbeat_ts"]
    if last is None or now - last >= args.heartbeat_hours * 3600:
        if not deliver("🟢 Daily Digest", silent=True):
            return False
        persist(last_heartbeat_ts=now)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/paper_engine.db"))
    parser.add_argument("--state-file", type=Path, default=Path("data/watchdog_state.json"))
    parser.add_argument("--label", default="ZTE-60s")
    parser.add_argument("--stale-sec", type=int, default=600)
    parser.add_argument("--error-streak", type=int, default=5)
    parser.add_argument("--heartbeat-hours", type=float, default=24.0)
    parser.add_argument("--loop", type=float, metavar="SECONDS")
    parser.add_argument("--test", action="store_true", help="send a one-off test status")
    parser.add_argument("--dry-run", action="store_true", help="print messages without delivery")
    args = parser.parse_args(argv)
    if args.stale_sec < 0 or args.error_streak < 1:
        parser.error("--stale-sec must be nonnegative and --error-streak must be positive")
    if not math.isfinite(args.heartbeat_hours) or args.heartbeat_hours <= 0:
        parser.error("--heartbeat-hours must be finite and positive")
    if args.loop is not None and (not math.isfinite(args.loop) or args.loop < 30):
        parser.error("--loop must be finite and at least 30 seconds")
    if not (args.dry_run or args.test) and args.db.resolve() == args.state_file.resolve():
        parser.error("--db and --state-file must be distinct")

    def run():
        try:
            return check(args, int(time.time()))
        except (OSError, sqlite3.Error, ValueError, OverflowError) as error:
            print(f"Watchdog check failed ({type(error).__name__})", file=sys.stderr)
            return False

    if args.loop is None or args.test:
        return 0 if run() else 1

    stopped = False

    def stop(signum, frame):
        nonlocal stopped
        stopped = True

    previous_handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        while not stopped:
            run()
            deadline = time.monotonic() + args.loop
            while not stopped and (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(remaining, 1))
    finally:
        for sig, previous in previous_handlers.items():
            signal.signal(sig, previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
