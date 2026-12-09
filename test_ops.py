"""Tests for the stdlib operational tools."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import uuid

import compare_ab
from config import POCKET1, POCKET2
import notifier
import storage
import watchdog


class TelegramTests(unittest.TestCase):
    def test_missing_credentials(self):
        with patch.dict(os.environ, {}, clear=True), patch("notifier.urlopen") as request:
            self.assertFalse(notifier.send_telegram("status"))
        request.assert_not_called()

    def test_http_error_does_not_log_credentials(self):
        token = uuid.uuid4().hex
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        stream = io.BytesIO()
        error = HTTPError(url, 403, url, None, stream)
        with patch("notifier.urlopen", side_effect=error), self.assertLogs("notifier") as logs:
            self.assertFalse(notifier.send_telegram("status", token=token, chat_id=uuid.uuid4().hex))
        self.assertIn("HTTPError", logs.output[0])
        self.assertNotIn(token, logs.output[0])
        self.assertTrue(stream.closed)

    def test_success_and_silent_html_payload(self):
        chat_id = uuid.uuid4().hex
        env = dict(TELEGRAM_BOT_TOKEN=uuid.uuid4().hex, TELEGRAM_CHAT_ID=chat_id)
        with patch.dict(os.environ, env), patch("notifier.urlopen",
                                                return_value=io.BytesIO(b'{"ok":true}')) as request:
            self.assertTrue(notifier.send_telegram("<b>status</b>", silent=True))
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload, dict(chat_id=chat_id, text="<b>status</b>",
                                       parse_mode="HTML", disable_notification=True))
        self.assertEqual(request.call_args.kwargs["timeout"], 15)


class WatchdogTests(unittest.TestCase):
    now = 1_800_000_000

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(temp) / "engine #1.db"
        self.state = Path(temp) / "watchdog.json"
        self.conn = self.enterContext(contextlib.closing(storage.init_db(str(self.db))))
        self.send = self.enterContext(patch("watchdog.send_telegram", return_value=True))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def run_watchdog(self, now=None, *options):
        with patch("watchdog.time.time", return_value=self.now if now is None else now):
            return watchdog.main(["--db", str(self.db), "--state-file", str(self.state), *options])

    def scan(self, ts, status="OK"):
        with self.conn:
            storage.record_scan_run(self.conn, ts, 1, status, "")

    def persisted(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    def messages(self):
        return [call.args[0] for call in self.send.call_args_list]

    def test_stale_transition_and_six_hour_cooldown(self):
        self.scan(self.now - 601)
        self.assertEqual(self.run_watchdog(), 0)
        self.assertIn("🚨 STALE", self.messages()[0])
        self.assertEqual(self.persisted()["alert_status"], "STALE")
        self.run_watchdog(self.now + watchdog.ALERT_COOLDOWN - 1)
        self.assertEqual(self.send.call_count, 1)
        self.run_watchdog(self.now + watchdog.ALERT_COOLDOWN)
        self.assertEqual(self.send.call_count, 2)

    def test_recovery_and_digest(self):
        self.run_watchdog()
        self.send.reset_mock()
        self.scan(self.now + 1)
        self.run_watchdog(self.now + 1)
        recovered, digest = self.messages()
        self.assertIn("✅ RECOVERED", recovered)
        self.assertIn("🟢 Daily Digest", digest)
        self.assertIn(POCKET1, digest)
        self.assertIn(POCKET2, digest)
        self.assertEqual(self.persisted()["alert_status"], "OK")
        self.assertEqual(self.send.call_args.kwargs, {"silent": True})

    def test_error_streak_at_threshold(self):
        self.scan(self.now - 6, "ERROR")
        self.scan(self.now - 5)
        for offset in range(4, 0, -1):
            self.scan(self.now - offset, "PARTIAL")
        self.run_watchdog()
        self.assertNotIn("ERROR_STREAK", self.messages()[0])
        self.send.reset_mock()
        self.scan(self.now, "PARTIAL")
        self.run_watchdog()
        self.assertIn("🚨 ERROR_STREAK", self.messages()[0])
        self.assertIn("5", self.messages()[0])
        self.run_watchdog(self.now + 601)
        self.assertIn("🚨 STALE", self.messages()[1])

    def test_daily_digest_boundary(self):
        self.scan(self.now)
        self.run_watchdog()
        self.scan(self.now + watchdog.DAY - 1)
        self.run_watchdog(self.now + watchdog.DAY - 1)
        self.assertEqual(self.send.call_count, 1)
        self.run_watchdog(self.now + watchdog.DAY)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.persisted()["last_heartbeat_ts"], self.now + watchdog.DAY)

    def test_dry_run_escapes_label_and_preserves_state(self):
        self.scan(self.now)
        self.run_watchdog()
        original = self.state.read_bytes()
        self.send.reset_mock()
        self.run_watchdog(self.now + 601, "--dry-run", "--label", '<tag a="x">')
        self.send.assert_not_called()
        self.assertEqual(self.state.read_bytes(), original)
        self.assertIn("&lt;tag a=&quot;x&quot;&gt;", self.output.getvalue())

    def test_live_test_bypasses_state(self):
        self.assertEqual(self.run_watchdog(self.now, "--test"), 0)
        self.assertIn("Test status · STALE", self.messages()[0])
        self.assertIn("succeeded", self.output.getvalue())
        self.assertFalse(self.state.exists())

    def test_failed_delivery_does_not_acknowledge_transition(self):
        self.send.side_effect = [False, True]
        self.assertEqual(self.run_watchdog(), 1)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.run_watchdog(self.now + 30), 0)
        self.assertEqual(self.persisted()["alert_status"], "STALE")


class CompareTests(unittest.TestCase):
    def state(self, orders=(), skipped=()):
        return dict(generated_at=200, accounts=[], orders=list(orders),
                    skipped_signals=list(skipped), scan_runs=[
                        dict(ts=180, status="PARTIAL", duration_sec=2),
                        dict(ts=0, status="OK", duration_sec=1),
                        dict(ts=60, status="OK", duration_sec=3),
                    ])

    def order(self, pocket, status, condition_id, **fields):
        return dict(pocket=pocket, status=status, condition_id=condition_id,
                    stake_usdc=10, **fields)

    def test_sqlite_and_json_loaders_and_cli_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "live #1.sqlite"
            with contextlib.closing(storage.init_db(str(db))) as conn, conn:
                storage.record_scan_run(conn, 100, 2, "OK", "")
            db_state = compare_ab.load_state(db, 200)
            source = Path(temp) / "state.json"
            source.write_text(json.dumps(db_state), encoding="utf-8")
            self.assertEqual(compare_ab.load_state(source), db_state)
            html = Path(temp) / "reports" / "compare.html"
            report = html.with_suffix(".json")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                result = compare_ab.main(["--a-source", str(db), "--b-source", str(source),
                                          "--out-html", str(html), "--out-json", str(report)])
            self.assertEqual(result, 0)
            self.assertIn("ZTE-60s", output.getvalue())
            self.assertIn("<table>", html.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(report.read_bytes())["b"]["operations"]["scan_runs_recent"], 1)
            missing = db.with_name("missing.db")
            with self.assertRaises(compare_ab.sqlite3.OperationalError):
                compare_ab.load_state(missing)
            self.assertFalse(missing.exists())

    def test_http_loader_headers(self):
        state = self.state()
        with patch("compare_ab.urlopen",
                   return_value=io.BytesIO(json.dumps(state).encode())) as request:
            self.assertEqual(compare_ab.load_state("https://example.invalid/state.json"), state)
        self.assertEqual(request.call_args.args[0].get_header("User-agent"), "PolymarketABCompare/1.0")
        self.assertEqual(request.call_args.kwargs["timeout"], 15)

    def test_matched_market_math_and_exclusive_counts(self):
        a = self.state([self.order(POCKET2, "SETTLED", "match", fill_price=.30,
                                   filled_at=100, slippage_cents=1.5, pnl_usdc=7),
                        self.order(POCKET2, "OPEN", "a-only")])
        b = self.state([self.order(POCKET2, "SETTLED", "match", fill_price=.33,
                                   filled_at=160, slippage_cents=2.5, pnl_usdc=-10),
                        self.order(POCKET2, "OPEN", "b-only")])
        head = compare_ab.compare(a, b)["pocket2_head_to_head"]
        row, = head["matched_markets"]
        self.assertAlmostEqual(row["price_advantage_a_cents"], 3)
        self.assertEqual(row["filled_at_delta_sec"], 60)
        self.assertEqual((row["slippage_a"], row["slippage_b"]), (1.5, 2.5))
        self.assertEqual((row["pnl_a"], row["pnl_b"]), (7, -10))
        self.assertEqual((head["only_in_a_count"], head["only_in_b_count"]), (1, 1))

    def test_fill_rate_roi_and_scan_cadence(self):
        orders = [self.order(POCKET1, "OPEN", "1", mtm_pnl_usdc=2),
                  self.order(POCKET1, "SETTLED", "2", pnl_usdc=5, payout_usdc=15),
                  self.order(POCKET1, "EXPIRED", "3"),
                  self.order(POCKET1, "PENDING_MAKER", "4")]
        a = compare_ab.compare(self.state(orders), self.state())["a"]
        ledger = a["pockets"][POCKET1]
        self.assertAlmostEqual(ledger["fill_rate_pct"], 200 / 3)
        self.assertEqual(ledger["realized_roi_pct"], 50)
        self.assertEqual(ledger["win_rate_pct"], 100)
        self.assertEqual(ledger["mtm_pnl_usdc"], 2)
        self.assertEqual(a["operations"]["median_cadence_sec"], 90)
        self.assertEqual(a["operations"]["error_runs_recent"], 1)

    def test_html_escapes_all_untrusted_text_fields(self):
        payload = """<script data-x="'&">alert(1)</script>"""
        a = self.state([self.order(POCKET2, "OPEN", payload, title=payload)],
                       [dict(pocket=POCKET2, reason=payload)])
        report = compare_ab.compare(a, a, payload, payload)
        rendered = compare_ab.render_html(report)
        self.assertNotIn("<script", rendered)
        escaped = "&lt;script data-x=&quot;&#x27;&amp;&quot;&gt;alert(1)&lt;/script&gt;"
        self.assertIn(f"<td>{escaped}</td><td>{escaped}</td>", rendered)
        self.assertIn(f"<td>{escaped} (1)</td>", rendered)
        self.assertIn(f'<th scope="col">A · {escaped}</th>', rendered)


if __name__ == "__main__":
    unittest.main()
