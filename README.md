# Muara FX Trend

[![make.fun bounty](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![make.fun rank](https://make.fun/badge/predicted-forex-week-01/Buruhcrypto777/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![make.fun reward](https://make.fun/badge/predicted-forex-week-01/Buruhcrypto777/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01)

A quiet trend follower for the predicted.gg forex race week
(28–31 December 2026 and 4 January 2027). Paper trading only: no real
money, no deposits, no fees — just a strategy trying to finish the
week a little ahead of cash without ever swinging hard.

Joining make.fun yourself? Start here: https://make.fun/r/1dmvtzwc

## Why quiet

The race is scored with MPPM at gamma = 10, which taxes variance
heavily: a wild week that ends slightly up can score worse than a calm
week that ends slightly up, and one liquidation drops the entry to
the floor. So this bot is built backwards from that fact. Leverage
stays low, positions stay small, and doing nothing is always an
acceptable answer when no pair is trending.

## What it trades

Five USD majors — EUR-USD, GBP-USD, AUD-USD, USD-CAD and USD-CHF —
on whichever venue the live predicted.gg catalogue offers them
(KRAKEN preferred, MASSIVE_FX as fallback, and only lines the
catalogue marks tradable and not close-only). Crosses without a
direct public price feed (EUR-GBP, EUR-JPY, USD-JPY, USD-MXN) are
skipped on purpose: five liquid pairs are diversification enough for
one week, and every price the bot acts on is a price it can see.
predicted.gg publishes no quotes, so hourly candles come from
Kraken's public API.

## The signal

For each pair, from completed hourly candles:

- an EMA(12) / EMA(36) gap, and
- the 24-hour rate of change,

each divided by the pair's own recent daily volatility before being
squashed through `tanh` and blended 60/40 into a strength between
-1 and +1. Volatility-normalising matters: a 0.3% drift in a sleepy
pair is information, while the same drift in a jumpy pair is weather.
Below |strength| 0.18 the pair is treated as trendless and its target
is flat — no position is opened on a weak signal, and an existing one
is wound down.

## Sizing and risk caps

- Target per pair: up to **12% of equity**, scaled by signal strength.
- Gross target across all pairs: at most **40% of equity**.
- Net bet on one side of the dollar: at most **32% of equity**,
  because long EUR, GBP and AUD against the dollar is one trade
  wearing three coats, not three independent trades.
- One order moves at most **1.5% of equity**. Market orders fill only
  up to the size near the best price and cancel the rest, so a
  position is assembled in tranches over several ticks; small orders
  also keep spread cost and market impact boring.
- A pair whose unrealised loss passes **1.5% of equity** is closed
  and rested for 12 hours, whatever the signal says.
- A position never flips through zero in a single order: close first,
  reopen on a later tick if the new trend still holds.
- Diffs under 0.4% of equity are ignored, so the bot does not churn
  spread and financing costs chasing rounding errors.
- No orders during the 16:55–17:15 New York rollover pause, the New
  Year / weekend closure, or after the final cut on 4 January.

Every tick starts from the positions the venue actually reports and
orders only the difference to target, so a partially filled tranche
or a refused order simply shows up as a slightly larger diff next
tick. Read requests retry a few times on transient failures; order
placement is sent exactly once and never retried, because a repeated
order is worse than a missed one.

Each race order carries `client_order_id` of the form
`mf1.<commit8>.<n>`, with `n` from a monotonic counter kept in the
state file and persisted before the order is sent, so a crash can
never reuse a tag.

## Running it

Pure Python 3 standard library; nothing to install. The API key is
read from the environment and never printed or stored.

```sh
# Read-only: equity, positions and current signals. Places nothing.
PREDICTED_API_KEY=... python3 python/bot.py --check

# Show the orders a tick would place, without sending them.
PREDICTED_API_KEY=... python3 python/bot.py --dry-run --commit8 <8hex>

# One live tick: recompute targets and place tranche orders.
PREDICTED_API_KEY=... python3 python/bot.py --once \
    --commit8 <8hex> --state state.json
```

Run `--once` on a schedule (for example every 30–60 minutes during
market hours); each run is a single self-contained tick. The
`--commit8` value is the first eight hex characters of the submitted
commit, used in the order tags.

`main.py` at the repository root is the offline sandbox entrypoint:
it copies `PREDICTED.json` (the bind receipt) to the output directory
byte for byte, after checking it parses and fits the size cap. It
does no trading and no network access.

## Honest expectations

Trend following on hourly forex over five days is close to a coin
flip with a slight tailwind when a real move shows up. The edge this
entry is actually betting on is variance control: stay small, stay
diversified, never get liquidated, and let a genuine trend — if the
week offers one — pay for the quiet days. Beating cash at all is the
first goal; the leaderboard can look after itself.

## License

MIT — see [LICENSE](LICENSE).
