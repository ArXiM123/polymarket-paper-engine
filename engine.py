"""Run public-data paper trading cycles."""

import argparse
from contextlib import closing
import json
import logging
from pathlib import Path
import signal
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time

from clob_client import CLOBClient
from dashboard import render_dashboard
from notifier import notify
import storage
from strategies import (check_maker_fills, load_watchlist, record_mark_to_market,
                        scan_pocket1_tail, scan_pocket2_unicorns, settle_orders)

LOG = logging.getLogger(__name__)


def at_least(minimum):
    def parse(value):
        amount = int(value)
        if amount < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return amount
    return parse


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run one cycle (default)")
    mode.add_argument("--loop", type=at_least(15), metavar="SECONDS")
    parser.add_argument("--dry-run", action="store_true", help="simulate without persistent writes")
    parser.add_argument("--db", type=Path, default=Path("data/paper_engine.db"))
    parser.add_argument("--watchlist", type=Path, default=Path("watchlist.json"))
    parser.add_argument("--docs-dir", type=Path, default=Path("docs"))
    parser.add_argument("--max-signal-age", type=at_least(0), metavar="SECONDS")
    parser.add_argument("--workers", type=at_least(1), default=8)
    args = parser.parse_args(argv)
    if args.max_signal_age is None:
        args.max_signal_age = 300 if args.loop else 1200
    return args


def connect(args):
    if not args.dry_run:
        return storage.init_db(args.db)
    conn = storage.init_db(":memory:")
    try:
        if args.db.is_file():
            with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                source.backup(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def run_cycle(conn, client, watchlist, args):
    now = int(time.time())
    started = time.monotonic()
    with conn:
        # Serialize cycles that share one ledger so orders and cash move together.
        conn.execute("BEGIN IMMEDIATE")
        events = settle_orders(conn, client, now)
        events.extend(check_maker_fills(conn, client, now))
        tail = scan_pocket1_tail(conn, client, now)
        whales = scan_pocket2_unicorns(conn, client, watchlist, now, args.max_signal_age,
                                       workers=args.workers)
        events.extend(tail.pop("events"))
        events.extend(whales.pop("events"))
        events.extend(record_mark_to_market(conn, client, now))
        summary = json.dumps(dict(tail=tail, unicorns=whales, events=len(events)), sort_keys=True)
        status = "PARTIAL" if tail["errors"] or whales["errors"] else "OK"
        storage.record_scan_run(conn, now, time.monotonic() - started, status, summary)

    if args.dry_run:
        with TemporaryDirectory(prefix="paper-engine-") as directory:
            render_dashboard(conn, directory, now)
    else:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        render_dashboard(conn, args.docs_dir, now)
        if events:
            notify(events)
    LOG.info("%s%s %s", "DRY RUN " if args.dry_run else "", status, summary)


def main(argv=None):
    args = arguments(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    handlers = {}

    def request_stop(_signum, _frame):
        stop.set()

    if args.loop:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, request_stop)
    try:
        watchlist = load_watchlist(args.watchlist)
        client = CLOBClient()
        with closing(connect(args)) as conn:
            while not stop.is_set():
                started = time.monotonic()
                try:
                    run_cycle(conn, client, watchlist, args)
                except (OSError, sqlite3.Error, ValueError, KeyError) as error:
                    LOG.error("Cycle failed (%s): %s", type(error).__name__, error)
                    if not args.loop:
                        return 1
                if not args.loop:
                    break
                stop.wait(max(0, args.loop - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 130
    except (OSError, sqlite3.Error, ValueError, KeyError) as error:
        LOG.error("Startup failed (%s): %s", type(error).__name__, error)
        return 1
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
