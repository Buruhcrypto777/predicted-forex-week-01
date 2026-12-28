#!/usr/bin/env python3
"""Muara FX Trend -- a measured trend follower for predicted.gg forex.

One tick does four things, in order:

1. Read the account, the open positions and the live fx catalogue from
   predicted.gg, plus hourly candles for the five main USD pairs from
   Kraken's public feed (predicted.gg publishes no quotes of its own).
2. Score each pair's trend from a fast/slow EMA gap and the 24-hour
   rate of change, both scaled by the pair's own recent volatility, so
   a quiet pair and a jumpy pair are judged on the same yardstick.
3. Turn each score into a target position, capped per pair and in
   total, because the race is scored with a heavy variance penalty:
   small steady gains beat large swings.
4. Diff the targets against the positions actually held and place at
   most one modest tranche order per pair toward the target. Market
   orders on predicted.gg fill only up to the size near the best price,
   so a position is built over several ticks rather than in one order.

The tick is idempotent: it always starts from the positions the venue
reports, never from what a previous tick hoped it had filled.

Usage:
    PREDICTED_API_KEY=... python3 bot.py --check
    PREDICTED_API_KEY=... python3 bot.py --dry-run --commit8 abc12345
    PREDICTED_API_KEY=... python3 bot.py --once --commit8 abc12345 \
        --state state.json

Paper trading only. The API key comes from the environment and is
never printed or written to disk.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as day_time
from pathlib import Path
from zoneinfo import ZoneInfo

PREDICTED_BASE = os.environ.get(
    "PREDICTED_API_URL", "https://api.predicted.gg"
).rstrip("/")
KRAKEN_BASE = "https://api.kraken.com/0/public"
USER_AGENT = "muara-fx-trend/1.0 (predicted-forex-week-01)"

# The five USD majors we follow, as (base, quote, Kraken pair code).
# Crosses without a direct Kraken feed (EUR-GBP, EUR-JPY, USD-JPY,
# USD-MXN) are deliberately left alone: five liquid pairs are plenty
# of diversification for a one-week race, and every price we act on is
# one we can see.
PAIRS = [
    ("EUR", "USD", "EURUSD"),
    ("GBP", "USD", "GBPUSD"),
    ("AUD", "USD", "AUDUSD"),
    ("USD", "CAD", "USDCAD"),
    ("USD", "CHF", "USDCHF"),
]

# Risk budget, as fractions of equity. Deliberately low leverage: with
# gamma=10 scoring, variance is taxed hard, and a liquidation ends the
# race at the floor.
PER_PAIR_CAP = 0.12        # largest target in any single pair
GROSS_CAP = 0.40           # largest sum of |targets| across pairs
USD_DIRECTION_CAP = 0.32   # largest net bet on one side of the dollar;
                           # EUR/GBP/AUD longs are all the same short-USD
                           # trade wearing three coats
TRANCHE_CAP = 0.015        # largest single order, per tick per pair;
                            # small tranches fill fuller against the size
                            # shown near the best price
MIN_TRADE_FRACTION = 0.004  # ignore diffs smaller than this (churn)
SIGNAL_DEADBAND = 0.18     # |strength| below this means "no trend"
STOP_LOSS_FRACTION = 0.015  # exit a pair losing this much of equity
STOP_COOLDOWN_SECONDS = 12 * 3600
MAX_ORDERS_PER_TICK = 6

EMA_FAST = 12
EMA_SLOW = 36
ROC_HOURS = 24
VOL_HOURS = 72
MIN_CANDLES = 60


# ----------------------------------------------------------------------
# Small HTTP helpers. Reads may retry; order placement never does.
# ----------------------------------------------------------------------

def http_get_json(url: str, headers: dict | None = None,
                  attempts: int = 3) -> object:
    """GET JSON with a few retries for transient failures."""
    last_error: Exception | None = None
    for attempt in range(attempts):
        request = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, **(headers or {})}
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_error}")


def http_post_json(url: str, payload: dict, headers: dict) -> tuple[int, object]:
    """POST JSON exactly once. A retry could double an order, so a
    failure is reported to the caller instead of being repeated."""
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return exc.code, {"error": detail}


class Predicted:
    """Thin client for the predicted.gg paper-trading API."""

    def __init__(self, api_key: str) -> None:
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def get(self, path: str) -> object:
        return http_get_json(PREDICTED_BASE + path, self._headers)

    def account(self) -> dict:
        data = self.get("/v1/account")
        return data if isinstance(data, dict) else {}

    def positions(self) -> list[dict]:
        return _as_list(self.get("/v1/positions"))

    def instruments(self) -> list[dict]:
        return _as_list(self.get("/v1/instruments?asset_class=fx"))

    def place_market_order(self, *, tag: str, symbol: str, side: str,
                           notional_usd: float) -> tuple[int, object]:
        payload = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "fx",
            "side": side,
            "type": "market",
            "notional": f"{notional_usd:.2f}",
            "time_in_force": "gtc",
        }
        return http_post_json(
            PREDICTED_BASE + "/v1/orders", payload, self._headers
        )


def _as_list(data: object) -> list[dict]:
    """Accept a bare list or a wrapper object holding one."""
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        for key in ("items", "instruments", "positions", "data", "results"):
            value = data.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
    return []


def _to_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _truthy(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return bool(value)


# ----------------------------------------------------------------------
# Market data and the trend signal
# ----------------------------------------------------------------------

def kraken_hourly_closes(pair_code: str) -> list[float]:
    """Hourly closes from Kraken's public OHLC feed, oldest first.

    The final candle is still forming, so it is dropped: signals are
    computed from completed hours only.
    """
    query = urllib.parse.urlencode({"pair": pair_code, "interval": 60})
    data = http_get_json(f"{KRAKEN_BASE}/OHLC?{query}")
    if not isinstance(data, dict) or data.get("error"):
        raise RuntimeError(f"Kraken OHLC error for {pair_code}: "
                           f"{data.get('error') if isinstance(data, dict) else data}")
    result = data.get("result") or {}
    candles: list = []
    for value in result.values():
        # The result holds one candle list plus a "last" timestamp;
        # the list is the one we want, whatever key Kraken names it.
        if isinstance(value, list):
            candles = value
            break
    closes = [_to_float(row[4]) for row in candles
              if isinstance(row, (list, tuple)) and len(row) > 4]
    closes = [price for price in closes if price > 0]
    return closes[:-1] if len(closes) > 1 else closes


def _ema(values: list[float], span: int) -> float:
    weight = 2.0 / (span + 1)
    average = values[0]
    for value in values[1:]:
        average += weight * (value - average)
    return average


@dataclass
class Signal:
    pair: str                 # "EUR-USD"
    price: float              # latest completed hourly close
    strength: float           # -1 (strong downtrend) .. +1 (strong up)
    ema_gap_pct: float
    roc_pct: float
    daily_vol_pct: float


def trend_signal(pair: str, closes: list[float]) -> Signal | None:
    """Blend an EMA gap with 24h momentum, volatility-normalised.

    Both ingredients are divided by the pair's own daily volatility
    before squashing through tanh, so a 0.3% move in a quiet pair
    counts for more than the same move in a volatile one.
    """
    if len(closes) < MIN_CANDLES:
        return None
    price = closes[-1]
    fast = _ema(closes, EMA_FAST)
    slow = _ema(closes, EMA_SLOW)
    ema_gap = (fast - slow) / price
    roc = price / closes[-1 - ROC_HOURS] - 1.0

    log_returns = [
        math.log(closes[i] / closes[i - 1])
        for i in range(max(1, len(closes) - VOL_HOURS), len(closes))
    ]
    mean = sum(log_returns) / len(log_returns)
    variance = sum((r - mean) ** 2 for r in log_returns) / len(log_returns)
    daily_vol = max(math.sqrt(variance) * math.sqrt(24), 1e-4)

    strength = (
        0.6 * math.tanh(ema_gap / (0.75 * daily_vol))
        + 0.4 * math.tanh(roc / (1.5 * daily_vol))
    )
    return Signal(
        pair=pair,
        price=price,
        strength=max(-1.0, min(1.0, strength)),
        ema_gap_pct=ema_gap * 100,
        roc_pct=roc * 100,
        daily_vol_pct=daily_vol * 100,
    )


# ----------------------------------------------------------------------
# Catalogue and positions, parsed defensively
# ----------------------------------------------------------------------

@dataclass
class Instrument:
    symbol: str               # "EUR-USD.KRAKEN"
    pair: str                 # "EUR-USD"
    tradable: bool
    close_only: bool
    min_qty: float
    qty_increment: float


def parse_catalogue(rows: list[dict]) -> dict[str, Instrument]:
    catalogue: dict[str, Instrument] = {}
    for row in rows:
        symbol = str(row.get("symbol") or row.get("name") or "").strip()
        if "-" not in symbol:
            continue
        pair = symbol.split(".")[0].upper()
        catalogue[symbol.upper()] = Instrument(
            symbol=symbol,
            pair=pair,
            tradable=_truthy(row.get("tradable"), True),
            close_only=_truthy(row.get("close_only"), False),
            min_qty=_to_float(row.get("min_qty")),
            qty_increment=_to_float(row.get("qty_increment")),
        )
    return catalogue


def choose_instrument(pair: str, catalogue: dict[str, Instrument],
                      held_symbol: str | None) -> Instrument | None:
    """Pick the venue for a pair: keep the venue we already hold, else
    prefer KRAKEN, else MASSIVE_FX. A pair is only opened where the
    catalogue says it is tradable and not close-only; a held position
    may still be reduced on a close-only line."""
    if held_symbol and held_symbol.upper() in catalogue:
        return catalogue[held_symbol.upper()]
    for venue in ("KRAKEN", "MASSIVE_FX"):
        instrument = catalogue.get(f"{pair}.{venue}")
        if instrument and instrument.tradable and not instrument.close_only:
            return instrument
    return None


@dataclass
class Holding:
    symbol: str
    pair: str
    qty: float                # signed, in base currency
    unrealized_pnl: float | None


def parse_holdings(rows: list[dict]) -> dict[str, Holding]:
    """Map pair -> holding. Quantity sign comes from the qty itself or
    from a side/direction field when qty is reported unsigned."""
    holdings: dict[str, Holding] = {}
    for row in rows:
        symbol = str(row.get("symbol") or row.get("instrument") or "").strip()
        if "-" not in symbol:
            continue
        qty = _to_float(
            row.get("qty", row.get("quantity", row.get("size", row.get("amount"))))
        )
        side = str(row.get("side") or row.get("direction") or "").lower()
        if qty > 0 and side in {"short", "sell"}:
            qty = -qty
        if qty == 0:
            continue
        pnl_raw = row.get("unrealized_pnl", row.get("unrealised_pnl"))
        holdings[symbol.split(".")[0].upper()] = Holding(
            symbol=symbol,
            pair=symbol.split(".")[0].upper(),
            qty=qty,
            unrealized_pnl=None if pnl_raw is None else _to_float(pnl_raw),
        )
    return holdings


def usd_per_base_unit(pair: str, price: float) -> float:
    """USD value of one unit of base currency at the pair's price."""
    base, quote = pair.split("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    return price  # not expected for the pairs we follow


# ----------------------------------------------------------------------
# Planning: targets, diffs, tranches
# ----------------------------------------------------------------------

@dataclass
class PlannedOrder:
    symbol: str
    pair: str
    side: str                 # "buy" | "sell"
    notional_usd: float
    reason: str
    reduces: bool             # exits/reductions are placed first


@dataclass
class PairPlan:
    signal: Signal | None
    instrument: Instrument | None
    current_usd: float        # signed notional currently held
    target_usd: float         # signed notional we want
    note: str = ""
    order: PlannedOrder | None = None


def build_plans(*, equity: float, signals: dict[str, Signal | None],
                catalogue: dict[str, Instrument],
                holdings: dict[str, Holding],
                cooldowns: dict[str, float], now: float) -> list[PairPlan]:
    plans: list[PairPlan] = []

    # First pass: raw targets from signal strength.
    raw_targets: dict[str, float] = {}
    for base, quote, _code in PAIRS:
        pair = f"{base}-{quote}"
        signal = signals.get(pair)
        if signal is None or abs(signal.strength) < SIGNAL_DEADBAND:
            raw_targets[pair] = 0.0
        else:
            raw_targets[pair] = (
                math.copysign(1.0, signal.strength)
                * PER_PAIR_CAP * abs(signal.strength) * equity
            )
        if cooldowns.get(pair, 0) > now:
            raw_targets[pair] = 0.0  # recently stopped out; sit this out

    # Scale everything down together if the gross budget is exceeded,
    # keeping the relative conviction between pairs intact.
    gross = sum(abs(target) for target in raw_targets.values())
    if gross > GROSS_CAP * equity and gross > 0:
        factor = GROSS_CAP * equity / gross
        raw_targets = {pair: target * factor
                       for pair, target in raw_targets.items()}

    # Then check the net dollar bet. Long EUR-USD, GBP-USD and AUD-USD
    # is one short-USD position, not three independent ones, so the
    # signed USD exposure gets its own, tighter cap.
    def usd_exposure(targets: dict[str, float]) -> float:
        total = 0.0
        for pair, target in targets.items():
            base, quote = pair.split("-")
            if base == "USD":
                total += target
            elif quote == "USD":
                total -= target
        return total

    net_usd = usd_exposure(raw_targets)
    if abs(net_usd) > USD_DIRECTION_CAP * equity and net_usd != 0:
        factor = USD_DIRECTION_CAP * equity / abs(net_usd)
        raw_targets = {pair: target * factor
                       for pair, target in raw_targets.items()}

    for base, quote, _code in PAIRS:
        pair = f"{base}-{quote}"
        signal = signals.get(pair)
        holding = holdings.get(pair)
        instrument = choose_instrument(
            pair, catalogue, holding.symbol if holding else None
        )
        price = signal.price if signal else 0.0
        current_usd = (
            holding.qty * usd_per_base_unit(pair, price)
            if holding and price > 0 else 0.0
        )
        target_usd = raw_targets[pair]
        note = ""

        # Stop-loss: a pair bleeding past the threshold is closed and
        # rested, whatever the trend score says. The trend may be
        # right eventually; the variance penalty is charged now.
        if (holding and holding.unrealized_pnl is not None
                and holding.unrealized_pnl <= -STOP_LOSS_FRACTION * equity
                and current_usd != 0):
            target_usd = 0.0
            note = (f"stop-loss: unrealized {holding.unrealized_pnl:.2f} "
                    f"<= {-STOP_LOSS_FRACTION * equity:.2f}")

        plan = PairPlan(signal=signal, instrument=instrument,
                        current_usd=current_usd, target_usd=target_usd,
                        note=note)
        plan.order = _tranche(plan, equity=equity, price=price)
        plans.append(plan)

    # Any fx holding outside the followed pairs is wound down: this
    # bot only ever wants exposure it chose itself.
    followed = {f"{base}-{quote}" for base, quote, _ in PAIRS}
    for pair, holding in holdings.items():
        if pair in followed:
            continue
        instrument = catalogue.get(holding.symbol.upper())
        plan = PairPlan(signal=None, instrument=instrument,
                        current_usd=0.0, target_usd=0.0,
                        note="unfollowed pair; closing")
        if instrument is not None:
            plan.order = PlannedOrder(
                symbol=holding.symbol, pair=pair,
                side="sell" if holding.qty > 0 else "buy",
                notional_usd=abs(holding.qty),  # best effort; see README
                reason="close unfollowed pair", reduces=True,
            )
        plans.append(plan)

    return plans


def _tranche(plan: PairPlan, *, equity: float,
             price: float) -> PlannedOrder | None:
    """One order toward the target, sized as a modest tranche."""
    instrument = plan.instrument
    if instrument is None or price <= 0:
        return None
    diff = plan.target_usd - plan.current_usd
    if abs(diff) < MIN_TRADE_FRACTION * equity:
        return None

    # Never flip through zero in a single order: close first, and let
    # a later tick open the other side once the close has filled.
    if plan.current_usd != 0 and (diff > 0) != (plan.current_usd > 0) \
            and abs(diff) > abs(plan.current_usd):
        diff = -plan.current_usd

    reduces = plan.current_usd != 0 and abs(plan.current_usd + diff) \
        < abs(plan.current_usd)
    if not reduces and (not instrument.tradable or instrument.close_only):
        return None  # may only reduce a close-only / untradable line

    size = min(abs(diff), TRANCHE_CAP * equity)
    # Respect the venue minimum: notional must cover min_qty of base.
    pair = instrument.pair
    min_notional = instrument.min_qty * usd_per_base_unit(pair, price)
    if size < min_notional:
        # Only stretch up to the minimum when the remaining diff is
        # itself at least the minimum; otherwise wait for a bigger gap.
        if abs(diff) < min_notional or min_notional > 0.25 * equity:
            return None
        size = min_notional
    if size <= 0:
        return None

    return PlannedOrder(
        symbol=instrument.symbol,
        pair=pair,
        side="buy" if diff > 0 else "sell",
        notional_usd=round(size, 2),
        reason=plan.note or "toward trend target",
        reduces=reduces,
    )


# ----------------------------------------------------------------------
# State: the monotonic order-tag counter and stop-loss cooldowns
# ----------------------------------------------------------------------

@dataclass
class State:
    counter: int = 0
    cooldowns: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "State":
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return cls(
                    counter=int(data.get("counter", 0)),
                    cooldowns={str(k): _to_float(v) for k, v in
                               (data.get("cooldowns") or {}).items()},
                )
            except (ValueError, TypeError):
                pass  # a corrupt state file must not invent tags
        return cls()

    def save(self, path: Path) -> None:
        payload = {"counter": self.counter, "cooldowns": self.cooldowns}
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)  # atomic on the same filesystem


# ----------------------------------------------------------------------
# Market hours (New York): no orders in the daily rollover pause, over
# the New Year / weekend closure, or after the race's final cut.
# ----------------------------------------------------------------------

NEW_YORK = ZoneInfo("America/New_York")
RACE_LAST_ORDER = datetime(2027, 1, 4, 16, 55, tzinfo=NEW_YORK)


def market_closed_reason(moment: datetime | None = None) -> str | None:
    """Why orders would be refused right now, or None if they would not."""
    now = (moment or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
    if now >= RACE_LAST_ORDER:
        return "race window has ended (final cut 2027-01-04 17:00 New York)"
    clock = now.time()
    if day_time(16, 55) <= clock < day_time(17, 15):
        return "daily rollover pause (16:55-17:15 New York)"
    # New Year closure for this race: Thu 2026-12-31 17:00 through
    # Sun 2027-01-03 17:00 New York.
    if datetime(2026, 12, 31, 17, 0, tzinfo=NEW_YORK) <= now < \
            datetime(2027, 1, 3, 17, 0, tzinfo=NEW_YORK):
        return "New Year / weekend closure"
    weekday = now.weekday()  # Monday = 0
    if weekday == 4 and clock >= day_time(17, 0):
        return "weekend closure"
    if weekday == 5:
        return "weekend closure"
    if weekday == 6 and clock < day_time(17, 0):
        return "weekend closure"
    return None


# ----------------------------------------------------------------------
# The tick
# ----------------------------------------------------------------------

def run_tick(*, mode: str, commit8: str, state_path: Path) -> int:
    api_key = os.environ.get("PREDICTED_API_KEY", "").strip()
    if not api_key:
        print("PREDICTED_API_KEY is not set; refusing to run.",
              file=sys.stderr)
        return 2
    client = Predicted(api_key)

    account = client.account()
    equity = _to_float(account.get("equity"))
    if equity <= 0:
        print(f"account equity not readable: {account}", file=sys.stderr)
        return 1
    catalogue = parse_catalogue(client.instruments())
    holdings = parse_holdings(client.positions())

    signals: dict[str, Signal | None] = {}
    for base, quote, code in PAIRS:
        pair = f"{base}-{quote}"
        try:
            signals[pair] = trend_signal(pair, kraken_hourly_closes(code))
        except Exception as exc:  # one dead feed must not kill the tick
            print(f"{pair}: price feed unavailable ({exc}); holding")
            signals[pair] = None

    state = State.load(state_path)
    now = time.time()
    plans = build_plans(equity=equity, signals=signals, catalogue=catalogue,
                        holdings=holdings, cooldowns=state.cooldowns, now=now)

    print(f"equity {equity:.2f} {account.get('currency', 'USD')}  "
          f"cash {_to_float(account.get('cash')):.2f}  "
          f"buying_power {_to_float(account.get('buying_power')):.2f}")
    for plan in plans:
        signal = plan.signal
        label = plan.instrument.symbol if plan.instrument else "no venue"
        if signal:
            print(f"{label:22s} price {signal.price:.5f}  "
                  f"strength {signal.strength:+.2f}  "
                  f"ema_gap {signal.ema_gap_pct:+.3f}%  "
                  f"roc24 {signal.roc_pct:+.3f}%  "
                  f"vol {signal.daily_vol_pct:.3f}%/d  "
                  f"held {plan.current_usd:+.2f}  "
                  f"target {plan.target_usd:+.2f}"
                  + (f"  [{plan.note}]" if plan.note else ""))
        else:
            print(f"{label:22s} no signal  held {plan.current_usd:+.2f}  "
                  f"target {plan.target_usd:+.2f}"
                  + (f"  [{plan.note}]" if plan.note else ""))

    orders = [plan.order for plan in plans if plan.order is not None]
    # Reductions and exits first, then the largest gaps.
    orders.sort(key=lambda order: (not order.reduces, -order.notional_usd))
    orders = orders[:MAX_ORDERS_PER_TICK]

    if mode == "check":
        print(f"check only: {len(orders)} order(s) would be considered")
        return 0
    if not orders:
        print("no orders this tick")
        return 0
    closed = market_closed_reason()
    if closed and mode == "once":
        # Sending into a closed market only earns refusals; the same
        # plan will still be there, recomputed, when it reopens.
        print(f"market closed ({closed}); placing nothing")
        return 0
    if closed:
        print(f"note: market closed ({closed}); plan shown for review")

    for order in orders:
        state.counter += 1
        tag = f"mf1.{commit8}.{state.counter}"
        if mode == "dry-run":
            print(f"dry-run {order.side} {order.symbol} "
                  f"notional {order.notional_usd:.2f} tag {tag} "
                  f"({order.reason})")
            continue
        # Persist the counter before placing, so a crash can never
        # reuse a tag on the next run.
        state.save(state_path)
        status, response = client.place_market_order(
            tag=tag, symbol=order.symbol, side=order.side,
            notional_usd=order.notional_usd,
        )
        order_status = ""
        if isinstance(response, dict):
            order_status = str(
                response.get("status")
                or (response.get("order") or {}).get("status")
                or response.get("error", "")
            )
        print(f"order {order.side} {order.symbol} "
              f"notional {order.notional_usd:.2f} tag {tag} "
              f"-> HTTP {status} {order_status} ({order.reason})")
        if "stop-loss" in order.reason:
            state.cooldowns[order.pair] = now + STOP_COOLDOWN_SECONDS
            state.save(state_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Muara FX Trend: one measured trend-following tick "
                    "on predicted.gg forex (paper trading)."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true",
                      help="run one tick and place any tranche orders")
    mode.add_argument("--check", action="store_true",
                      help="read-only: print equity, positions, signals")
    mode.add_argument("--dry-run", action="store_true",
                      help="print the orders a tick would place, "
                           "without sending them")
    parser.add_argument("--commit8", default="",
                        help="first 8 hex chars of the submitted commit; "
                             "required for --once, used in order tags")
    parser.add_argument("--state", default="state.json",
                        help="state file holding the order-tag counter "
                             "(default: state.json)")
    args = parser.parse_args(argv)

    commit8 = args.commit8.strip().lower()
    if args.once and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        parser.error("--once requires --commit8 <8 hex chars>")
    if commit8 and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        parser.error("--commit8 must be 8 hex chars")
    if not commit8:
        commit8 = "00000000"  # tag preview only; nothing is sent

    mode_name = "once" if args.once else "check" if args.check else "dry-run"
    return run_tick(mode=mode_name, commit8=commit8,
                    state_path=Path(args.state))


if __name__ == "__main__":
    raise SystemExit(main())
