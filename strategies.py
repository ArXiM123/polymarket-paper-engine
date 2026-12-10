"""Paper execution, settlement, risk, and signal selection."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from decimal import Decimal
from functools import wraps
from inspect import signature
import json
import logging
import math
from pathlib import Path
from urllib.error import URLError

from classifiers import (SPORT, TECH, audit_resolution_description, classify_category,
                         fix_mojibake, get_correlation_group, has_binary_release_risk,
                         is_updown_market, is_weather_market, parse_iso_to_unix)
from clob_client import get_maker_bid_price, number, parse_book, simulate_taker_buy
import config as cfg
import storage as db

LOG = logging.getLogger(__name__)
API_ERRORS = (OSError, URLError, ValueError, KeyError)


def previewable(func):
    """Individual dry-run calls return simulated results and roll back all writes."""
    bind = signature(func).bind

    @wraps(func)
    def run(conn, *args, **kwargs):
        if not bind(conn, *args, **kwargs).arguments.get("dry_run"):
            return func(conn, *args, **kwargs)
        conn.execute("SAVEPOINT strategy_preview")
        try:
            return func(conn, *args, **kwargs)
        finally:
            conn.execute("ROLLBACK TO strategy_preview")
            conn.execute("RELEASE strategy_preview")
    return run


def load_watchlist(path) -> dict[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    unicorns = {row["wallet"].lower() for row in data["pro_30_edge5_unicorns"]}
    pros = {row["wallet"].lower() for row in data["pro_50_profitable_pros"]}
    overlap = unicorns & pros
    return {wallet: ("UNICORN+PRO50" if wallet in overlap else
                     "UNICORN" if wallet in unicorns else "PRO50")
            for wallet in sorted(unicorns | pros)}


def sequence(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def market_info(market):
    title = fix_mojibake(str(market.get("question") or market.get("title") or ""))
    events = sequence(market.get("events"))
    event = events[0] if events and isinstance(events[0], dict) else {}
    slug = str(event.get("slug") or market.get("eventSlug") or market.get("event_slug")
               or market.get("slug") or "")
    return dict(condition_id=market.get("conditionId"), title=title, event_slug=slug,
                category=classify_category(title, slug),
                correlation_group=get_correlation_group(title, slug) or market.get("conditionId"))


def equity_parts(conn, pocket):
    account = db.get_account(conn, pocket)
    orders = db.list_orders(conn, pocket, db.ACTIVE)
    reserved = math.fsum(o["stake_usdc"] for o in orders if o["status"] == "PENDING_MAKER")
    open_value = math.fsum(
        o["shares"] * (o["mark_price"] if o["mark_price"] is not None else o["fill_price"])
        for o in orders if o["status"] == "OPEN"
    )
    return account, reserved, open_value, account["cash"] + reserved + open_value


def update_risk(conn, pocket, events):
    account, reserved, open_value, equity = equity_parts(conn, pocket)
    peak = max(account["peak_equity"], equity)
    drawdown = (peak - equity) / peak * 100
    paused = bool(account["paused"]) or drawdown >= cfg.MAX_DRAWDOWN_STOP_PCT
    if paused and not account["paused"]:
        events.append(dict(type="circuit_breaker", pocket=pocket, drawdown_pct=drawdown))
    conn.execute("UPDATE accounts SET peak_equity=?, paused=? WHERE pocket=?",
                 (peak, int(paused), pocket))
    return account["cash"], reserved, open_value, equity, peak, drawdown, int(paused)


def change_cash(conn, pocket, amount):
    conn.execute("UPDATE accounts SET cash=cash+? WHERE pocket=?", (amount, pocket))


def expire(conn, order, now, reason):
    db.update_order(conn, order["id"], status="EXPIRED", closed_at=now, reason=reason)
    change_cash(conn, order["pocket"], order["stake_usdc"])
    return dict(order) | dict(type="expired", status="EXPIRED", closed_at=now, reason=reason)


@previewable
def settle_orders(conn, client, now, dry_run=False) -> list[dict]:
    orders = db.list_orders(conn, statuses=db.ACTIVE)
    events = []
    ids = list(dict.fromkeys(o["condition_id"] for o in orders))
    markets = {}
    for start in range(0, len(ids), 20):
        try:
            markets.update((m.get("conditionId"), m) for m in
                           client.fetch_markets_by_condition_ids(ids[start:start + 20], closed=True))
        except API_ERRORS as error:
            LOG.warning("Settlement metadata unavailable (%s)", type(error).__name__)
    for order in orders:
        market = markets.get(order["condition_id"], {})
        closed = market.get("closed") is True
        if order["status"] == "PENDING_MAKER":
            if closed or now >= order["expires_at"]:
                events.append(expire(conn, order, now, "MARKET_CLOSED" if closed else "TTL_EXPIRED"))
            continue
        prices = [number(p) for p in sequence(market.get("outcomePrices"))]
        if not closed or len(prices) != 2 or any(p is None or not 0 <= p <= 1 for p in prices):
            continue
        if prices[0] >= 0.99 and prices[1] <= 0.01:
            winner = 0
        elif prices[1] >= 0.99 and prices[0] <= 0.01:
            winner = 1
        else:
            continue
        payout = order["shares"] if order["outcome_index"] == winner else 0.0
        pnl = payout - order["stake_usdc"]
        fields = dict(status="SETTLED", closed_at=now, payout_usdc=payout, pnl_usdc=pnl)
        db.update_order(conn, order["id"], **fields)
        change_cash(conn, order["pocket"], payout)
        events.append(dict(order) | fields | {"type": "settled"})
    for pocket in cfg.POCKETS:
        update_risk(conn, pocket, events)
    return events


def live_book(client, token):
    try:
        return parse_book(client.fetch_book(token))
    except API_ERRORS as error:
        LOG.warning("Order book unavailable (%s)", type(error).__name__)
        return None


def trade_rows(payload):
    return payload["data"] if isinstance(payload, dict) else payload


@previewable
def check_maker_fills(conn, client, now, dry_run=False) -> list[dict]:
    events = []
    for order in db.list_orders(conn, statuses=("PENDING_MAKER",)):
        if now >= order["expires_at"]:
            events.append(expire(conn, order, now, "TTL_EXPIRED"))
            continue
        book = live_book(client, order["token_id"])
        try:
            prints = trade_rows(client.fetch_market_trades(order["condition_id"], limit=30))
        except API_ERRORS as error:
            LOG.warning("Maker trade prints unavailable (%s)", type(error).__name__)
            prints = []
        limit = order["limit_price"]
        print_threshold = Decimal(str(limit)) - Decimal("0.002")
        runaway_threshold = Decimal(str(limit)) + Decimal("0.015")
        ask = book["best_ask"] if book else None
        bid = book["best_bid"] if book else None
        crossed = ask is not None and ask <= limit + 1e-12
        printed = any(
            str(trade.get("token_id")) == order["token_id"]
            and order["created_at"] < number(trade.get("timestamp"), 0) <= now
            and 0 < Decimal(str(number(trade.get("price"), 0))) < print_threshold
            for trade in prints
        )
        if crossed or printed:
            fields = dict(status="OPEN", fill_price=limit, shares=order["stake_usdc"] / limit,
                          filled_at=now, mark_price=bid)
            db.update_order(conn, order["id"], **fields)
            events.append(dict(order) | fields | {"type": "filled"})
        elif bid is not None and Decimal(str(bid)) > runaway_threshold:
            events.append(expire(conn, order, now, "RUNAWAY_BID"))
    return events


def reject(conn, now, pocket, info, stats, reason, detail=None, wallet=None):
    stats["skipped"] += 1
    db.log_skipped(conn, now, pocket, info["condition_id"], info["title"], reason, detail, wallet)


def budget(conn, pocket, info):
    if db.has_order_for_market(conn, pocket, info["condition_id"]):
        return None, "MARKET_ALREADY_TRADED"
    if db.has_active_cluster(conn, pocket, info["correlation_group"]):
        return None, "ACTIVE_CLUSTER"
    account, _, _, equity = equity_parts(conn, pocket)
    stake = min(cfg.MAX_STAKE, max(cfg.MIN_STAKE, cfg.STAKE_PCT * equity))
    if stake > account["cash"]:
        return None, "INSUFFICIENT_CASH"
    if db.open_exposure_usdc(conn, pocket) + stake > cfg.MAX_EXPOSURE_PCT * equity + 1e-12:
        return None, "EXPOSURE_CAP"
    return stake, None


def place(conn, pocket, info, stake, now, **fields):
    order = dict(info, pocket=pocket, stake_usdc=stake, created_at=now, **fields)
    order["id"] = db.insert_order(conn, **order)
    change_cash(conn, pocket, -stake)
    return order


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat()


def new_stats(conn, pocket):
    events = []
    paused = bool(update_risk(conn, pocket, events)[-1])
    return dict(scanned=0, skipped=0, placed=0, errors=0, paused=paused, events=events)


@previewable
def scan_pocket1_tail(conn, client, now, dry_run=False) -> dict:
    pocket = cfg.POCKET1
    stats = new_stats(conn, pocket)
    if stats["paused"]:
        return stats
    start = now + cfg.P1_MIN_HOURS_TO_END * 3600
    end = now + cfg.P1_MAX_HOURS_TO_END * 3600
    try:
        markets = client.fetch_open_markets_window(iso(start), iso(end), cfg.P1_MIN_VOL,
                                                   max_vol=cfg.P1_MAX_VOL)
    except API_ERRORS as error:
        LOG.warning("Tail market scan unavailable (%s)", type(error).__name__)
        stats["errors"] += 1
        return stats
    for market in markets:
        stats["scanned"] += 1
        info = market_info(market)
        title, slug = info["title"], info["event_slug"]
        end_ts = parse_iso_to_unix(market.get("endDate"))
        if (not info["condition_id"] or market.get("closed") is True
                or market.get("active") is False or end_ts is None or not start <= end_ts <= end
                or not cfg.P1_MIN_VOL <= number(market.get("volumeNum"), 0) <= cfg.P1_MAX_VOL):
            continue
        if info["category"] == SPORT or is_updown_market(title, slug):
            continue
        if cfg.P1_SKIP_TECH and info["category"] == TECH:
            reject(conn, now, pocket, info, stats, "TECH_EXCLUDED")
            continue
        if cfg.P1_SKIP_WEATHER and is_weather_market(title, slug):
            reject(conn, now, pocket, info, stats, "WEATHER_EXCLUDED")
            continue
        risk = has_binary_release_risk(title, slug)
        if risk:
            reject(conn, now, pocket, info, stats, "BINARY_RELEASE_RISK", risk)
            continue
        uma_risk = audit_resolution_description(market.get("description") or "")
        if uma_risk:
            reject(conn, now, pocket, info, stats, "UMA_DESCRIPTION_RISK", uma_risk)
            continue
        prices = sequence(market.get("outcomePrices"))
        tokens = sequence(market.get("clobTokenIds"))
        outcomes = sequence(market.get("outcomes"))
        if len(prices) != 2 or len(tokens) != 2 or len(outcomes) != 2:
            continue
        for index, price in enumerate(prices):
            if not cfg.P1_MIN_PRICE <= number(price, 0) <= cfg.P1_MAX_PRICE:
                continue
            stake, reason = budget(conn, pocket, info)
            if reason:
                reject(conn, now, pocket, info, stats, reason)
                break
            book = live_book(client, tokens[index])
            if book is None:
                reject(conn, now, pocket, info, stats, "BOOK_UNAVAILABLE")
                stats["errors"] += 1
                continue
            limit = get_maker_bid_price(book)
            if (book["spread"] is None or not 0 <= book["spread"] <= cfg.P1_MAX_SPREAD + 1e-12
                    or book["bid_depth_usdc"] < cfg.P1_MIN_BID_DEPTH_USDC):
                reject(conn, now, pocket, info, stats, "BOOK_QUALITY")
                continue
            if limit is None or not cfg.P1_MIN_PRICE <= limit <= cfg.P1_MAX_PRICE:
                reject(conn, now, pocket, info, stats, "MAKER_PRICE")
                continue
            if stake / limit < (book["min_order_size"] or 0):
                reject(conn, now, pocket, info, stats, "MIN_ORDER_SIZE")
                continue
            place(conn, pocket, info, stake, now, token_id=str(tokens[index]),
                  outcome=str(outcomes[index]), outcome_index=index, status="PENDING_MAKER",
                  limit_price=limit, expires_at=min(now + cfg.P1_MAKER_TTL_SEC, end_ts - 14400))
            stats["placed"] += 1
            break
    return stats


def wallet_bursts(wallet, tier, trades, now, max_age):
    groups = {}
    seen = set()
    for trade in trades:
        ts = number(trade.get("timestamp"), 0)
        price = number(trade.get("price"), 0)
        shares = number(trade.get("size"), 0)
        cid, token = trade.get("condition_id"), trade.get("token_id")
        index = number(trade.get("outcome_index"), -1)
        if (trade.get("side") != "BUY" or not now - max_age <= ts <= now
                or not 0 < price < 1 or shares <= 0 or not cid or not token or index not in (0, 1)):
            continue
        key = (cid, str(token), int(index))
        tx = trade.get("transaction_hash")
        fingerprint = (tx, key, ts, price, shares)
        if tx and fingerprint in seen:
            continue
        if tx:
            seen.add(fingerprint)
        groups.setdefault(key, []).append((ts, price, shares, trade))
    for (cid, token, index), group in groups.items():
        group.sort(key=lambda row: row[0], reverse=True)
        for start, (latest, _, _, latest_trade) in enumerate(group):
            window = [row for row in group[start:] if latest - row[0] <= cfg.P2_BURST_WINDOW_SEC]
            cost = math.fsum(price * shares for _, price, shares, _ in window)
            whale_price = cost / math.fsum(shares for _, _, shares, _ in window)
            if (cost >= cfg.P2_MIN_WHALE_USDC
                    and cfg.P2_MIN_WHALE_PRICE <= whale_price <= cfg.P2_MAX_WHALE_PRICE):
                yield dict(condition_id=cid, token_id=token, outcome_index=index,
                           outcome=str(latest_trade.get("outcome") or ""),
                           title=str(latest_trade.get("title") or ""), wallet=wallet,
                           tier=tier, ts=latest, whale_price=whale_price)
                break


def metadata_rejection(market, info, signal, now):
    if market.get("active") is not True or market.get("closed") is not False:
        return "MARKET_INACTIVE"
    end_ts = parse_iso_to_unix(market.get("endDate"))
    if end_ts is None or end_ts <= now + cfg.P2_MIN_HOURS_TO_END * 3600:
        return "END_WINDOW"
    if info["category"] == SPORT:
        return "SPORT"
    if cfg.P2_SKIP_TECH and info["category"] == TECH:
        return "TECH_EXCLUDED"
    if is_updown_market(info["title"], info["event_slug"]):
        return "UPDOWN"
    if number(market.get("volumeNum"), 0) < cfg.P2_MIN_VOL:
        return "LOW_VOLUME"
    tokens = sequence(market.get("clobTokenIds"))
    if tokens and (len(tokens) != 2 or str(tokens[signal["outcome_index"]]) != signal["token_id"]):
        return "TOKEN_MISMATCH"
    return None


@previewable
def scan_pocket2_unicorns(conn, client, watchlist, now, max_signal_age_sec,
                          workers=8, dry_run=False) -> dict:
    pocket = cfg.POCKET2
    stats = new_stats(conn, pocket)
    if stats["paused"]:
        return stats
    signals = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(client.fetch_wallet_trades, wallet, limit=20, min_cash=50): wallet
                   for wallet in watchlist}
        for future in as_completed(futures):
            wallet = futures[future]
            try:
                trades = trade_rows(future.result())
            except API_ERRORS as error:
                stats["errors"] += 1
                LOG.warning("Wallet poll failed (%s)", type(error).__name__)
                continue
            signals.extend(wallet_bursts(wallet, watchlist[wallet], trades, now, max_signal_age_sec))
    priority = {"UNICORN+PRO50": 0, "UNICORN": 1, "PRO50": 2}
    signals.sort(key=lambda s: (priority[s["tier"]], -s["ts"], s["wallet"],
                                s["condition_id"], s["token_id"]))
    ids = list(dict.fromkeys(s["condition_id"] for s in signals))
    markets = {}
    for start in range(0, len(ids), 20):
        try:
            markets.update((m.get("conditionId"), m) for m in
                           client.fetch_markets_by_condition_ids(ids[start:start + 20], closed=False))
        except API_ERRORS as error:
            LOG.warning("Whale market metadata unavailable (%s)", type(error).__name__)
            stats["errors"] += 1
    for signal in signals:
        stats["scanned"] += 1
        cid, wallet = signal["condition_id"], signal["wallet"]
        market = markets.get(cid)
        if market is None:
            reject(conn, now, pocket, signal, stats, "MARKET_METADATA_UNAVAILABLE", wallet=wallet)
            continue
        info = market_info(market)
        reason = metadata_rejection(market, info, signal, now)
        if reason:
            reject(conn, now, pocket, info, stats, reason, wallet=wallet)
            continue
        stake, reason = budget(conn, pocket, info)
        if reason:
            reject(conn, now, pocket, info, stats, reason, wallet=wallet)
            continue
        book = live_book(client, signal["token_id"])
        if book is None:
            reject(conn, now, pocket, info, stats, "BOOK_UNAVAILABLE", wallet=wallet)
            stats["errors"] += 1
            continue
        if book["spread"] is None or not 0 <= book["spread"] <= cfg.P2_MAX_SPREAD + 1e-12:
            reject(conn, now, pocket, info, stats, "SPREAD", str(book["spread"]), wallet)
            continue
        fill = simulate_taker_buy(book, stake)
        if not fill:
            reject(conn, now, pocket, info, stats, "INSUFFICIENT_LIQUIDITY", wallet=wallet)
            continue
        vwap = fill["vwap"]
        slippage = (vwap - signal["whale_price"]) * 100
        if slippage > cfg.P2_MAX_SLIPPAGE_CENTS + 1e-10:
            reject(conn, now, pocket, info, stats, "SLIPPAGE", f"{slippage:.4f} cents", wallet)
            continue
        if not cfg.P2_MIN_VWAP - 1e-12 <= vwap <= cfg.P2_MAX_VWAP + 1e-12:
            reject(conn, now, pocket, info, stats, "VWAP_RANGE", f"{vwap:.6f}", wallet)
            continue
        if fill["shares"] < (book["min_order_size"] or 0):
            reject(conn, now, pocket, info, stats, "MIN_ORDER_SIZE", wallet=wallet)
            continue
        fields = {key: signal[key] for key in
                  ("token_id", "outcome_index", "outcome", "wallet", "tier", "whale_price")}
        order = place(conn, pocket, info, stake, now, status="OPEN", fill_price=vwap,
                      shares=fill["shares"], filled_at=now, mark_price=book["best_bid"],
                      slippage_cents=slippage, **fields)
        stats["placed"] += 1
        stats["events"].append(order | {"type": "filled"})
        if update_risk(conn, pocket, stats["events"])[-1]:
            stats["paused"] = True
            break
    return stats


@previewable
def record_mark_to_market(conn, client, now, dry_run=False):
    books = {}
    events = []
    for order in db.list_orders(conn, statuses=("OPEN",)):
        token = order["token_id"]
        if token not in books:
            books[token] = live_book(client, token)
        book = books[token]
        if book is not None and book["best_bid"] is not None:
            db.update_order(conn, order["id"], mark_price=book["best_bid"])
        elif book is not None:
            db.update_order(conn, order["id"], mark_price=0.0)
    for pocket in cfg.POCKETS:
        db.record_snapshot(conn, now, pocket, *update_risk(conn, pocket, events))
    return events
