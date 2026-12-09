import os
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import config as cfg
from executor import (
    ExchangeOrder, ExecutionEngine, LiveClobGuard, RiskLimits, SimulatedExchangeAdapter,
    make_client_order_id, quantize_buy_order,
)


NOW = 1_800_000_000
BOOK = dict(best_ask=0.51, best_bid=0.49, tick_size=0.001, min_order_size=1)


class RoundingTests(unittest.TestCase):
    def test_rounds_down_for_multiple_tick_grids(self):
        for tick, price in (("0.01", "0.53"), ("0.001", "0.537"),
                            ("0.0001", "0.5379"), ("0.025", "0.525")):
            with self.subTest(tick=tick):
                order = quantize_buy_order("0.53799", "10", tick, 1)
                self.assertEqual(order.limit_price, Decimal(price))
                self.assertEqual(order.limit_price % Decimal(tick), 0)
                self.assertLessEqual(order.notional_usdc, 10)
                self.assertEqual(order.shares.as_tuple().exponent, -2)

    def test_minimum_shares_boundary(self):
        self.assertEqual(quantize_buy_order(.5, 2.5, .01, 5).shares, Decimal("5.00"))
        self.assertEqual(quantize_buy_order(.5, 2.499, .01, 5).reason, "MIN_ORDER_SIZE")

    def test_minimum_notional_boundary(self):
        self.assertEqual(quantize_buy_order(.25, 1, .01, 1).notional_usdc, Decimal("1"))
        self.assertEqual(quantize_buy_order(.33, 1, .01, 1).reason, "MIN_NOTIONAL")

    def test_invalid_inputs_return_reasons(self):
        for price, stake, tick in ((.009, 10, .01), (1, 10, .01), (0, 10, .01),
                                   (float("nan"), 10, .01), (.5, "Infinity", .01),
                                   (.5, 10, 0), (.5, 10, None)):
            with self.subTest(price=price, stake=stake, tick=tick):
                self.assertIsNotNone(quantize_buy_order(price, stake, tick, 1).reason)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "execution.sqlite"
        self.adapter = SimulatedExchangeAdapter()
        self.alert = Mock()
        self.engine = self.open_engine()

    def open_engine(self, limits=None, **options):
        engine = ExecutionEngine(self.path, self.adapter, limits, alert=self.alert, **options)
        self.addCleanup(engine.close)
        return engine

    def maker(self, condition="market", *, engine=None, price=.50, stake=10, book=BOOK,
              expires=NOW + 60, now=NOW, key="v1"):
        return (engine or self.engine).submit_pocket1_maker(
            condition, condition, price, stake, book, expires, now, key
        )

    def taker(self, condition="market", *, engine=None, whale=.50, stake=10,
              book=BOOK, now=NOW):
        return (engine or self.engine).submit_pocket2_taker(
            condition, condition, whale, stake, book, now
        )

    def test_idempotency_after_restart_uses_existing_intent(self):
        first = self.maker()
        expected = make_client_order_id(cfg.POCKET1, "market", "market", "BUY",
                                        "GTC_POST_ONLY", "v1")
        self.assertEqual(first["client_order_id"], expected)
        self.assertFalse(first["duplicate_blocked"])
        second = self.maker(engine=self.open_engine(), price=.99)
        self.assertEqual(second, dict(first, duplicate_blocked=True))
        self.assertEqual(self.adapter.place_calls, 1)

    def test_wal_and_committed_submitting_visible_to_adapter(self):
        original = self.adapter.place_order

        def inspect(**kwargs):
            with closing(sqlite3.connect(self.path)) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(conn.execute("SELECT state FROM exec_intents").fetchone()[0],
                                 "SUBMITTING")
                self.assertEqual(conn.execute("SELECT action FROM exec_audit_log ORDER BY id")
                                 .fetchall(), [("CREATED",), ("SUBMITTING",)])
            return original(**kwargs)

        with patch.object(self.adapter, "place_order", side_effect=inspect):
            self.assertEqual(self.maker()["state"], "OPEN")

    def test_timeout_retry_recovers_exact_fill(self):
        self.adapter.timeout_after_accept = True
        first = self.taker()
        self.assertEqual(first["state"], "UNKNOWN")
        self.assertEqual(first["filled_shares"], 0)
        duplicate = self.taker(engine=self.open_engine())
        self.assertTrue(duplicate["duplicate_blocked"])
        self.assertEqual(duplicate["state"], "FILLED")
        self.assertEqual(duplicate["filled_shares"], 18.51)
        self.assertEqual(duplicate["avg_fill_price"], .51)
        self.assertEqual(duplicate["filled_usdc"], 9.4401)
        self.assertEqual(self.adapter.place_calls, 1)

    def test_timeout_reconcile_recovers_order_without_retry(self):
        self.adapter.timeout_after_accept = True
        pending = self.taker()
        recovered, = self.open_engine().reconcile(NOW + 1)
        self.assertEqual(recovered["client_order_id"], pending["client_order_id"])
        self.assertEqual(recovered["state"], "FILLED")
        self.assertEqual(recovered["filled_usdc"], 9.4401)
        self.assertEqual(self.adapter.place_calls, 1)

    def test_503_reconcile_and_persistent_duplicate_block(self):
        self.adapter.transient_503 = True
        self.assertEqual(self.taker()["state"], "UNKNOWN")
        self.assertFalse(self.adapter.orders)
        recovered, = self.engine.reconcile(NOW + 1)
        self.assertEqual((recovered["state"], recovered["last_error"]), ("CANCELLED", "NOT_FOUND"))
        self.assertTrue(self.taker()["duplicate_blocked"])
        self.assertEqual(self.adapter.place_calls, 1)

    def test_inconclusive_lookup_blocks_other_intent_on_same_market(self):
        self.adapter.timeout_after_accept = True
        self.taker()
        with patch.object(self.adapter, "get_order_by_client_id", side_effect=TimeoutError):
            retry = self.taker()
        self.assertEqual(retry["state"], "UNKNOWN")
        self.assertEqual(self.maker()["reason"], "UNRESOLVED_INTENT")
        self.assertEqual(self.maker("other")["state"], "OPEN")

    def test_process_interruption_after_exchange_acceptance(self):
        original = self.adapter.place_order

        def interrupt(**kwargs):
            original(**kwargs)
            raise KeyboardInterrupt

        with patch.object(self.adapter, "place_order", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.taker()
        self.assertEqual(self.engine.conn.execute("SELECT state FROM exec_intents").fetchone()[0],
                         "SUBMITTING")
        self.assertEqual(self.open_engine().reconcile(NOW + 1)[0]["state"], "FILLED")
        self.assertEqual(self.adapter.place_calls, 1)

    def test_concurrent_duplicate_submissions(self):
        starting = Barrier(2)

        def worker():
            with closing(ExecutionEngine(self.path, self.adapter, alert=self.alert)) as engine:
                starting.wait(timeout=5)
                return self.maker(engine=engine)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(self.adapter.place_calls, 1)
        self.assertEqual(sum(result["duplicate_blocked"] for result in results), 1)
        self.assertEqual(len({result["client_order_id"] for result in results}), 1)

    def test_crossed_maker_rejected_before_quantization(self):
        book = dict(BOOK, best_ask=.505, tick_size=.01)
        self.assertEqual(self.maker(price=.505, book=book)["reason"], "POST_ONLY_CROSSED")
        self.assertEqual(self.adapter.place_calls, 0)
        self.assertEqual(self.engine.conn.execute("SELECT count(*) FROM exec_intents").fetchone()[0], 0)

    def test_exchange_post_only_reject_is_terminal(self):
        self.adapter.post_only_reject = True
        rejected = self.maker()
        self.assertEqual((rejected["state"], rejected["last_error"]),
                         ("REJECTED", "POST_ONLY_REJECTED"))
        self.assertTrue(self.maker()["duplicate_blocked"])
        self.assertEqual(self.adapter.place_calls, 1)

    def test_taker_caps_at_whale_plus_four_cents_or_config_max(self):
        uncrossed = self.taker("slippage", book=dict(BOOK, best_ask=.541))
        maximum = self.taker("maximum", whale=.82, book=dict(BOOK, best_ask=.841))
        self.assertEqual(uncrossed["limit_price"], .54)
        self.assertEqual(maximum["limit_price"], cfg.P2_MAX_VWAP)
        for result in (uncrossed, maximum):
            self.assertEqual(result["state"], "CANCELLED")
            self.assertEqual(result["filled_shares"], 0)

    def test_partial_fak_records_exact_fill_and_audits_transition(self):
        self.adapter.partial_fill_ratio = Decimal("0.6")
        result = self.taker()
        self.assertEqual(result["state"], "FILLED")
        self.assertEqual(result["requested_shares"], 18.51)
        self.assertEqual(result["filled_shares"], 11.10)
        self.assertEqual(result["avg_fill_price"], .51)
        self.assertEqual(result["filled_usdc"], 5.661)
        self.assertEqual(self.engine.conn.execute(
            "SELECT action FROM exec_audit_log ORDER BY id DESC LIMIT 2"
        ).fetchall()[1][0], "PARTIALLY_FILLED")
        self.assertFalse(self.adapter.get_open_orders())

    def test_fak_multiple_price_levels_never_crosses_cap(self):
        result = self.taker(book=dict(BOOK, asks=[(.55, 500), (.52, 4), (.50, 4)]))
        self.assertEqual((result["filled_shares"], result["avg_fill_price"],
                          result["filled_usdc"]), (8, .51, 4.08))
        self.assertEqual(result["state"], "FILLED")

    def test_maker_ttl_runaway_and_crash_with_strict_boundaries(self):
        for condition in ("ttl", "runaway", "crash", "boundary"):
            self.maker(condition, expires=NOW + 1 if condition == "ttl" else NOW + 60)
        cancelled = self.engine.manage_open_makers({
            "runaway": dict(best_bid=.516),
            "crash": dict(best_ask=.469),
            "boundary": dict(best_bid=.515, best_ask=.47),
        }, NOW + 1)
        self.assertEqual({r["last_error"] for r in cancelled},
                         {"TTL_EXPIRED", "RUNAWAY_BID", "ADVERSE_CRASH_GUARD"})
        self.assertTrue(all(r["state"] == "CANCELLED" for r in cancelled))
        self.assertEqual(len(self.adapter.get_open_orders()), 1)

    def test_open_reconciliation_updates_exchange_cancel(self):
        opened = self.maker()
        self.adapter.cancel_order(opened["exchange_order_id"])
        self.assertEqual(self.engine.reconcile(NOW + 1)[0]["state"], "CANCELLED")

    def test_order_cap(self):
        self.assertEqual(self.maker(stake=100.01)["reason"], "ORDER_CAP")
        self.assertEqual(self.maker(stake=100)["state"], "OPEN")

    def test_daily_order_cap_and_exact_window_boundary(self):
        engine = self.open_engine(RiskLimits(max_daily_orders=1))
        self.maker(engine=engine)
        result = self.maker("next", engine=engine, now=NOW + 86399, expires=None)
        self.assertEqual(result["reason"], "DAILY_ORDER_CAP")
        result = self.maker("next", engine=engine, now=NOW + 86400, expires=None)
        self.assertEqual(result["state"], "OPEN")

    def test_daily_notional_tracks_requested_amount(self):
        engine = self.open_engine(RiskLimits(max_daily_notional_usdc=11))
        self.adapter.partial_fill_ratio = 0
        self.taker(engine=engine)
        self.assertEqual(self.maker("next", engine=engine, stake=1.01)["reason"],
                         "DAILY_NOTIONAL_CAP")
        self.assertEqual(self.maker("next", engine=engine, stake=1)["state"], "OPEN")

    def test_stop_file(self):
        stop = self.path.with_name("STOP")
        engine = self.open_engine(RiskLimits(stop_file=stop))
        stop.touch()
        self.assertEqual(self.maker(engine=engine)["reason"], "STOP_FILE_PRESENT")
        self.assertEqual(self.adapter.place_calls, 0)
        stop.unlink()
        self.assertEqual(self.maker(engine=engine)["state"], "OPEN")

    def test_stop_file_appearing_after_reservation_prevents_dispatch(self):
        stop = self.path.with_name("STOP")
        engine = self.open_engine(RiskLimits(stop_file=stop))
        original = engine._reserve

        def reserve_and_stop(*args):
            original(*args)
            stop.touch()

        with patch.object(engine, "_reserve", side_effect=reserve_and_stop):
            result = self.maker(engine=engine)
        self.assertEqual((result["state"], result["last_error"]),
                         ("CANCELLED", "STOP_FILE_PRESENT"))
        self.assertEqual(self.adapter.place_calls, 0)
        self.assertTrue(self.maker(engine=engine)["duplicate_blocked"])

    def test_daily_loss_halt_persists_even_if_alert_fails(self):
        self.alert.side_effect = TimeoutError
        engine = self.open_engine(daily_realized_loss_usdc=lambda now: 25)
        self.assertEqual(self.maker(engine=engine)["reason"], "DAILY_LOSS_CAP")
        restarted = self.open_engine()
        halt = restarted.conn.execute("SELECT halted, halt_reason FROM exec_control").fetchone()
        self.assertEqual(tuple(halt), (1, "DAILY_LOSS_CAP"))
        self.assertEqual(self.maker(engine=restarted)["reason"], "HALTED")
        self.alert.assert_called_once()

    def test_emergency_cancels_tracked_unknown_and_exchange_only_orders(self):
        self.maker("open")
        self.adapter.timeout_after_accept = True
        unknown = self.maker("uncertain")
        self.adapter.place_order(client_order_id="external", token_id="other", side="BUY",
                                 order_type="GTC_POST_ONLY", limit_price=Decimal(".5"),
                                 shares=Decimal(10), book=BOOK)
        self.engine.emergency_halt("OPERATOR_STOP", NOW + 1)
        self.assertEqual(self.adapter.get_open_orders(), [])
        local = self.engine.conn.execute("SELECT state FROM exec_intents WHERE client_order_id=?",
                                         (unknown["client_order_id"],)).fetchone()
        self.assertEqual(local[0], "CANCELLED")
        self.assertEqual(self.maker("later")["reason"], "HALTED")
        self.alert.assert_called_once()

    def test_cancel_failure_is_isolated_and_retryable(self):
        first = self.maker("first")
        self.maker("second")
        original = self.adapter.cancel_order

        def fail_first(exchange_id):
            if exchange_id == first["exchange_order_id"]:
                raise TimeoutError("sensitive exception text")
            return original(exchange_id)

        with patch.object(self.adapter, "cancel_order", side_effect=fail_first):
            results = self.engine.emergency_halt("OPERATOR_STOP", NOW + 1)
        self.assertEqual({order["state"] for order in results}, {"UNKNOWN", "CANCELLED"})
        self.assertNotIn("sensitive", str(list(self.engine.conn.iterdump())))
        self.engine.emergency_halt("OPERATOR_STOP", NOW + 2)
        self.assertFalse(self.adapter.get_open_orders())

    def test_invalid_exchange_snapshot_remains_unknown(self):
        with patch.object(self.adapter, "place_order",
                          return_value=ExchangeOrder("wrong", "sim-1", "OPEN")):
            result = self.taker()
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertEqual(result["last_error"], "INVALID_EXCHANGE_SNAPSHOT")


class GuardAndCliTests(unittest.TestCase):
    def test_live_guard_requires_exact_both_opt_ins(self):
        for armed, permitted in (("", ""), ("YES", ""), ("", "YES"), ("yes", "YES")):
            with self.subTest(armed=armed, permitted=permitted), patch.dict(os.environ, {
                "LIVE_TRADING_ARMED": armed, "JURISDICTION_PERMITTED": permitted,
            }):
                with self.assertRaises(RuntimeError):
                    LiveClobGuard.check()
                with self.assertRaises(RuntimeError):
                    ExecutionEngine(":memory:", Mock())
        with patch.dict(os.environ, LIVE_TRADING_ARMED="YES", JURISDICTION_PERMITTED="YES"):
            self.assertIsNone(LiveClobGuard.check())
            adapter = Mock()
            with closing(ExecutionEngine(":memory:", adapter)) as engine:
                with patch.dict(os.environ, LIVE_TRADING_ARMED="NO"):
                    with self.assertRaises(RuntimeError):
                        engine.submit_pocket2_taker("market", "token", .5, 10, BOOK, NOW)
            adapter.place_order.assert_not_called()

    def test_demo_chaos_cli_even_with_live_opt_ins(self):
        env = dict(os.environ, LIVE_TRADING_ARMED="YES", JURISDICTION_PERMITTED="YES")
        result = subprocess.run(
            [sys.executable, "-W", "error", str(Path(__file__).with_name("executor.py")),
             "--demo-chaos"], env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("PASS"), 8)


if __name__ == "__main__":
    unittest.main()
