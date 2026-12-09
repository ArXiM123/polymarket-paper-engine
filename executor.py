"""Durable order execution. The CLI only uses a simulated exchange."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal, DecimalException, ROUND_DOWN, localcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import RLock
import time
from typing import Protocol

import config as cfg
import notifier


SCHEMA = """
CREATE TABLE IF NOT EXISTS exec_intents (
    client_order_id TEXT PRIMARY KEY,
    pocket TEXT NOT NULL, condition_id TEXT NOT NULL, token_id TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
    order_type TEXT NOT NULL CHECK(order_type IN ('GTC_POST_ONLY','FAK_LIMIT')),
    limit_price REAL NOT NULL, requested_shares REAL NOT NULL, requested_usdc REAL NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('CREATED','SUBMITTING','OPEN','PARTIALLY_FILLED',
                                        'FILLED','CANCELLED','REJECTED','UNKNOWN')),
    exchange_order_id TEXT, filled_shares REAL NOT NULL DEFAULT 0,
    avg_fill_price REAL, filled_usdc REAL NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, expires_at INTEGER,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS exec_intents_condition ON exec_intents(condition_id, state);
CREATE INDEX IF NOT EXISTS exec_intents_created ON exec_intents(created_at);
CREATE TABLE IF NOT EXISTS exec_control (
    id INTEGER PRIMARY KEY CHECK(id = 1), halted INTEGER NOT NULL DEFAULT 0,
    halt_reason TEXT, halted_at INTEGER
);
CREATE TABLE IF NOT EXISTS exec_audit_log (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, client_order_id TEXT,
    action TEXT NOT NULL, detail TEXT
);
INSERT OR IGNORE INTO exec_control(id) VALUES (1);
"""


def init_exec_db(db_path):
    """Initialize the ledger and return a connection owned by the caller."""
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def _write(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        yield


def _audit(conn, now, action, order_id=None, detail=None):
    conn.execute(
        "INSERT INTO exec_audit_log(ts,client_order_id,action,detail) VALUES (?,?,?,?)",
        (now, order_id, action, detail),
    )


def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Nonfinite decimal")
    return result


@dataclass(frozen=True)
class QuantizedBuy:
    limit_price: Decimal | None = None
    shares: Decimal | None = None
    notional_usdc: Decimal | None = None
    reason: str | None = None


def quantize_buy_order(limit_price, stake_usdc, tick_size, min_order_size,
                       min_notional_usdc=1.0):
    """Return exact order values or a stable validation reason."""
    try:
        price, stake, tick, minimum, min_notional = map(
            _decimal, (limit_price, stake_usdc, tick_size, min_order_size, min_notional_usdc)
        )
        if tick <= 0 or stake <= 0 or minimum < 0 or min_notional < 0:
            return QuantizedBuy(reason="INVALID_ORDER_INPUT")
        if price <= 0:
            return QuantizedBuy(reason="INVALID_LIMIT_PRICE")
        with localcontext() as ctx:
            ctx.prec = max(64, *(len(value.as_tuple().digits) * 2 for value in (price, tick, stake)))
            ctx.rounding = ROUND_DOWN
            ticks = price // tick
            q_price = ticks * tick
            if not 0 < q_price < 1:
                return QuantizedBuy(reason="INVALID_LIMIT_PRICE")
            shares = (stake / q_price).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if shares <= 0 or shares < minimum:
                return QuantizedBuy(reason="MIN_ORDER_SIZE")
            notional = q_price * shares
            if notional < min_notional:
                return QuantizedBuy(reason="MIN_NOTIONAL")
            return QuantizedBuy(q_price, shares, notional)
    except (DecimalException, ValueError, TypeError, OverflowError):
        return QuantizedBuy(reason="INVALID_ORDER_INPUT")


def make_client_order_id(pocket, condition_id, token_id, side, order_type, intent_key):
    parts = (pocket, condition_id, token_id, side, order_type, intent_key)
    if any(not isinstance(part, str) or not part or "|" in part for part in parts):
        raise ValueError("Order identity fields must be nonempty strings without pipes")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class RiskLimits:
    max_order_usdc: float = 100.0
    max_daily_orders: int = 20
    max_daily_notional_usdc: float = 300.0
    max_daily_loss_usdc: float = 25.0
    stop_file: Path | None = None

    def __post_init__(self):
        if type(self.max_daily_orders) is not int or self.max_daily_orders < 0:
            raise ValueError("Invalid daily order limit")
        for value in (self.max_order_usdc, self.max_daily_notional_usdc,
                      self.max_daily_loss_usdc):
            if _decimal(value) < 0:
                raise ValueError("Risk limits must be nonnegative")


class RiskGate:
    def __init__(self, limits=None):
        self.limits = limits if limits is not None else RiskLimits()

    def stop_reason(self):
        stop = self.limits.stop_file
        if stop is not None:
            try:
                Path(stop).stat()
            except FileNotFoundError:
                pass
            except OSError:
                return "STOP_FILE_UNAVAILABLE"
            else:
                return "STOP_FILE_PRESENT"
        return None

    def check(self, conn, condition_id, stake_usdc, now, daily_realized_loss_usdc):
        """Check inside the same write transaction that reserves the order."""
        limits = self.limits
        if conn.execute("SELECT halted FROM exec_control WHERE id=1").fetchone()[0]:
            return "HALTED"
        if stop_reason := self.stop_reason():
            return stop_reason
        if conn.execute("""
            SELECT 1 FROM exec_intents WHERE condition_id=?
            AND state IN ('UNKNOWN','SUBMITTING') LIMIT 1
        """, (condition_id,)).fetchone():
            return "UNRESOLVED_INTENT"
        stake = _decimal(stake_usdc)
        if stake > _decimal(limits.max_order_usdc):
            return "ORDER_CAP"
        recent = conn.execute("""
            SELECT requested_usdc FROM exec_intents
            WHERE created_at > ? AND state <> 'CREATED'
        """, (now - 86400,)).fetchall()
        if len(recent) >= limits.max_daily_orders:
            return "DAILY_ORDER_CAP"
        if sum((_decimal(row[0]) for row in recent), stake) > _decimal(
                limits.max_daily_notional_usdc):
            return "DAILY_NOTIONAL_CAP"
        try:
            loss = _decimal(daily_realized_loss_usdc)
            if loss < 0:
                return "LOSS_DATA_UNAVAILABLE"
        except (DecimalException, ValueError, TypeError):
            return "LOSS_DATA_UNAVAILABLE"
        if loss >= _decimal(limits.max_daily_loss_usdc):
            return "DAILY_LOSS_CAP"
        return None


@dataclass(frozen=True)
class ExchangeOrder:
    client_order_id: str
    exchange_order_id: str | None
    state: str
    filled_shares: Decimal = Decimal(0)
    avg_fill_price: Decimal | None = None
    filled_usdc: Decimal = Decimal(0)


class ExchangeAdapter(Protocol):
    """Use bounded I/O and return cumulative fills.

    A lookup may return None only for authoritative absence. Raise on an
    inconclusive lookup. A FAK snapshot with PARTIALLY_FILLED represents a
    completed matching attempt with its remainder killed. Order IDs are
    public opaque identifiers. Adapter methods must not call back into the engine.
    """

    def place_order(self, *, client_order_id: str, token_id: str, side: str,
                    order_type: str, limit_price: Decimal, shares: Decimal,
                    book: dict) -> ExchangeOrder: ...

    def cancel_order(self, exchange_order_id: str) -> ExchangeOrder: ...

    def get_order_by_client_id(self, client_order_id: str) -> ExchangeOrder | None: ...

    def get_open_orders(self) -> list[ExchangeOrder]: ...


class LiveClobGuard:
    """Required for any injected live adapter, including future py-clob-client use."""

    @staticmethod
    def check():
        if (os.environ.get("LIVE_TRADING_ARMED") != "YES"
                or os.environ.get("JURISDICTION_PERMITTED") != "YES"):
            raise RuntimeError("Live execution requires both explicit environment opt-ins")


class SimulatedExchangeAdapter:
    """In-memory exchange with one-shot faults and configurable FAK liquidity."""

    def __init__(self, *, timeout_after_accept=False, transient_503=False,
                 post_only_reject=False, partial_fill_ratio=1):
        self.timeout_after_accept = timeout_after_accept
        self.transient_503 = transient_503
        self.post_only_reject = post_only_reject
        self.partial_fill_ratio = _decimal(partial_fill_ratio)
        if not 0 <= self.partial_fill_ratio <= 1:
            raise ValueError("Fill ratio must be between zero and one")
        self.orders = {}
        self._by_exchange_id = {}
        self.place_calls = 0
        self._lock = RLock()

    def place_order(self, *, client_order_id, token_id, side, order_type,
                    limit_price, shares, book):
        with self._lock:
            self.place_calls += 1
            if client_order_id in self.orders:
                raise RuntimeError("Duplicate simulator submission")
            if self.transient_503:
                self.transient_503 = False
                raise ConnectionError("Simulated HTTP 503")
            exchange_id = f"sim-{self.place_calls}"
            ask = book.get("best_ask")
            if order_type == "GTC_POST_ONLY":
                crossed = ask is not None and _decimal(ask) <= limit_price
                if self.post_only_reject or crossed:
                    self.post_only_reject = False
                    order = ExchangeOrder(client_order_id, None, "REJECTED")
                else:
                    order = ExchangeOrder(client_order_id, exchange_id, "OPEN")
            else:
                order = self._fill_fak(client_order_id, exchange_id, limit_price, shares, book)
            self.orders[client_order_id] = order
            if order.exchange_order_id:
                self._by_exchange_id[exchange_id] = client_order_id
            if self.timeout_after_accept and order.state != "REJECTED":
                self.timeout_after_accept = False
                raise TimeoutError("Simulated timeout after acceptance")
            return order

    def _fill_fak(self, client_id, exchange_id, cap, shares, book):
        remaining = (shares * _decimal(self.partial_fill_ratio)).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )
        levels = book.get("asks")
        if levels is None:
            ask = book.get("best_ask")
            levels = [] if ask is None else [(ask, shares)]
        filled = cost = Decimal(0)
        for price, available in sorted((_decimal(p), _decimal(s)) for p, s in levels):
            if price > cap or remaining == 0:
                break
            if price <= 0 or available <= 0:
                continue
            size = min(remaining, available)
            filled += size
            cost += price * size
            remaining -= size
        if not filled:
            return ExchangeOrder(client_id, exchange_id, "CANCELLED")
        state = "FILLED" if filled == shares else "PARTIALLY_FILLED"
        return ExchangeOrder(client_id, exchange_id, state, filled, cost / filled, cost)

    def cancel_order(self, exchange_order_id):
        with self._lock:
            client_id = self._by_exchange_id[exchange_order_id]
            order = self.orders[client_id]
            if order.state == "OPEN":
                order = replace(order, state="CANCELLED")
                self.orders[client_id] = order
            return order

    def get_order_by_client_id(self, client_order_id):
        with self._lock:
            return self.orders.get(client_order_id)

    def get_open_orders(self):
        with self._lock:
            return [order for order in self.orders.values() if order.state == "OPEN"]

_ACTIVE = ("SUBMITTING", "UNKNOWN", "OPEN", "PARTIALLY_FILLED")
_TERMINAL = ("FILLED", "CANCELLED", "REJECTED")


class ExecutionEngine:
    """Owns one connection. Use a separate engine per worker.

    A live engine needs a callable daily_realized_loss_usdc(now) returning
    the current nonnegative loss magnitude. Alert reasons are public operator codes.
    """

    def __init__(self, db_path, adapter=None, risk_limits=None, *,
                 daily_realized_loss_usdc=None, alert=None):
        self.adapter = SimulatedExchangeAdapter() if adapter is None else adapter
        self._live = type(self.adapter) is not SimulatedExchangeAdapter
        self._guard()
        self.risk_gate = RiskGate(risk_limits)
        self._loss_source = daily_realized_loss_usdc
        self._alert = alert
        self.conn = init_exec_db(db_path)

    def close(self):
        self.conn.close()

    def _guard(self):
        if self._live:
            LiveClobGuard.check()

    def _loss(self, now):
        try:
            if self._loss_source is not None:
                return self._loss_source(now) if callable(self._loss_source) else self._loss_source
        except Exception:
            return None
        return None if self._live else 0

    def _row(self, order_id):
        row = self.conn.execute(
            "SELECT * FROM exec_intents WHERE client_order_id=?", (order_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def _result(self, order_id, duplicate=False):
        result = self._row(order_id)
        return dict(result, duplicate_blocked=duplicate)

    @staticmethod
    def _refused(reason):
        return dict(state="REJECTED", reason=reason, last_error=reason, duplicate_blocked=False)

    def submit_pocket1_maker(self, condition_id, token_id, limit_price, stake_usdc,
                             book, expires_at, now, intent_key="v1"):
        return self._submit(cfg.POCKET1, condition_id, token_id, "GTC_POST_ONLY",
                            limit_price, stake_usdc, book, expires_at, now, intent_key)

    def submit_pocket2_taker(self, condition_id, token_id, whale_price, stake_usdc,
                             book, now, intent_key="v1"):
        return self._submit(cfg.POCKET2, condition_id, token_id, "FAK_LIMIT",
                            whale_price, stake_usdc, book, None, now, intent_key)

    def _build(self, order_type, price, stake, book, expires_at, now):
        try:
            price = _decimal(price)
            if not 0 < price < 1:
                return QuantizedBuy(reason="INVALID_LIMIT_PRICE")
            if order_type == "GTC_POST_ONLY":
                ask = _decimal(book.get("best_ask"))
                if not 0 < ask < 1:
                    return QuantizedBuy(reason="INVALID_BOOK")
                if price >= ask:
                    return QuantizedBuy(reason="POST_ONLY_CROSSED")
                if expires_at is not None and expires_at <= now:
                    return QuantizedBuy(reason="TTL_EXPIRED")
            else:
                price = min(price + _decimal(cfg.P2_MAX_SLIPPAGE_CENTS) / 100,
                            _decimal(cfg.P2_MAX_VWAP))
            return quantize_buy_order(price, stake, book.get("tick_size", "0.001"),
                                      book.get("min_order_size"))
        except (DecimalException, ValueError, TypeError, AttributeError):
            return QuantizedBuy(reason="INVALID_ORDER_INPUT")

    def _submit(self, pocket, condition_id, token_id, order_type, price, stake,
                book, expires_at, now, intent_key):
        self._guard()
        try:
            order_id = make_client_order_id(
                pocket, condition_id, token_id, "BUY", order_type, intent_key
            )
        except (ValueError, UnicodeError):
            return self._refused("INVALID_ORDER_IDENTITY")
        order = self._build(order_type, price, stake, book, expires_at, now)
        loss = self._loss(now) if order.reason is None and self._row(order_id) is None else None
        reason = None
        with _write(self.conn):
            existing = self._row(order_id)
            if existing is None:
                reason = order.reason or self.risk_gate.check(
                    self.conn, condition_id, stake, now, loss
                )
                if reason:
                    _audit(self.conn, now, "ENTRY_REFUSED", order_id, reason)
                    if reason == "DAILY_LOSS_CAP":
                        self._set_halt(reason, now)
                else:
                    self._reserve(order_id, pocket, condition_id, token_id, order_type,
                                  order, stake, expires_at, now)
            else:
                _audit(self.conn, now, "DUPLICATE_BLOCKED", order_id)
        if existing is not None:
            if existing["state"] in ("UNKNOWN", "SUBMITTING"):
                self.reconcile_unknown(order_id, now)
            return self._result(order_id, duplicate=True)
        if reason:
            if reason == "DAILY_LOSS_CAP":
                self.emergency_halt(reason, now)
            return self._refused(reason)

        # The committed reservation survives a crash. Holding the write lock during
        # bounded exchange calls serializes dispatch with halt and reconciliation.
        with _write(self.conn):
            row = self._row(order_id)
            if row["state"] == "SUBMITTING":
                if self.conn.execute("SELECT halted FROM exec_control WHERE id=1").fetchone()[0]:
                    self._status(row, now, "CANCELLED", "HALTED_BEFORE_DISPATCH")
                elif stop_reason := self.risk_gate.stop_reason():
                    self._status(row, now, "CANCELLED", stop_reason)
                else:
                    self._guard()
                    try:
                        snapshot = self.adapter.place_order(
                            client_order_id=order_id, token_id=token_id, side="BUY",
                            order_type=order_type, limit_price=order.limit_price,
                            shares=order.shares, book=book,
                        )
                    except Exception:
                        self._status(row, now, "UNKNOWN", "SUBMISSION_UNCERTAIN")
                    else:
                        self._apply_snapshot(row, snapshot, now)
        return self._result(order_id)

    def _reserve(self, order_id, pocket, condition_id, token_id, order_type,
                 order, stake, expires_at, now):
        self.conn.execute("""
            INSERT INTO exec_intents (
                client_order_id,pocket,condition_id,token_id,side,order_type,
                limit_price,requested_shares,requested_usdc,state,created_at,updated_at,expires_at
            ) VALUES (?,?,?,?,'BUY',?,?,?,?,'CREATED',?,?,?)
        """, (order_id, pocket, condition_id, token_id, order_type, float(order.limit_price),
              float(order.shares), float(_decimal(stake)), now, now, expires_at))
        _audit(self.conn, now, "CREATED", order_id)
        self._status(self._row(order_id), now, "SUBMITTING")

    def _status(self, row, now, state, detail=None):
        self.conn.execute("""
            UPDATE exec_intents SET state=?, updated_at=?, last_error=? WHERE client_order_id=?
        """, (state, now, detail, row["client_order_id"]))
        _audit(self.conn, now, state, row["client_order_id"], detail)

    def _apply_snapshot(self, row, snapshot, now, detail=None):
        order_id = row["client_order_id"]
        try:
            state = snapshot.state
            exchange_id = snapshot.exchange_order_id
            filled = _decimal(snapshot.filled_shares)
            cost = _decimal(snapshot.filled_usdc)
            average = (None if snapshot.avg_fill_price is None
                       else _decimal(snapshot.avg_fill_price))
            cap = _decimal(row["limit_price"])
            if (snapshot.client_order_id != order_id
                    or state not in (*_TERMINAL, "OPEN", "PARTIALLY_FILLED")
                    or (state != "REJECTED" and not exchange_id)
                    or (exchange_id is not None and not isinstance(exchange_id, str))
                    or (row["exchange_order_id"] and row["exchange_order_id"] != exchange_id)
                    or not _decimal(row["filled_shares"]) <= filled <= _decimal(row["requested_shares"])
                    or not _decimal(row["filled_usdc"]) <= cost <= filled * cap
                    or (filled == 0 and (cost != 0 or average is not None))
                    or (filled > 0 and (average is None or not 0 < average <= cap or cost <= 0))
                    or (state == "REJECTED" and filled != 0)
                    or (state == "FILLED" and filled == 0)
                    or (row["order_type"] == "FAK_LIMIT" and state == "OPEN")):
                raise ValueError("Invalid exchange snapshot")
        except (AttributeError, DecimalException, ValueError, TypeError):
            self._status(row, now, "UNKNOWN", "INVALID_EXCHANGE_SNAPSHOT")
            return
        if row["order_type"] == "FAK_LIMIT" and state == "PARTIALLY_FILLED":
            _audit(self.conn, now, "PARTIALLY_FILLED", order_id)
            state = "FILLED" if filled else "CANCELLED"
        self.conn.execute("""
            UPDATE exec_intents SET exchange_order_id=?, filled_shares=?, avg_fill_price=?,
                filled_usdc=? WHERE client_order_id=?
        """, (exchange_id, float(filled), None if average is None else float(average),
              float(cost), order_id))
        if state == "REJECTED":
            detail = "POST_ONLY_REJECTED" if row["order_type"] == "GTC_POST_ONLY" else "EXCHANGE_REJECTED"
        self._status(row, now, state, detail)

    def reconcile_unknown(self, client_order_id, now):
        return self._reconcile_one(client_order_id, now, ("SUBMITTING", "UNKNOWN"))

    def _reconcile_one(self, order_id, now, states):
        with _write(self.conn):
            row = self._row(order_id)
            if row is None or row["state"] not in states:
                return row
            self._guard()
            try:
                snapshot = self.adapter.get_order_by_client_id(order_id)
            except Exception:
                self._status(row, now, row["state"], "LOOKUP_UNCERTAIN")
            else:
                if snapshot is not None:
                    self._apply_snapshot(row, snapshot, now)
                elif row["state"] == "SUBMITTING" and now <= row["updated_at"]:
                    # A second worker may reach lookup between reservation and dispatch.
                    return self._result(order_id)
                elif row["exchange_order_id"] is None:
                    self._status(row, now, "CANCELLED", "NOT_FOUND")
                else:
                    self._status(row, now, "UNKNOWN", "KNOWN_ORDER_NOT_FOUND")
            return self._result(order_id)

    def reconcile(self, now):
        ids = self.conn.execute("""
            SELECT client_order_id FROM exec_intents
            WHERE state IN ('SUBMITTING','UNKNOWN','OPEN','PARTIALLY_FILLED')
        """).fetchall()
        return [self._reconcile_one(row[0], now, _ACTIVE) for row in ids]

    def _cancel(self, order_id, now, reason):
        with _write(self.conn):
            row = self._row(order_id)
            if row is None or row["state"] not in _ACTIVE or not row["exchange_order_id"]:
                return row
            _audit(self.conn, now, "CANCEL_REQUESTED", order_id, reason)
            try:
                snapshot = self.adapter.cancel_order(row["exchange_order_id"])
            except Exception:
                self._status(row, now, "UNKNOWN", "CANCEL_UNCERTAIN")
            else:
                self._apply_snapshot(row, snapshot, now, reason)
            return self._result(order_id)

    def manage_open_makers(self, books_by_token, now, *, runaway_cents=1.5, crash_cents=3.0):
        rows = self.conn.execute("""
            SELECT * FROM exec_intents WHERE state IN ('OPEN','PARTIALLY_FILLED')
            AND order_type='GTC_POST_ONLY'
        """).fetchall()
        results = []
        for row in rows:
            if row["expires_at"] is not None and now >= row["expires_at"]:
                results.append(self._cancel(row["client_order_id"], now, "TTL_EXPIRED"))
                continue
            book = books_by_token.get(row["token_id"])
            if not isinstance(book, dict):
                continue
            bid = _book_price(book.get("best_bid"))
            ask = _book_price(book.get("best_ask"))
            limit = row["limit_price"]
            if bid is not None and bid > limit + runaway_cents / 100.0 + 1e-12:
                reason = "RUNAWAY_BID"
            elif ask is not None and ask < limit - crash_cents / 100.0 - 1e-12:
                reason = "ADVERSE_CRASH_GUARD"
            else:
                continue
            results.append(self._cancel(row["client_order_id"], now, reason))
        return results

    def _set_halt(self, reason, now):
        self.conn.execute("""
            UPDATE exec_control SET halted=1, halt_reason=?, halted_at=? WHERE id=1 AND halted=0
        """, (reason, now))
        _audit(self.conn, now, "HALTED", detail=reason)

    def _notify_halt(self):
        try:
            # Use generic alert text so operator notes never reach Telegram.
            (self._alert or notifier.send_telegram)("Execution halted")
        except Exception:
            pass

    def trip_kill_switch(self, reason, now):
        """Persist a halt and send a best-effort alert. Use a public reason code."""
        with _write(self.conn):
            self._set_halt(reason, now)
        self._notify_halt()

    def emergency_halt(self, reason, now):
        """Halt first, then attempt all cancellations (cancel-only always allowed)."""
        with _write(self.conn):
            self._set_halt(reason, now)
        try:
            results = []
            rows = self.conn.execute("""
                SELECT client_order_id, exchange_order_id FROM exec_intents
                WHERE exchange_order_id IS NOT NULL AND state IN ('OPEN','PARTIALLY_FILLED','UNKNOWN')
            """).fetchall()
            attempted = {row["exchange_order_id"] for row in rows}
            for row in rows:
                results.append(self._cancel(row["client_order_id"], now, "EMERGENCY_HALT"))
            try:
                open_orders = list(self.adapter.get_open_orders())
            except Exception:
                with self.conn:
                    _audit(self.conn, now, "OPEN_ORDERS_LOOKUP_UNCERTAIN")
                return results
            for snapshot in open_orders:
                ex_id = getattr(snapshot, "exchange_order_id", None)
                cid = getattr(snapshot, "client_order_id", None)
                if not isinstance(ex_id, str) or not ex_id or ex_id in attempted:
                    continue
                attempted.add(ex_id)
                with _write(self.conn):
                    row = self._row(cid) if isinstance(cid, str) else None
                    try:
                        outcome = self.adapter.cancel_order(ex_id)
                    except Exception:
                        _audit(self.conn, now, "EMERGENCY_CANCEL_UNCERTAIN",
                               row["client_order_id"] if row else None)
                        if row and row["state"] in _ACTIVE:
                            self._status(row, now, "UNKNOWN", "CANCEL_UNCERTAIN")
                    else:
                        confirmed = (isinstance(outcome, ExchangeOrder)
                                     and outcome.client_order_id == snapshot.client_order_id
                                     and outcome.exchange_order_id == snapshot.exchange_order_id
                                     and outcome.state in ("CANCELLED", "FILLED"))
                        _audit(self.conn, now, "EMERGENCY_CANCEL_CONFIRMED" if confirmed
                               else "EMERGENCY_CANCEL_UNCERTAIN", row["client_order_id"] if row else None)
                        if row and row["state"] in _ACTIVE:
                            self._apply_snapshot(row, outcome, now, "EMERGENCY_HALT")
                            results.append(self._result(row["client_order_id"]))
            return results
        finally:
            self._notify_halt()


def _book_price(value):
    try:
        price = _decimal(value)
        return float(price) if 0 < price < 1 else None
    except (DecimalException, ValueError, TypeError):
        return None


def _demo(chaos):
    def verify(condition, message):
        if not condition:
            raise RuntimeError(message)
        print(f"PASS  {message}")

    with TemporaryDirectory() as directory:
        adapter = SimulatedExchangeAdapter()
        loss = [0]
        with closing(ExecutionEngine(Path(directory) / "execution.sqlite", adapter,
                                     daily_realized_loss_usdc=lambda now: loss[0],
                                     alert=lambda message: None)) as engine:
            now = int(time.time())
            book = dict(best_ask=0.51, tick_size=0.001, min_order_size=1)

            def maker(condition):
                return engine.submit_pocket1_maker(condition, condition, 0.50, 10, book,
                                                   now + 60, now)

            def taker(condition):
                return engine.submit_pocket2_taker(condition, condition, 0.50, 10, book, now)

            if not chaos:
                verify(maker("maker")["state"] == "OPEN" and taker("taker")["state"] == "FILLED",
                       "simulated maker and capped taker")
                return

            adapter.timeout_after_accept = True
            unknown = taker("timeout")
            recovered = engine.reconcile(now)[0]
            duplicate = taker("timeout")
            verify(unknown["state"] == "UNKNOWN" and recovered["state"] == "FILLED"
                   and duplicate["duplicate_blocked"] and adapter.place_calls == 1,
                   "accepted timeout reconciled with no duplicate submission")
            adapter.transient_503 = True
            taker("unavailable")
            verify(engine.reconcile(now)[0]["last_error"] == "NOT_FOUND",
                   "pre-acceptance 503 reconciled as absent")
            adapter.post_only_reject = True
            verify(maker("rejected")["state"] == "REJECTED", "exchange post-only rejection recorded")
            adapter.partial_fill_ratio = Decimal("0.6")
            partial = taker("partial")
            verify(partial["state"] == "FILLED"
                   and 0 < partial["filled_shares"] < partial["requested_shares"],
                   "partial FAK finalized with the actual fill")
            for condition in ("runaway", "crash", "ttl", "emergency"):
                maker(condition)
            cancelled = engine.manage_open_makers(
                {"runaway": {"best_bid": 0.52}, "crash": {"best_ask": 0.46}}, now
            )
            verify({order["last_error"] for order in cancelled}
                   == {"RUNAWAY_BID", "ADVERSE_CRASH_GUARD"}, "runaway and crash guards cancelled makers")
            verify(engine.manage_open_makers({}, now + 60)[0]["last_error"] == "TTL_EXPIRED",
                   "expired makers cancelled")
            maker("emergency-replacement")
            loss[0] = 25
            verify(taker("loss")["reason"] == "DAILY_LOSS_CAP", "daily loss tripped the kill switch")
            engine.emergency_halt("DEMO_EMERGENCY", now + 60)
            verify(not adapter.get_open_orders() and taker("halted")["reason"] == "HALTED",
                   "emergency cancel-all left no open orders and blocked new entries")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--simulate", action="store_true", help="run a basic simulation (default)")
    modes.add_argument("--demo-chaos", action="store_true", help="verify simulated failure recovery")
    _demo(parser.parse_args().demo_chaos)


if __name__ == "__main__":
    main()
