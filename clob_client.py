"""Read-only clients for the public Polymarket endpoints."""

from decimal import Decimal
import json
import math
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

CLOB = "https://clob.polymarket.com"
GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"


def number(value, default=None):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (ValueError, TypeError, OverflowError):
        return default


def parse_book(book: dict) -> dict:
    if not isinstance(book, dict):
        raise ValueError("Invalid CLOB order book")

    def levels(key, reverse):
        result = []
        raw_levels = book.get(key) or []
        if not isinstance(raw_levels, list):
            raise ValueError("Invalid CLOB price levels")
        for level in raw_levels:
            if not isinstance(level, dict):
                raise ValueError("Invalid CLOB price level")
            price = number(level.get("price"))
            size = number(level.get("size"))
            if price is not None and 0 < price < 1 and size is not None and size > 0:
                result.append((price, size))
        return sorted(result, key=lambda level: level[0], reverse=reverse)

    bids = levels("bids", True)
    asks = levels("asks", False)
    bid = bids[0][0] if bids else None
    ask = asks[0][0] if asks else None
    two_sided = bid is not None and ask is not None
    tick = number(book.get("tick_size"), 0.001)
    return {
        "bids": bids, "asks": asks, "best_bid": bid, "best_ask": ask,
        "spread": ask - bid if two_sided else None,
        "mid": (ask + bid) / 2 if two_sided else None,
        "tick_size": tick if 0 < tick < 1 else 0.001,
        "min_order_size": number(book.get("min_order_size")),
        "last_trade_price": number(book.get("last_trade_price")),
        "bid_depth_usdc": math.fsum(p * s for p, s in bids[:5]),
        "ask_depth_usdc": math.fsum(p * s for p, s in asks[:5]),
    }


def simulate_taker_buy(parsed_book: dict, stake_usdc: float) -> dict | None:
    if not math.isfinite(stake_usdc) or stake_usdc <= 0:
        return None
    remaining = stake_usdc
    shares = 0.0
    used = 0
    for price, size in parsed_book["asks"]:
        if not 0.005 < price < 0.995:
            continue
        spent = min(remaining, price * size)
        shares += spent / price
        remaining -= spent
        used += 1
        if remaining <= 1e-12:
            return dict(vwap=stake_usdc / shares, shares=shares, levels_used=used,
                        best_ask=parsed_book["asks"][0][0], worst_fill=price)
    return None


def get_maker_bid_price(parsed_book: dict) -> float | None:
    ask = parsed_book["best_ask"]
    if ask is None:
        return None
    ask = Decimal(str(ask))
    tick = Decimal(str(parsed_book["tick_size"]))
    bid = parsed_book["best_bid"]
    target = Decimal(str(bid)) if bid is not None else ask - tick
    limit = (target // tick) * tick
    if limit >= ask:
        limit = (ask // tick) * tick
        if limit == ask:
            limit -= tick
    return float(limit) if limit > 0 else None


class CLOBClient:
    def _get(self, base, path, **params):
        request = Request(f"{base}{path}?{urlencode(params, doseq=True)}",
                          headers={"User-Agent": "PolymarketPaperEngine/1.0"})
        for attempt in range(3):
            try:
                with urlopen(request, timeout=15) as response:
                    return json.load(response)
            except HTTPError as error:
                error.close()
                if error.code != 429 and not 500 <= error.code < 600:
                    raise
                if attempt == 2:
                    raise
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
            time.sleep(2 ** attempt)

    @staticmethod
    def _rows(payload):
        if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
            raise ValueError("Invalid API records")
        return payload

    def fetch_open_markets_window(self, end_min_iso, end_max_iso, min_vol, max_pages=5,
                                  *, max_vol=None):
        markets = []
        volume = {"volume_num_min": min_vol}
        if max_vol is not None:
            volume["volume_num_max"] = max_vol
        for page in range(max_pages):
            batch = self._rows(self._get(GAMMA, "/markets", closed="false", active="true",
                                        limit=100, offset=page * 100, order="volumeNum",
                                        ascending="false", end_date_min=end_min_iso,
                                        end_date_max=end_max_iso, **volume))
            for market in batch:
                amount = number(market.get("volumeNum"), 0)
                if amount >= min_vol and (max_vol is None or amount <= max_vol):
                    markets.append(market)
            if len(batch) < 100:
                break
        return markets

    def fetch_markets_by_condition_ids(self, cids, closed=True):
        ids = list(dict.fromkeys(cids))
        markets = []
        for start in range(0, len(ids), 20):
            markets.extend(self._rows(self._get(GAMMA, "/markets", closed=str(closed).lower(),
                                                limit=100, condition_ids=ids[start:start + 20])))
        return markets

    def fetch_book(self, token_id):
        book = self._get(CLOB, "/book", token_id=token_id)
        if not isinstance(book, dict) or not any(key in book for key in ("bids", "asks")):
            raise ValueError("Invalid CLOB order book")
        return book

    def fetch_wallet_trades(self, wallet, limit=20, min_cash=50):
        return self._trades(user=wallet, limit=limit, filter_type="CASH", filter_amount=min_cash)

    def fetch_market_trades(self, cid, limit=30):
        return self._trades(condition_id=cid, limit=limit)

    def _trades(self, **params):
        payload = self._get(DATA, "/v2/trades", **params)
        if not isinstance(payload, dict):
            raise ValueError("Invalid trade response")
        return self._rows(payload.get("data"))
