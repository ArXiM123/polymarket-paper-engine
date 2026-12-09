"""Compare two paper engines from dashboard state or read-only SQLite ledgers."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from statistics import mean, median
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from config import POCKET1, POCKET2, POCKETS
from dashboard import STYLE, atomic_write, collect_state, num, table, utc

FILLED = ("OPEN", "SETTLED")
MAX_STATE_BYTES = 20 * 1024 * 1024


class _HttpOnlyRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme.lower() not in ("http", "https"):
            raise ValueError("Blocked non-HTTP(S) redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = build_opener(_HttpOnlyRedirectHandler())


def urlopen(request, timeout=15):
    return _OPENER.open(request, timeout=timeout)


def load_state(source, now=None):
    source = str(source)
    if source.lower().startswith(("http://", "https://")):
        request = Request(source, headers={"User-Agent": "PolymarketABCompare/1.0"})
        try:
            with urlopen(request, timeout=15) as response:
                raw = response.read(MAX_STATE_BYTES + 1)
                if len(raw) > MAX_STATE_BYTES:
                    raise ValueError("Remote dashboard state exceeds size limit")
                state = json.loads(raw.decode("utf-8-sig"))
        except HTTPError as error:
            error.close()
            raise
    else:
        path = Path(source).resolve()
        if path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                return collect_state(conn, int(time.time()) if now is None else now)
        if path.suffix.lower() != ".json":
            raise ValueError("Unsupported source")
        if path.stat().st_size > MAX_STATE_BYTES:
            raise ValueError("Local dashboard state exceeds size limit")
        with path.open(encoding="utf-8-sig") as handle:
            state = json.load(handle)
    if not isinstance(state, dict) or "generated_at" not in state:
        raise ValueError("Expected dashboard state")
    for key in ("accounts", "orders", "scan_runs", "skipped_signals"):
        if not isinstance(state.get(key), list) or not all(isinstance(row, dict) for row in state[key]):
            raise ValueError("Expected dashboard records")
    return state


def percentage(numerator, denominator):
    return numerator / denominator * 100 if denominator else None


def pocket_metrics(account, orders, reasons, pocket):
    counts = Counter(order["status"] for order in orders)
    opened = [order for order in orders if order["status"] == "OPEN"]
    settled = [order for order in orders if order["status"] == "SETTLED"]
    filled = len(opened) + len(settled)
    slippages = [order["slippage_cents"] for order in opened + settled
                 if order.get("slippage_cents") is not None]
    pnl = sum(order.get("pnl_usdc") or 0 for order in settled)
    stake = sum(order["stake_usdc"] for order in settled)
    wins = sum((order.get("payout_usdc") or 0) > 0 for order in settled)
    return dict(
        equity=account.get("equity", account.get("cash")),
        cash=account.get("cash"),
        drawdown_pct=account.get("drawdown_pct", 0) if account else None,
        paused=bool(account["paused"]) if "paused" in account else None,
        n_total=len(orders),
        n_pending=counts["PENDING_MAKER"],
        n_open=len(opened),
        n_settled=len(settled),
        n_expired=counts["EXPIRED"],
        fill_rate_pct=percentage(filled, filled + counts["EXPIRED"]) if pocket == POCKET1 else None,
        win_rate_pct=percentage(wins, len(settled)),
        realized_pnl_usdc=pnl,
        realized_roi_pct=percentage(pnl, stake),
        mtm_pnl_usdc=sum(order.get("mtm_pnl_usdc") or 0 for order in opened),
        avg_slippage_cents=mean(slippages) if pocket == POCKET2 and slippages else None,
        top_skipped_reasons=dict(reasons.most_common(5)),
    )


def instance_metrics(state, label):
    runs = state["scan_runs"]
    timestamps = sorted(run["ts"] for run in runs)
    deltas = [right - left for left, right in zip(timestamps, timestamps[1:])]
    accounts = {account["pocket"]: account for account in state["accounts"]}
    return dict(
        label=label,
        operations=dict(
            generated_at=state["generated_at"],
            scan_runs_recent=len(runs),
            error_runs_recent=sum(run["status"] != "OK" for run in runs),
            avg_duration_sec=mean(run["duration_sec"] for run in runs) if runs else None,
            median_cadence_sec=median(deltas) if deltas else None,
        ),
        pockets={
            pocket: pocket_metrics(
                accounts.get(pocket, {}),
                [order for order in state["orders"] if order["pocket"] == pocket],
                Counter(row["reason"] for row in state["skipped_signals"] if row["pocket"] == pocket),
                pocket,
            )
            for pocket in POCKETS
        },
    )


def filled_markets(state):
    return {order["condition_id"]: order for order in state["orders"]
            if order["pocket"] == POCKET2 and order["status"] in FILLED}


def difference(a, b):
    return b - a if a is not None and b is not None else None


def head_to_head(state_a, state_b):
    markets_a, markets_b = filled_markets(state_a), filled_markets(state_b)
    matched = []
    for condition_id in sorted(markets_a.keys() & markets_b.keys()):
        a, b = markets_a[condition_id], markets_b[condition_id]
        price_a, price_b = a.get("fill_price"), b.get("fill_price")
        price_delta = difference(price_a, price_b)
        both_settled = a["status"] == b["status"] == "SETTLED"
        matched.append(dict(
            condition_id=condition_id, title=a.get("title") or b.get("title"),
            fill_price_a=price_a, fill_price_b=price_b,
            price_advantage_a_cents=price_delta * 100 if price_delta is not None else None,
            slippage_a=a.get("slippage_cents"), slippage_b=b.get("slippage_cents"),
            filled_at_delta_sec=difference(a.get("filled_at"), b.get("filled_at")),
            pnl_a=a.get("pnl_usdc") if both_settled else None,
            pnl_b=b.get("pnl_usdc") if both_settled else None,
        ))
    return dict(matched_markets=matched, only_in_a_count=len(markets_a.keys() - markets_b.keys()),
                only_in_b_count=len(markets_b.keys() - markets_a.keys()))


def compare(state_a, state_b, a_label="ZTE-60s", b_label="Cloud-15m"):
    return dict(a=instance_metrics(state_a, a_label), b=instance_metrics(state_b, b_label),
                pocket2_head_to_head=head_to_head(state_a, state_b))


OPERATIONS = {
    "generated_at": "Generated at", "scan_runs_recent": "Recent scans",
    "error_runs_recent": "Recent errors", "avg_duration_sec": "Average scan duration (s)",
    "median_cadence_sec": "Median scan cadence (s)",
}
LEDGER = {
    "equity": "Equity (USDC)", "cash": "Cash (USDC)", "drawdown_pct": "Drawdown (%)",
    "paused": "Entries paused", "n_total": "Total orders", "n_pending": "Pending",
    "n_open": "Open", "n_settled": "Settled", "n_expired": "Expired",
    "fill_rate_pct": "Fill rate (%)", "win_rate_pct": "Win rate (%)",
    "realized_pnl_usdc": "Realized PnL (USDC)", "realized_roi_pct": "Realized ROI (%)",
    "mtm_pnl_usdc": "Mark-to-market PnL (USDC)", "avg_slippage_cents": "Average slippage (¢)",
    "top_skipped_reasons": "Top skipped reasons (recent)",
}
MATCHED = {
    "condition_id": "Condition ID", "title": "Market",
    "fill_price_a": "A fill", "fill_price_b": "B fill",
    "price_advantage_a_cents": "A price advantage (¢)", "slippage_a": "A slippage (¢)",
    "slippage_b": "B slippage (¢)", "filled_at_delta_sec": "A lead (s)",
    "pnl_a": "A PnL (USDC)", "pnl_b": "B PnL (USDC)",
}


def display(key, value):
    if key == "generated_at":
        return utc(value)
    if isinstance(value, dict):
        return ", ".join(f"{reason} ({count})" for reason, count in value.items()) or "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if key.startswith("fill_price_"):
        return num(value, 4)
    return num(value) if value is None or isinstance(value, float) else str(value)


def sections(report):
    a, b = report["a"], report["b"]
    columns = ("Metric", f"A · {a['label']}", f"B · {b['label']}")
    pairs = [("Operations", OPERATIONS, a["operations"], b["operations"])]
    pairs.extend((pocket, LEDGER, a["pockets"][pocket], b["pockets"][pocket]) for pocket in POCKETS)
    for title, metrics, left, right in pairs:
        yield title, columns, [(label, display(key, left[key]), display(key, right[key]))
                               for key, label in metrics.items()]
    head = report["pocket2_head_to_head"]
    yield "Pocket 2 market coverage", columns, [
        ("Filled exclusively", head["only_in_a_count"], head["only_in_b_count"]),
        ("Matched markets", len(head["matched_markets"]), len(head["matched_markets"])),
    ]


def render_html(report):
    summary = "".join(table(title, headers, rows) for title, headers, rows in sections(report))
    matched = table("Pocket 2 matched markets", tuple(MATCHED.values()),
                    (tuple(display(key, row[key]) for key in MATCHED)
                     for row in report["pocket2_head_to_head"]["matched_markets"]))
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Paper Engine A/B Comparison</title>'
            f'<style>{STYLE}</style></head><body><main><h1>Paper Engine A/B Comparison</h1>'
            f'{summary}<p class="muted">Positive price advantage means A paid less. '
            f'A positive lead means A filled earlier.</p>{matched}</main></body></html>')


def print_summary(report):
    for title, headers, rows in sections(report):
        print(f"\n{title}\n  {headers[1]} | {headers[2]}")
        for metric, a, b in rows:
            print(f"  {metric:<25} {a} | {b}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--a-source", required=True, help="URL, JSON file, or SQLite database")
    parser.add_argument("--b-source", required=True, help="URL, JSON file, or SQLite database")
    parser.add_argument("--a-label", default="ZTE-60s")
    parser.add_argument("--b-label", default="Cloud-15m")
    parser.add_argument("--out-html", type=Path, default=Path("reports/ab_comparison.html"))
    parser.add_argument("--out-json", type=Path, default=Path("reports/ab_comparison.json"))
    args = parser.parse_args(argv)
    try:
        destinations = {args.out_html.resolve(), args.out_json.resolve()}
        local_sources = {Path(source).resolve() for source in (args.a_source, args.b_source)
                         if not source.lower().startswith(("http://", "https://"))}
        if len(destinations) != 2 or destinations & local_sources:
            parser.error("report paths must be distinct and cannot overwrite a source")
        now = int(time.time())
        report = compare(load_state(args.a_source, now), load_state(args.b_source, now),
                         args.a_label, args.b_label)
        outputs = ((args.out_html, render_html(report)),
                   (args.out_json, json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n"))
        for path, content in outputs:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, content)
        print_summary(report)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as error:
        print(f"A/B comparison failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
