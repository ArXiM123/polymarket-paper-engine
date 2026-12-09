"""Monthly zero-bias Non-Sports watchlist refresher for Pocket 2 (Unicorns + Pro50).

Runs the proven unbiased pipeline from ../polymarket-backtest (order=id --ascending
on Non-Sports windows -> trade collection -> 250 active non-MM non-sports wallets ->
walk-forward out-of-sample scoring -> export pro_30_edge5 + pro_50_profitable).
"""

import argparse
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys

_SENSITIVE_ENV_WORDS = ("TOKEN", "SECRET", "KEY", "PASS", "TELEGRAM", "LIVE_TRADING", "JURISDICTION")


def sanitized_env():
    return {k: v for k, v in os.environ.items()
            if not any(word in k.upper() for word in _SENSITIVE_ENV_WORDS)}


def build_windows(days: int, count: int) -> list[tuple[str, str]]:
    """Build evenly spaced chronological 4-day windows across the last `days` days."""
    now = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = now - timedelta(days=days)
    step = max(4, days // max(1, count))
    windows = []
    cur = start
    while cur < now - timedelta(days=1) and len(windows) < count:
        end = min(now, cur + timedelta(days=4))
        windows.append((
            cur.strftime("%Y-%m-%dT00:00:00Z"),
            end.strftime("%Y-%m-%dT23:59:59Z"),
        ))
        cur += timedelta(days=step)
    return windows


def export_watchlist(results_json: Path, out_path: Path, source_label: str) -> tuple[int, int]:
    res = json.loads(results_json.read_text(encoding="utf-8"))
    ws = res["wallet_stats"]

    def pack(wallets):
        rows = []
        for w in wallets:
            s = ws[w]
            rows.append({
                "wallet": w,
                "train_n_indep": s["train_n_indep"],
                "train_win_rate_pct": round(s["train_win_rate_pct"], 2) if s["train_win_rate_pct"] is not None else None,
                "train_edge_pp": round(s["train_edge_pp"], 2) if s["train_edge_pp"] is not None else None,
                "train_maker_roi_pct": round(s["train_maker_roi_pct"], 2) if s["train_maker_roi_pct"] is not None else None,
                "train_max_dd_pct": round(s["train_max_dd_pct"], 2) if s["train_max_dd_pct"] is not None else None,
                "train_non_sports_share_pct": round(s["train_non_sports_share_pct"], 1) if s["train_non_sports_share_pct"] is not None else None,
                "test_n_indep": s["test_n_indep"],
                "test_maker_roi_pct": round(s["test_maker_roi_pct"], 2) if s["test_maker_roi_pct"] is not None else None,
            })
        rows.sort(key=lambda x: -(x["train_edge_pp"] or -999))
        return rows

    unicorns = pack(res["cohorts"]["pro_30_edge5"]["wallets"])
    pros = pack(res["cohorts"]["pro_50_profitable"]["wallets"])
    payload = {
        "refreshed_at": datetime.now(UTC).isoformat(),
        "generated_from": source_label,
        "persistence": res.get("persistence", {}),
        "pro_30_edge5_unicorns": unicorns,
        "pro_50_profitable_pros": pros,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(unicorns), len(pros)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backtest-dir", type=Path,
                        default=Path(__file__).resolve().parent.parent / "polymarket-backtest")
    parser.add_argument("--days", type=int, default=110)
    parser.add_argument("--windows", type=int, default=12)
    parser.add_argument("--top-wallets", type=int, default=250)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent / "watchlist.json")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print exact commands without executing live network collection")
    args = parser.parse_args(argv)

    bt = args.backtest_dir.resolve()
    seed_db = bt / "data" / "refresh_nonsports_seed.db"
    pro_db = bt / "data" / "refresh_pro_wallets.db"
    rep_dir = bt / "reports_refresh"
    py = sys.executable

    cmds = []
    for w_min, w_max in build_windows(args.days, args.windows):
        cmds.append([
            py, str(bt / "collect.py"), "--db", str(seed_db), "--skip-sports",
            "--order", "id", "--ascending", "--min-volume", "2000",
            "--target-markets", "120", "--workers", str(args.workers),
            "--end-date-min", w_min, "--end-date-max", w_max,
        ])
    cmds.append([
        py, str(bt / "collect_trades.py"), "--db", str(seed_db),
        "--min-volume", "10000", "--min-cash", "50", "--max-pages", "4",
        "--workers", str(args.workers),
    ])
    cmds.append([
        py, str(bt / "collect_pro_wallets.py"), "--source-db", str(seed_db),
        "--out-db", str(pro_db), "--top-wallets", str(args.top_wallets),
        "--min-cash", "50", "--max-wallet-pages", "2", "--workers", str(args.workers),
    ])
    cmds.append([
        py, str(bt / "backtest_a_pro.py"), "--db", str(pro_db), "--reports-dir", str(rep_dir),
    ])

    if args.dry_run:
        print(f"Planned {len(cmds)} pipeline steps -> {args.out}:")
        for i, cmd in enumerate(cmds, 1):
            print(f"  {i:2d}. {' '.join(cmd)}")
        return 0

    for path in (seed_db, pro_db):
        if path.exists():
            path.unlink()
    child_env = sanitized_env()
    for cmd in cmds:
        print("RUN:", " ".join(cmd), flush=True)
        res = subprocess.run(cmd, cwd=str(bt), env=child_env)
        if res.returncode != 0:
            return res.returncode

    n_u, n_p = export_watchlist(rep_dir / "a_pro_results.json", args.out,
                                f"refresh_pro_wallets.db ({args.days}d, {args.top_wallets} non-sports wallets)")
    print(f"Updated {args.out}: {n_u} unicorns, {n_p} pro_50 wallets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
