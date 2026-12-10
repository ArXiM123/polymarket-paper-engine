from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from classifiers import has_binary_release_risk
from clob_client import CLOBClient, get_maker_bid_price, parse_book, simulate_taker_buy
from config import POCKET1, POCKET2
from dashboard import render_dashboard
import engine
import storage
from strategies import (check_maker_fills, load_watchlist, record_mark_to_market,
                        scan_pocket1_tail, scan_pocket2_unicorns, settle_orders)

NOW = 1_800_000_000


def book(bid=0.49, ask=0.50):
    return {"bids": [{"price": str(bid), "size": "500"}],
            "asks": [{"price": str(ask), "size": "500"}],
            "tick_size": "0.001", "min_order_size": "5"}


def market(cid, title="Will the river reopen?", slug=None, prices=(0.5, 0.5)):
    return dict(conditionId=cid, question=title, events=[{"slug": slug or cid}],
                active=True, closed=False, volumeNum="15000",
                endDate=datetime.fromtimestamp(NOW + 12 * 3600, UTC).isoformat(),
                outcomePrices=json.dumps(prices), outcomes='["Yes","No"]',
                clobTokenIds=json.dumps([f"{cid}-yes", f"{cid}-no"]))


def print_row(cid="m", price=0.5, size=120, ts=NOW - 30, **overrides):
    return dict(dict(condition_id=cid, token_id=f"{cid}-yes", price=price, size=size,
                     timestamp=ts, outcome="Yes", outcome_index=0, side="BUY"),
                **overrides)


class FakeClient:
    def __init__(self):
        self.open_markets = []
        self.closed_markets = []
        self.books = {}
        self.wallets = {}
        self.prints = []
        self.wallet_calls = []

    def fetch_open_markets_window(self, end_min_iso, end_max_iso, min_vol, *, max_vol=None):
        return self.open_markets

    def fetch_markets_by_condition_ids(self, cids, closed=True):
        return [m for m in (self.closed_markets if closed else self.open_markets)
                if m["conditionId"] in cids]

    def fetch_book(self, token_id):
        return self.books.get(token_id, book())

    def fetch_wallet_trades(self, wallet, limit=20, min_cash=50):
        self.wallet_calls.append((wallet, limit, min_cash))
        return self.wallets.get(wallet, [])

    def fetch_market_trades(self, cid, limit=30):
        return self.prints


class BookTests(unittest.TestCase):
    def test_inverted_sort_and_top_five(self):
        bids = [{"price": str(p), "size": "10"} for p in (0.01, .1, .2, .3, .4, .49)]
        asks = [{"price": str(p), "size": "20"} for p in (.9, .8, .7, .6, .55, .50)]
        result = parse_book(dict(bids=bids, asks=asks, tick_size="0.01",
                                 min_order_size="5", last_trade_price="0.5"))
        self.assertEqual((result["best_bid"], result["best_ask"]), (.49, .50))
        self.assertAlmostEqual(result["bid_depth_usdc"], 14.9)
        self.assertAlmostEqual(result["ask_depth_usdc"], 63)
        self.assertAlmostEqual(result["spread"], .01)
        self.assertAlmostEqual(result["mid"], .495)
        self.assertEqual(result["tick_size"], .01)
        self.assertEqual(result["min_order_size"], 5)
        self.assertEqual(result["last_trade_price"], .5)

    def test_taker_vwap_depth_and_price_boundaries(self):
        parsed = parse_book({"asks": [{"price": price, "size": 20}
                                      for price in (.995, .6, .4, .005)]})
        fill = simulate_taker_buy(parsed, 14)
        self.assertEqual(fill, dict(vwap=14 / 30, shares=30, levels_used=2,
                                    best_ask=.005, worst_fill=.6))
        self.assertIsNone(simulate_taker_buy(parsed, 20.01))
        self.assertEqual(simulate_taker_buy(parsed, 20)["shares"], 40)

    def test_maker_grid_and_cross(self):
        for bid, ask, tick, expected in ((.967, .98, .01, .96), (.98, .98, .01, .97),
                                         (.99, .985, .01, .98), (None, .98, .01, .97),
                                         (.95, None, .01, None), (None, .01, .01, None)):
            with self.subTest(bid=bid, ask=ask):
                result = get_maker_bid_price(dict(best_bid=bid, best_ask=ask, tick_size=tick))
                self.assertEqual(result, expected)
                if result is not None:
                    self.assertLess(result, ask)


class ClientTests(unittest.TestCase):
    @patch("clob_client.urlopen")
    def test_condition_ids_are_repeated_in_batches(self, urlopen):
        urlopen.side_effect = lambda *a, **k: io.BytesIO(b"[]")
        client = CLOBClient()
        cids = [f"condition-{i}" for i in range(41)]
        self.assertEqual(client.fetch_markets_by_condition_ids(cids), [])
        queries = [parse_qs(urlsplit(c.args[0].full_url).query) for c in urlopen.call_args_list]
        self.assertEqual([len(q["condition_ids"]) for q in queries], [20, 20, 1])
        self.assertTrue(all(q["closed"] == ["true"] for q in queries))

    @patch("clob_client.time.sleep")
    @patch("clob_client.urlopen")
    def test_retry_and_query_contract(self, urlopen, sleep):
        urlopen.side_effect = [HTTPError("https://example.test", 429, "", {}, io.BytesIO()),
                               URLError("temporary"), io.BytesIO(b'{"data":[],"pagination":{}}'),
                               io.BytesIO(b"[]")]
        client = CLOBClient()
        self.assertEqual(client.fetch_wallet_trades("test"), [])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        request = urlopen.call_args_list[0].args[0]
        self.assertEqual(request.get_header("User-agent"), "PolymarketPaperEngine/1.0")
        self.assertEqual(parse_qs(urlsplit(request.full_url).query),
                         dict(user=["test"], limit=["20"], filter_type=["CASH"], filter_amount=["50"]))
        self.assertEqual(urlopen.call_args_list[0].kwargs["timeout"], 15)
        client.fetch_open_markets_window("start", "end", 2000, max_vol=30000)
        query = parse_qs(urlsplit(urlopen.call_args.args[0].full_url).query)
        self.assertEqual((query["order"], query["ascending"]), (["volumeNum"], ["false"]))
        self.assertEqual((query["volume_num_min"], query["volume_num_max"]), (["2000"], ["30000"]))


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.conn = storage.init_db(":memory:")
        self.addCleanup(self.conn.close)
        self.client = FakeClient()

    def tail_market(self, cid="m", title="Will the river reopen?"):
        self.client.open_markets.append(market(cid, title, prices=(.96, .04)))
        self.client.books[f"{cid}-yes"] = book(.96, .97)

    def pending(self):
        self.tail_market()
        self.assertEqual(scan_pocket1_tail(self.conn, self.client, NOW)["placed"], 1)
        self.assertEqual(self.cash(POCKET1), 975)
        return storage.list_orders(self.conn)[0]

    def cash(self, pocket):
        return storage.get_account(self.conn, pocket)["cash"]

    def reasons(self):
        return Counter(r["reason"] for r in self.conn.execute("SELECT reason FROM skipped_signals"))

    def test_release_risk_logs_and_clean_market_places(self):
        for i, (title, tag) in enumerate((("Next CPI print", "cpi"), ("May election", "election"),
                                         ("Arena Score", "arena score"),
                                         ("Titled Tuesday", "titled tuesday"))):
            self.assertEqual(has_binary_release_risk(title, ""), tag)
            self.tail_market(str(i), title)
        self.assertEqual(has_binary_release_risk("Is it published?", "arena-score"), "arena score")
        self.assertIsNone(has_binary_release_risk("Will the river reopen?", "river-reopening"))
        self.tail_market()
        result = scan_pocket1_tail(self.conn, self.client, NOW)
        self.assertEqual((result["placed"], self.reasons()["BINARY_RELEASE_RISK"]), (1, 4))
        order = storage.list_orders(self.conn)[0]
        self.assertEqual(order["expires_at"], NOW + 14400)

    def test_maker_strict_print_filters_and_fill(self):
        order = self.pending()
        self.client.prints = [
            print_row(price=.95, ts=NOW),
            print_row(price=.958, ts=NOW + 1),
            print_row(price=.95, ts=NOW + 1, token_id="m-no"),
            print_row(price=.95, ts=NOW + 9),
        ]
        self.assertEqual(check_maker_fills(self.conn, self.client, NOW + 2), [])
        self.client.prints.append(print_row(price=.957, ts=NOW + 1))
        event, = check_maker_fills(self.conn, self.client, NOW + 2)
        self.assertEqual((event["id"], event["status"], event["fill_price"]),
                         (order["id"], "OPEN", .96))
        self.assertAlmostEqual(event["shares"], 25 / .96)
        self.assertEqual(self.cash(POCKET1), 975)

    def test_live_ask_fill(self):
        self.pending()
        self.client.books["m-yes"] = book(.95, .96)
        self.assertEqual(check_maker_fills(self.conn, self.client, NOW + 1)[0]["type"], "filled")

    def test_runaway_expiry_and_no_double_refund(self):
        self.pending()
        self.client.books["m-yes"] = book(.975, .98)
        self.assertEqual(check_maker_fills(self.conn, self.client, NOW + 1), [])
        self.client.books["m-yes"] = book(.976, .98)
        self.assertEqual(check_maker_fills(self.conn, self.client, NOW + 2)[0]["reason"], "RUNAWAY_BID")
        self.assertEqual(self.cash(POCKET1), 1000)
        self.assertEqual(check_maker_fills(self.conn, self.client, NOW + 3), [])
        self.assertEqual(self.cash(POCKET1), 1000)

    def test_ttl_and_closed_pending_refund(self):
        order = self.pending()
        self.assertEqual(settle_orders(self.conn, self.client, order["expires_at"])[0]["reason"],
                         "TTL_EXPIRED")
        self.assertEqual(self.cash(POCKET1), 1000)
        self.tail_market("n")
        scan_pocket1_tail(self.conn, self.client, NOW)
        self.client.closed_markets = [market("n") | {"closed": True}]
        self.assertEqual(settle_orders(self.conn, self.client, NOW + 1)[0]["reason"], "MARKET_CLOSED")
        self.assertEqual(self.cash(POCKET1), 1000)

    def test_strict_settlement_and_cash_pnl(self):
        self.pending()
        self.client.books["m-yes"] = book(.95, .96)
        check_maker_fills(self.conn, self.client, NOW + 1)
        for closed, prices in ((False, [1, 0]), ("true", [1, 0]), (True, [.98, .02]),
                               (True, [.99, .011]), (True, [.5, .5])):
            self.client.closed_markets = [market("m", prices=prices) | {"closed": closed}]
            self.assertEqual(settle_orders(self.conn, self.client, NOW + 2), [])
        self.client.closed_markets = [market("m", prices=(.99, .01)) | {"closed": True}]
        event, = settle_orders(self.conn, self.client, NOW + 3)
        self.assertAlmostEqual(event["payout_usdc"], 25 / .96)
        self.assertAlmostEqual(event["pnl_usdc"], 25 / .96 - 25)
        self.assertAlmostEqual(self.cash(POCKET1), 975 + 25 / .96)
        self.assertEqual(settle_orders(self.conn, self.client, NOW + 4), [])

    def test_bursts_weighting_filters_and_priority_with_cluster_dedup(self):
        self.client.open_markets = [market("a", slug="same"), market("b", slug="same")]
        self.client.wallets = {
            "a-pro": [print_row("a", size=700)],
            "z-both": [print_row("b", price=.4, size=300), print_row("b", price=.6, size=300, ts=NOW-900),
                       print_row("b", price=.2, size=1000, ts=NOW-1100),
                       print_row("b", price=.2, size=1000, side="SELL"),
                       print_row("b", price=.2, size=1000, ts=NOW+1)],
        }
        result = scan_pocket2_unicorns(self.conn, self.client, {"a-pro": "PRO50", "z-both": "UNICORN+PRO50"},
                                       NOW, 1200, workers=2)
        self.assertEqual(result["placed"], 1)
        order, = storage.list_orders(self.conn)
        self.assertEqual((order["condition_id"], order["tier"], order["wallet"]),
                         ("b", "UNICORN+PRO50", "z-both"))
        self.assertAlmostEqual(order["whale_price"], .5)
        self.assertEqual(order["fill_price"], .5)
        self.assertEqual(self.cash(POCKET2), 975)
        self.assertEqual(self.reasons()["ACTIVE_CLUSTER"], 1)

    def test_sport_and_slippage_rejections(self):
        self.client.open_markets = [market("sport", "NBA playoffs"), market("slip"), market("edge")]
        self.client.wallets["w"] = [print_row(cid, size=700) for cid in ("sport", "slip", "edge")]
        self.client.books["slip-yes"] = book(.54, .5401)
        self.client.books["edge-yes"] = book(.53, .54)
        result = scan_pocket2_unicorns(self.conn, self.client, {"w": "UNICORN"}, NOW, 300)
        self.assertEqual(result["placed"], 1)
        self.assertEqual(storage.list_orders(self.conn)[0]["condition_id"], "edge")
        self.assertEqual(self.reasons(), {"SPORT": 1, "SLIPPAGE": 1})

    def test_trade_burst_cannot_span_more_than_fifteen_minutes(self):
        self.client.open_markets = [market("m")]
        self.client.wallets["w"] = [print_row(size=350, ts=NOW), print_row(size=350, ts=NOW-901)]
        result = scan_pocket2_unicorns(self.conn, self.client, {"w": "PRO50"}, NOW, 1200)
        self.assertEqual(result["scanned"], 0)

    def test_drawdown_pauses_at_exact_threshold(self):
        self.conn.execute("UPDATE accounts SET cash=750 WHERE pocket=?", (POCKET2,))
        events = record_mark_to_market(self.conn, self.client, NOW)
        self.assertEqual(events, [dict(type="circuit_breaker", pocket=POCKET2, drawdown_pct=25)])
        self.assertTrue(scan_pocket2_unicorns(self.conn, self.client, {"w": "UNICORN"}, NOW, 300)["paused"])
        self.assertEqual(self.client.wallet_calls, [])
        self.assertEqual(storage.get_account(self.conn, POCKET1)["paused"], 0)

    def test_exposure_limit_and_dry_run_rollback(self):
        for i in range(16):
            self.tail_market(str(i))
        result = scan_pocket1_tail(self.conn, self.client, NOW, True)
        self.assertEqual(result["placed"], 14)
        self.assertFalse(storage.list_orders(self.conn))
        self.assertFalse(self.reasons())
        self.assertEqual(self.cash(POCKET1), 1000)
        scan_pocket1_tail(self.conn, self.client, NOW)
        self.assertEqual(storage.open_exposure_usdc(self.conn, POCKET1), 350)
        self.assertEqual(self.reasons()["EXPOSURE_CAP"], 2)

    def test_mark_to_market_and_xss_safe_dashboard(self):
        hostile = '<img src=x onerror="alert(1)"> & </script>'
        self.tail_market("m", hostile)
        scan_pocket1_tail(self.conn, self.client, NOW)
        record_mark_to_market(self.conn, self.client, NOW)
        self.client.books["m-yes"] = book(.90, .96)
        check_maker_fills(self.conn, self.client, NOW + 1)
        record_mark_to_market(self.conn, self.client, NOW + 1)
        storage.log_skipped(self.conn, NOW, POCKET1, "m", hostile, hostile, hostile, hostile)
        with TemporaryDirectory() as directory:
            render_dashboard(self.conn, directory, NOW + 1)
            html = (Path(directory) / "index.html").read_text(encoding="utf-8")
            state = json.loads((Path(directory) / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn(hostile, html)
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", html)
        self.assertIn("<svg ", html)
        self.assertEqual(html.count("<polyline"), 2)
        self.assertAlmostEqual(state["orders"][0]["mtm_pnl_usdc"], 25 / .96 * .9 - 25)
        self.assertEqual(state["equity_snapshots"][0]["reserved"], 25)
        self.assertAlmostEqual(state["accounts"][0]["equity"], 975 + 25 / .96 * .9)


    def test_uma_description_and_tech_exclusions(self):
        uma_m = market("uma", "Will X happen tomorrow?", prices=(.96, .04))
        uma_m["description"] = "Resolved by a consensus of credible reporting or 50/50 split."
        tech_m = market("tech", "Will OpenAI ship GPT-6 tomorrow?", prices=(.96, .04))
        self.client.open_markets = [uma_m, tech_m]
        self.client.books["uma-yes"] = book(.96, .97)
        self.client.books["tech-yes"] = book(.96, .97)
        result = scan_pocket1_tail(self.conn, self.client, NOW)
        self.assertEqual(result["placed"], 0)
        reasons = self.reasons()
        self.assertEqual(reasons.get("UMA_DESCRIPTION_RISK"), 1)
        self.assertEqual(reasons.get("TECH_EXCLUDED"), 1)
        self.client.open_markets = [market("tech2", "Will Anthropic ship Claude 5?")]
        self.client.wallets["w"] = [print_row("tech2", price=0.5, size=700, ts=NOW)]
        p2 = scan_pocket2_unicorns(self.conn, self.client, {"w": "UNICORN"}, NOW, 1200)
        self.assertEqual(p2["placed"], 0)
        self.assertEqual(self.reasons().get("TECH_EXCLUDED"), 2)

    def test_p2_variant_b_price_and_burst_filters(self):
        self.client.open_markets = [market("small"), market("low"), market("high"), market("ok")]
        self.client.books["low-yes"] = book(.13, .14)
        self.client.books["high-yes"] = book(.80, .81)
        self.client.books["ok-yes"] = book(.79, .80)
        self.client.wallets["w"] = [
            print_row("small", price=0.50, size=598, ts=NOW),   # $299 < $300
            print_row("low", price=0.14, size=3000, ts=NOW),    # 0.14 < 0.15
            print_row("high", price=0.81, size=500, ts=NOW),    # 0.81 > 0.80
            print_row("ok", price=0.80, size=375, ts=NOW),      # $300 at 0.80 -> passes
        ]
        result = scan_pocket2_unicorns(self.conn, self.client, {"w": "PRO50"}, NOW, 300)
        self.assertEqual(result["placed"], 1)
        self.assertEqual(storage.list_orders(self.conn)[0]["condition_id"], "ok")

    def test_p1_weather_excluded_and_gpu_tech_excluded_while_p2_weather_allowed(self):
        wx_p1 = market("wx1", "Will the highest temperature in Hong Kong be 24°C on December 10?",
                       slug="highest-temperature-in-hong-kong-on-december-10-2026", prices=(.96, .04))
        self.client.open_markets = [wx_p1]
        self.client.books["wx1-yes"] = book(.96, .97)
        p1 = scan_pocket1_tail(self.conn, self.client, NOW)
        self.assertEqual(p1["placed"], 0)
        self.assertEqual(self.reasons().get("WEATHER_EXCLUDED"), 1)

        gpu_p2 = market("gpu", "Will the average Ornn H100 rental price in December be > $2?")
        wx_p2 = market("wx2", "Will the highest temperature in London be 12°C on December 10?",
                       slug="highest-temperature-in-london-on-december-10-2026")
        self.client.open_markets = [gpu_p2, wx_p2]
        self.client.wallets["w"] = [
            print_row("gpu", price=0.5, size=700, ts=NOW),
            print_row("wx2", price=0.5, size=700, ts=NOW),
        ]
        p2 = scan_pocket2_unicorns(self.conn, self.client, {"w": "UNICORN+PRO50"}, NOW, 300)
        self.assertEqual(p2["placed"], 1)
        self.assertEqual(storage.list_orders(self.conn)[0]["condition_id"], "wx2")
        self.assertEqual(self.reasons().get("TECH_EXCLUDED"), 1)


class CliTests(unittest.TestCase):
    @patch("engine.notify")
    @patch("engine.CLOBClient")
    def test_once_and_dry_run_with_existing_ledger(self, client, notify):
        client.return_value = FakeClient()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "paper.db"
            watchlist = root / "watchlist.json"
            watchlist.write_text(json.dumps(dict(pro_30_edge5_unicorns=[{"wallet": "A"}],
                                                 pro_50_profitable_pros=[{"wallet": "a"}, {"wallet": "B"}])),
                                 encoding="utf-8")
            self.assertEqual(load_watchlist(watchlist), {"a": "UNICORN+PRO50", "b": "PRO50"})
            docs = root / "docs"
            flags = ["--once", "--db", str(path), "--docs-dir", str(docs), "--watchlist", str(watchlist)]
            with self.assertLogs("engine", level="INFO"):
                self.assertEqual(engine.main([*flags, "--dry-run"]), 0)
                self.assertFalse(path.exists())
                self.assertFalse(docs.exists())
                self.assertEqual(engine.main(flags), 0)
                before = path.read_bytes()
                rendered = (docs / "state.json").read_bytes()
                self.assertEqual(engine.main([*flags, "--dry-run"]), 0)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((docs / "state.json").read_bytes(), rendered)
            with closing(storage.init_db(path)) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM scan_runs").fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            notify.assert_not_called()

    def test_signal_age_defaults(self):
        self.assertEqual(engine.arguments([]).max_signal_age, 1200)
        self.assertEqual(engine.arguments(["--loop", "15"]).max_signal_age, 300)


if __name__ == "__main__":
    unittest.main()
