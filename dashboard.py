"""Generate a standalone dashboard and its machine-readable state."""

from datetime import UTC, datetime
from html import escape
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from config import POCKETS
from storage import get_account, list_orders

COLORS = ("#65e8c1", "#a9a2ff")
LABELS = ("Pocket 1 · Tail", "Pocket 2 · Unicorns")
STYLE = """
*{box-sizing:border-box}body{margin:0;background:#10131a;color:#ecf0f7;
font:15px/1.5 system-ui,sans-serif}main{max-width:1260px;margin:auto;padding:32px 20px}
h1,h2,p{margin:0 0 12px}h1{font-size:clamp(25px,5vw,40px)}h2{font-size:19px}
section,article{background:#181d27;border:1px solid #2e3748;border-radius:12px;padding:18px}
section{margin-top:16px}.cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.value{font-size:26px;font-weight:700;font-variant-numeric:tabular-nums}
small,.muted{color:#b4bfd2}.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse}
td,th{text-align:left;padding:9px 10px;border-bottom:1px solid #2e3748}
th{white-space:nowrap;color:#c5cee0}td{min-width:80px;overflow-wrap:anywhere}td:first-child{white-space:nowrap}
svg{display:block;width:100%;height:auto}.legend{display:flex;flex-wrap:wrap;gap:18px}
@media(max-width:540px){main{padding:18px 10px}.cards{gap:8px}article{padding:10px}}
"""


def esc(value):
    return escape("—" if value is None else str(value), quote=True)


def utc(ts):
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC") if ts is not None else "—"


def num(value, digits=2):
    return f"{value:,.{digits}f}" if value is not None else "—"


def rows(conn, sql):
    return [dict(row) for row in conn.execute(sql)]


def collect_state(conn, now):
    snapshots = rows(conn, "SELECT * FROM equity_snapshots ORDER BY ts,id")
    accounts = []
    for pocket in POCKETS:
        account = dict(get_account(conn, pocket))
        latest = next((s for s in reversed(snapshots) if s["pocket"] == pocket), None)
        if latest:
            account.update({key: latest[key] for key in
                            ("reserved", "open_value", "equity", "drawdown_pct")})
        accounts.append(account)
    orders = [dict(o) for o in reversed(list_orders(conn))]
    for order in orders:
        if order["status"] == "OPEN":
            mark = order["mark_price"] if order["mark_price"] is not None else order["fill_price"]
            order["mtm_pnl_usdc"] = order["shares"] * mark - order["stake_usdc"]
    return dict(generated_at=now, accounts=accounts, orders=orders, equity_snapshots=snapshots,
                skipped_signals=rows(conn, "SELECT * FROM skipped_signals ORDER BY id DESC LIMIT 200"),
                scan_runs=rows(conn, "SELECT * FROM scan_runs ORDER BY id DESC LIMIT 50"))


def equity_chart(snapshots):
    legend = "".join(f'<span style="color:{color}">{label}</span>'
                     for color, label in zip(COLORS, LABELS))
    if not snapshots:
        return '<p class="muted">No equity snapshots yet.</p>'
    t_min, t_max = min(s["ts"] for s in snapshots), max(s["ts"] for s in snapshots)
    low, high = min(s["equity"] for s in snapshots), max(s["equity"] for s in snapshots)
    pad = max(1.0, (high - low) * 0.1)
    low, high = low - pad, high + pad
    plot = [
        '<svg viewBox="0 0 760 240" role="img" aria-label="Equity in USDC over time">',
    ]
    for step in range(5):
        y = 12 + step * 48
        tick = high - step * (high - low) / 4
        plot.append(f'<path d="M92 {y}H746" stroke="#394355"/>'
                    f'<text x="0" y="{y + 4}" fill="#b4bfd2" font-size="12">{esc(num(tick))}</text>')
    for pocket, color in zip(POCKETS, COLORS):
        points = [(92 + 654 * (s["ts"] - t_min) / max(1, t_max - t_min),
                   12 + 192 * (high - s["equity"]) / (high - low))
                  for s in snapshots if s["pocket"] == pocket]
        if points:
            coords = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
            x, y = points[-1]
            plot.append(f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="2"/>'
                        f'<circle cx="{x:.2f}" cy="{y:.2f}" r="3" fill="{color}"/>')
    plot.append(f'<text x="92" y="228" fill="#b4bfd2" font-size="12">{esc(utc(t_min))}</text>')
    if t_max != t_min:
        plot.append(f'<text x="746" y="228" text-anchor="end" fill="#b4bfd2" '
                    f'font-size="12">{esc(utc(t_max))}</text>')
    return "".join(plot) + f'</svg><div class="legend">{legend}</div>'


def table(title, headers, records):
    head = "".join(f'<th scope="col">{esc(header)}</th>' for header in headers)
    body = "".join("<tr>" + "".join(f"<td>{esc(value)}</td>" for value in row) + "</tr>"
                   for row in records)
    if not body:
        body = f'<tr><td class="muted" colspan="{len(headers)}">No records</td></tr>'
    return (f'<section><h2>{esc(title)}</h2><div class="scroll"><table>'
            f'<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div></section>')


def render(state):
    cards = []
    for account, label in zip(state["accounts"], LABELS):
        equity = num(account.get("equity", account["cash"]))
        access = "Entries paused" if account["paused"] else "Entries enabled"
        cards.append(f"<article><h2>{esc(label)}</h2><div class='value'>{esc(equity)} USDC</div>"
                     f"<small>{esc(access)} · Cash {esc(num(account['cash']))} · "
                     f"Drawdown {esc(num(account.get('drawdown_pct', 0)))}%</small></article>")
    orders = state["orders"]
    common = ("Pocket", "Market", "Outcome", "Stake (USDC)")
    def base(order):
        return order["pocket"], order["title"], order["outcome"], num(order["stake_usdc"])

    pending = table("Pending Maker Orders", common + ("Limit", "Expires"),
                    (base(o) + (num(o["limit_price"], 4), utc(o["expires_at"]))
                     for o in orders if o["status"] == "PENDING_MAKER"))
    opened = table("Open Positions", common + ("Fill", "Shares", "Bid mark", "MTM PnL"),
                   (base(o) + (num(o["fill_price"], 4), num(o["shares"]), num(o["mark_price"], 4),
                               num(o["mtm_pnl_usdc"]))
                    for o in orders if o["status"] == "OPEN"))
    closed = table("Closed Trade History", common + ("Status", "Payout", "PnL", "Closed"),
                   (base(o) + (o["reason"] or o["status"], num(o["payout_usdc"]),
                               num(o["pnl_usdc"]), utc(o["closed_at"]))
                    for o in orders if o["status"] in ("SETTLED", "EXPIRED")))
    audit = table("Skipped Signals Audit Log", ("Time", "Pocket", "Market", "Reason", "Detail", "Wallet"),
                  ((utc(r["ts"]), r["pocket"], r["title"], r["reason"], r["detail"], r["wallet"])
                   for r in state["skipped_signals"]))
    scans = table("Recent Scan Runs", ("Started", "Duration (s)", "Status", "Summary"),
                  ((utc(r["ts"]), num(r["duration_sec"]), r["status"], r["summary"])
                   for r in state["scan_runs"]))
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Polymarket Paper Engine</title>'
            f'<style>{STYLE}</style></head><body><main><h1>Polymarket Paper Engine</h1>'
            f'<p class="muted">Updated {esc(utc(state["generated_at"]))}</p>'
            f'<div class="cards">{"".join(cards)}</div><section><h2>Equity</h2>'
            f'{equity_chart(state["equity_snapshots"])}</section>'
            f'{pending}{opened}{closed}{audit}{scans}</main></body></html>')


def atomic_write(path, content):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp",
                            delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temp.replace(path)
        finally:
            handle.close()
            temp.unlink(missing_ok=True)


def render_dashboard(conn, docs_dir, now):
    state = collect_state(conn, now)
    directory = Path(docs_dir)
    directory.mkdir(parents=True, exist_ok=True)
    atomic_write(directory / "index.html", render(state))
    atomic_write(directory / "state.json", json.dumps(state, ensure_ascii=False, allow_nan=False) + "\n")
