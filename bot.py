#!/usr/bin/env python3
"""Live trading bot for the predicted-stocks-week-01 bounty on predicted.gg.

Strategy summary
----------------
The race is scored by annualized MPPM with gamma=10, split by day, and only
a positive score pays. MPPM with a high gamma punishes variance hard, so
this bot trades like a risk-averse allocator rather than a gambler:

* Diversified, capped exposure: SPY 22%, QQQ 16%, MSFT/AAPL/NVDA 8% each
  (about 62% of equity in total, the rest stays in cash).
* Momentum filter from Stooq daily bars: a name whose 5-day or 20-day
  return is negative gets its target halved; if both are negative the
  target goes to zero, except SPY/QQQ which are only halved so the book
  keeps some market exposure. Missing momentum data never penalizes.
* Slow ramping: each poll moves a name at most 4% of equity toward its
  target, with a $400 minimum order and a 0.8%-of-equity deadband. Over
  five sessions this naturally produces well over the 10 required fills
  without churn.
* Drawdown brakes: more than 3% below peak equity halves every target;
  more than 5% liquidates everything and halts for the rest of the race.

Environment
-----------
CT_API_KEY    required, Bearer key for predicted.gg
RACE_COMMIT8  required, 8 hex chars; orders are tagged mf1.<commit8>.<n>
STATE_PATH    state file path (default bot-state.json)
DRY_RUN       "1" prints intended orders without sending them
POLL_SECONDS  seconds between polls (default 300)
PREDICTED_API_URL / CT_API_URL  optional API base override

Python 3.13 standard library only; no third-party dependencies.
"""

import csv
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

API_BASE = (
    os.environ.get("PREDICTED_API_URL")
    or os.environ.get("CT_API_URL")
    or "https://api.predicted.gg"
).rstrip("/")

TARGET_WEIGHTS = {
    "SPY": 0.22,
    "QQQ": 0.16,
    "MSFT": 0.08,
    "AAPL": 0.08,
    "NVDA": 0.08,
}
INDEX_SYMBOLS = {"SPY", "QQQ"}
MAX_MOVE_FRACTION = 0.04       # per symbol, per poll, as a share of equity
MIN_ORDER_USD = 400.0
DEADBAND_FRACTION = 0.008      # ignore drift smaller than 0.8% of equity
DRAWDOWN_HALVE = 0.03
DRAWDOWN_HALT = 0.05
MOMENTUM_CACHE_SECONDS = 6 * 3600

ET = ZoneInfo("America/New_York")
# 2026 race calendar: Dec 24 is an early close (13:00 ET), Dec 25 is a
# holiday. The bot stops 5 minutes before each close.
EARLY_CLOSE_DATES = {(2026, 12, 24)}
HOLIDAY_DATES = {(2026, 12, 25)}


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def build_opener() -> urllib.request.OpenerDirector:
    """Opener that honors the egress proxy from the environment.

    The sandbox reaches the internet through an authenticated proxy named
    by https_proxy/http_proxy; urllib does not pick it up on its own in
    every setup, so wire a ProxyHandler explicitly.
    """
    proxies = {}
    for scheme in ("https", "http"):
        value = (
            os.environ.get(f"{scheme}_proxy")
            or os.environ.get(f"{scheme.upper()}_PROXY")
        )
        if value:
            proxies[scheme] = value
    if proxies:
        return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    return urllib.request.build_opener()


OPENER = build_opener()


def http_json(method: str, url: str, api_key: str, body: dict | None = None) -> dict:
    data = None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "predicted-stocks-bot/1.0",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with OPENER.open(request, timeout=30) as response:
        payload = response.read().decode("utf-8")
    return json.loads(payload) if payload else {}


def http_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "predicted-stocks-bot/1.0"})
    with OPENER.open(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace")


def to_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class State:
    """Persistent bot state: order sequence, equity anchors, halt flag.

    seq only ever increases and is persisted before an order is sent, so a
    crash or restart can never reuse a client_order_id.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seq = 0
        self.start_equity: float | None = None
        self.peak_equity: float | None = None
        self.halted = False
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                self.seq = int(data.get("seq", 0))
                self.start_equity = data.get("start_equity")
                self.peak_equity = data.get("peak_equity")
                self.halted = bool(data.get("halted", False))
            except (OSError, ValueError, TypeError) as exc:
                log(f"state file unreadable ({exc}); starting fresh")

    def save(self) -> None:
        payload = {
            "seq": self.seq,
            "start_equity": self.start_equity,
            "peak_equity": self.peak_equity,
            "halted": self.halted,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def next_seq(self) -> int:
        self.seq += 1
        self.save()
        return self.seq


def in_trading_window(now_et: datetime) -> bool:
    if now_et.weekday() >= 5:  # Saturday / Sunday
        return False
    date_key = (now_et.year, now_et.month, now_et.day)
    if date_key in HOLIDAY_DATES:
        return False
    close = dtime(12, 55) if date_key in EARLY_CLOSE_DATES else dtime(15, 55)
    return dtime(9, 35) <= now_et.time() <= close


def fetch_prices() -> dict[str, float]:
    """Latest closes from Stooq's free quote CSV. Empty dict on failure."""
    symbols = ",".join(f"{s.lower()}.us" for s in TARGET_WEIGHTS)
    url = f"https://stooq.com/q/l/?s={symbols}&f=sd2t2ohlcv&h&e=csv"
    prices: dict[str, float] = {}
    try:
        rows = csv.DictReader(io.StringIO(http_text(url)))
        for row in rows:
            raw_symbol = (row.get("Symbol") or "").upper()
            symbol = raw_symbol.removesuffix(".US")
            close = to_float(row.get("Close"), default=float("nan"))
            if symbol in TARGET_WEIGHTS and close == close and close > 0:
                prices[symbol] = close
    except Exception as exc:  # noqa: BLE001 - caller falls back to mark prices
        log(f"stooq price fetch failed: {exc}")
    return prices


class MomentumCache:
    """5-day and 20-day returns per symbol from Stooq daily bars."""

    def __init__(self) -> None:
        self.fetched_at = 0.0
        self.returns: dict[str, tuple[float, float]] = {}

    def get(self) -> dict[str, tuple[float, float]]:
        now = time.time()
        if self.returns and now - self.fetched_at < MOMENTUM_CACHE_SECONDS:
            return self.returns
        fresh: dict[str, tuple[float, float]] = {}
        for symbol in TARGET_WEIGHTS:
            url = f"https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d"
            try:
                rows = list(csv.DictReader(io.StringIO(http_text(url))))
                closes = [to_float(r.get("Close"), float("nan")) for r in rows]
                closes = [c for c in closes if c == c and c > 0]
                if len(closes) >= 21:
                    ret5 = closes[-1] / closes[-6] - 1.0
                    ret20 = closes[-1] / closes[-21] - 1.0
                    fresh[symbol] = (ret5, ret20)
            except Exception as exc:  # noqa: BLE001 - missing data = no penalty
                log(f"momentum fetch failed for {symbol}: {exc}")
        if fresh:
            self.returns = fresh
            self.fetched_at = now
        return self.returns


def momentum_factor(symbol: str, returns: dict[str, tuple[float, float]]) -> float:
    pair = returns.get(symbol)
    if pair is None:
        return 1.0
    ret5, ret20 = pair
    negatives = int(ret5 < 0) + int(ret20 < 0)
    if negatives == 0:
        return 1.0
    if negatives == 2 and symbol not in INDEX_SYMBOLS:
        return 0.0
    return 0.5


def compute_targets(
    equity: float,
    state: State,
    returns: dict[str, tuple[float, float]],
    now_et: datetime,
) -> dict[str, float]:
    """Target dollar value per symbol after momentum and risk scaling."""
    if state.halted:
        return {symbol: 0.0 for symbol in TARGET_WEIGHTS}
    scale = 1.0
    if state.peak_equity:
        drawdown = 1.0 - equity / state.peak_equity
        if drawdown > DRAWDOWN_HALT:
            state.halted = True
            state.save()
            log(f"drawdown {drawdown:.2%} > {DRAWDOWN_HALT:.0%}; liquidating and halting")
            return {symbol: 0.0 for symbol in TARGET_WEIGHTS}
        if drawdown > DRAWDOWN_HALVE:
            scale = 0.5
            log(f"drawdown {drawdown:.2%} > {DRAWDOWN_HALVE:.0%}; targets halved")
    # Final-day lock-in: on 2026-12-30 after 14:00 ET, if the book is up at
    # least 1.2% versus the starting equity, cut targets to 15% of normal
    # so a late-session reversal cannot erase a positive MPPM. If still
    # below the starting equity there is nothing to protect (only a
    # positive score pays), so keep full exposure and try to climb back.
    if (
        (now_et.year, now_et.month, now_et.day) == (2026, 12, 30)
        and now_et.time() >= dtime(14, 0)
        and state.start_equity
    ):
        if equity >= state.start_equity * 1.012:
            scale *= 0.15
            log(
                f"final-day lock-in: equity ${equity:.2f} >= 101.2% of start "
                f"${state.start_equity:.2f}; targets cut to 15%"
            )
        else:
            log(
                f"final day, equity ${equity:.2f} below lock-in line; "
                "keeping exposure to fight back above start"
            )
    targets = {}
    for symbol, weight in TARGET_WEIGHTS.items():
        factor = momentum_factor(symbol, returns)
        targets[symbol] = equity * weight * factor * scale
    return targets


def place_order(
    api_key: str,
    commit8: str,
    state: State,
    symbol: str,
    side: str,
    usd_amount: float,
    price: float,
    held_qty: float,
    dry_run: bool,
) -> None:
    if side == "buy":
        body = {
            "symbol": symbol,
            "asset_class": "stock",
            "side": "buy",
            "type": "market",
            "notional": f"{usd_amount:.2f}",
            "time_in_force": "day",
        }
        description = f"buy {symbol} ${usd_amount:.2f} @ ~{price:.2f}"
    else:
        qty = min(usd_amount / price, held_qty)
        if qty <= 0:
            log(f"skip sell {symbol}: no shares held")
            return
        body = {
            "symbol": symbol,
            "asset_class": "stock",
            "side": "sell",
            "type": "market",
            "qty": f"{qty:.6f}",
            "time_in_force": "day",
        }
        description = f"sell {symbol} {qty:.6f} sh (~${qty * price:.2f}) @ ~{price:.2f}"
    if dry_run:
        log(f"DRY_RUN would {description} (tag mf1.{commit8}.<next>)")
        return
    seq = state.next_seq()  # persisted before the order leaves the process
    body["client_order_id"] = f"mf1.{commit8}.{seq}"
    result = http_json("POST", f"{API_BASE}/v1/orders", api_key, body)
    order = result.get("order") or {}
    receipt = result.get("receipt") or {}
    log(
        f"order {description} tag={body['client_order_id']} "
        f"status={order.get('status')} order_id={receipt.get('order_id') or order.get('id')}"
    )


def run_once(
    api_key: str,
    commit8: str,
    state: State,
    momentum: MomentumCache,
    dry_run: bool,
) -> None:
    account = http_json("GET", f"{API_BASE}/v1/account", api_key)
    equity = to_float(account.get("equity"))
    if equity <= 0:
        raise RuntimeError(f"account equity not positive: {account.get('equity')!r}")
    if state.start_equity is None:
        state.start_equity = equity
    if state.peak_equity is None or equity > state.peak_equity:
        state.peak_equity = equity
    state.save()

    positions_payload = http_json("GET", f"{API_BASE}/v1/positions", api_key)
    held_qty: dict[str, float] = {}
    mark_price: dict[str, float] = {}
    for item in positions_payload.get("items") or []:
        symbol = str(item.get("symbol", "")).upper()
        held_qty[symbol] = to_float(item.get("qty"))
        mark = to_float(item.get("mark_price"))
        if mark > 0:
            mark_price[symbol] = mark

    prices = fetch_prices()
    for symbol in TARGET_WEIGHTS:
        if symbol not in prices and symbol in mark_price:
            prices[symbol] = mark_price[symbol]

    now_et = datetime.now(ET)
    targets = compute_targets(equity, state, momentum.get(), now_et)

    exposure = sum(
        held_qty.get(s, 0.0) * prices.get(s, 0.0) for s in TARGET_WEIGHTS
    )
    price_str = " ".join(
        f"{s}={prices[s]:.2f}" if s in prices else f"{s}=n/a" for s in TARGET_WEIGHTS
    )
    log(
        f"equity=${equity:.2f} exposure=${exposure:.2f} "
        f"({exposure / equity:.1%}) halted={state.halted} prices: {price_str}"
    )

    max_move = equity * MAX_MOVE_FRACTION
    deadband = equity * DEADBAND_FRACTION
    for symbol in TARGET_WEIGHTS:
        price = prices.get(symbol)
        if not price or price <= 0:
            log(f"skip {symbol}: no external or mark price this round")
            continue
        current_value = held_qty.get(symbol, 0.0) * price
        delta = targets[symbol] - current_value
        if abs(delta) < deadband:
            continue
        move = max(-max_move, min(max_move, delta))
        if abs(move) < MIN_ORDER_USD:
            # Below the minimum order: only top up a buy if the full gap
            # justifies it, otherwise leave the position alone.
            if abs(delta) < MIN_ORDER_USD:
                continue
            move = MIN_ORDER_USD if delta > 0 else -MIN_ORDER_USD
        side = "buy" if move > 0 else "sell"
        place_order(
            api_key,
            commit8,
            state,
            symbol,
            side,
            abs(move),
            price,
            held_qty.get(symbol, 0.0),
            dry_run,
        )


def main() -> int:
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("RACE_COMMIT8 must be exactly 8 hex characters", file=sys.stderr)
        return 2
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    try:
        poll_seconds = max(30, int(os.environ.get("POLL_SECONDS", "300")))
    except ValueError:
        poll_seconds = 300
    state = State(Path(os.environ.get("STATE_PATH", "bot-state.json")))
    momentum = MomentumCache()
    log(
        f"starting bot commit8={commit8} dry_run={dry_run} "
        f"poll={poll_seconds}s seq={state.seq} halted={state.halted}"
    )
    consecutive_failures = 0
    while True:
        now_et = datetime.now(ET)
        if not in_trading_window(now_et):
            log(f"outside trading window (ET {now_et:%Y-%m-%d %H:%M}); sleeping")
            time.sleep(min(poll_seconds, 60))
            continue
        try:
            run_once(api_key, commit8, state, momentum, dry_run)
            consecutive_failures = 0
            time.sleep(poll_seconds)
        except Exception as exc:  # noqa: BLE001 - one bad round must not kill the bot
            consecutive_failures += 1
            backoff = min(poll_seconds * (2 ** consecutive_failures), 1800)
            log(f"round failed ({consecutive_failures} in a row): {exc}; backoff {backoff}s")
            time.sleep(backoff)


if __name__ == "__main__":
    raise SystemExit(main())
