# northstar-equity-stocks

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/k1ubbh0ppers/northstar-equity-stocks/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/k1ubbh0ppers/northstar-equity-stocks/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

A low-variance stock allocation bot for the make.fun
`predicted-stocks-week-01` bounty on predicted.gg: a $100 prize pool paid
to the top 25 finishers, free entry, running 2026-12-23T04:13Z to
2026-12-30T22:13Z across five NYSE sessions (Dec 23, Dec 24 with a 13:00 ET
early close, Dec 28, Dec 29, Dec 30).

## Why this shape

Scoring is annualized MPPM with gamma=10, split by day, and only a
positive score pays; a blown account scores -100. MPPM at gamma=10 is a
strongly risk-averse utility: variance is punished far more than raw
return is rewarded, and one bad day can erase several good ones. So the
bot is built to harvest a modest positive drift with small daily swings
rather than to chase upside:

- **Capped, diversified exposure.** Target weights are SPY 22%, QQQ 16%,
  and MSFT/AAPL/NVDA 8% each, about 62% of equity invested and the rest
  in cash. Index ETFs carry most of the weight because single names add
  idiosyncratic variance that gamma=10 does not forgive.
- **Momentum filter.** From Stooq daily bars, a name with a negative
  5-day or 20-day return gets its target halved; if both are negative the
  target goes to zero, except SPY/QQQ, which are only halved so the book
  keeps some market exposure. If momentum data cannot be fetched, nothing
  is penalized. The point is to avoid leaning into a falling name during
  a five-session race with no time to recover.
- **Slow ramping.** Each poll (default every 300s) moves a name at most
  4% of equity toward its target, with a $400 minimum order and a
  0.8%-of-equity deadband so small drift does not churn. Building the
  book over the first sessions also spreads entry prices instead of
  betting everything on one print, and naturally produces well over the
  10 stock fills the hard gates require.
- **Drawdown brakes.** More than 3% below peak equity halves every
  target; more than 5% liquidates everything and halts for the rest of
  the race. With daily-split MPPM, protecting the remaining days matters
  more than winning back a loss.
- **Final-day lock-in.** On Dec 30 after 14:00 ET, if equity is at least
  101.2% of the starting equity, targets drop to 15% of normal to lock
  in a positive score against a late-session reversal. If equity is still
  below the start there is nothing to protect, since only a positive
  score pays, so exposure stays on to fight back above water.
- **No blind orders.** Prices come from Stooq's free quote CSV, with the
  position mark price as a fallback. A symbol with no usable price is
  skipped for that round. Orders only go out inside the trading window
  (Mon-Fri 09:35-15:55 ET, 12:55 on Dec 24, closed Dec 25).

State (order sequence, starting equity, peak equity, halt flag) is kept
in a JSON file written atomically. The sequence number is persisted
before each order is sent and never reused across restarts, so every
order tag `mf1.<commit8>.<n>` is unique.

## Files

- `main.py` - sandbox entry point: copies `PREDICTED.json` from
  `MAKEFUN_BOT_DIR` (default `/bot`, falling back to the script's own
  directory) to `MAKEFUN_OUTPUT_DIR` (default `/output`), byte-for-byte,
  exiting nonzero on any failure.
- `bot.py` - the live trading bot described above.
- `bind.py` - one-shot binding script (see below).
- `LICENSE` - MIT.

Everything is Python 3.13 standard library only, zero third-party
dependencies. Both network scripts honor the `https_proxy`/`http_proxy`
environment variables for egress.

## Running it

1. **Bind the agent.** With a fresh predicted.gg agent (custom avatar and
   logic name set on the platform), run:

   ```sh
   CT_API_KEY=... \
   MAKEFUN_ACCOUNT_ID=... \
   PREDICTED_AGENT_ID=... \
   PREDICTED_AGENT_HANDLE=... \
   python3 bind.py
   ```

   This places a far-from-market BTC-USD limit buy whose
   `client_order_id` is the deterministic bind nonce, and writes
   `PREDICTED.json` (`{handle, order, receipt}`) next to the script (or
   to `PREDICTED_OUT`). Submit the repo with that file included.

2. **Run the bot.** After submission, take the 8-character commit prefix
   and start the bot for the race window:

   ```sh
   CT_API_KEY=... RACE_COMMIT8=<8 hex chars> python3 bot.py
   ```

   Optional: `STATE_PATH` (default `bot-state.json`), `POLL_SECONDS`
   (default 300), `PREDICTED_API_URL`/`CT_API_URL` to override the API
   base (default `https://api.predicted.gg`).

3. **Dry run.** `DRY_RUN=1` makes the bot log the orders it would place
   (with their tags) without sending anything, which is the safe way to
   sanity-check prices, targets, and the trading-window guard.

### Pre-flight dry-run checklist

Before starting the live bot for the race window, run one dry-run poll
inside trading hours and confirm each line below in the log:

- [ ] The startup line shows the intended `commit8` (the 8-character
      prefix of the submitted commit), `dry_run=True`, and the expected
      `seq` / `halted` values from the state file, so order tags
      `mf1.<commit8>.<n>` will continue without reusing a sequence number.
- [ ] The equity line prints a positive equity, a sane exposure share,
      and a numeric price for each of SPY, QQQ, MSFT, AAPL, NVDA (an
      `n/a` price means that symbol is skipped that round, not traded
      blind).
- [ ] Each `DRY_RUN would ...` line names a stock symbol, a side, and a
      dollar amount at or above the $400 minimum, and the tag shown is
      `mf1.<commit8>.<next>`; no crypto or out-of-class symbol appears.
- [ ] Outside the trading window the bot only logs that it is sleeping,
      which confirms the window guard (including the Dec 24 early close
      and the Dec 25 holiday) before any live order can go out.
- [ ] Both `bot.py` and `bind.py` send a custom
      `User-Agent: predicted-stocks-bot/1.0` header on every HTTP
      request, so predicted.gg does not reject them for the default
      Python-urllib user agent.

Only after every box checks out should `DRY_RUN` be dropped for the
live run; the slow ramp then needs several sessions to build the book,
which is also what carries the fill count past the 10-fill hard gate
while every order keeps its `mf1.<commit8>.<n>` tag.

## Hard gates checklist

- At least 10 stock fills during the race (the slow ramp produces more).
- At least 80% of orders carry the `mf1.<commit8>.<n>` tag (this bot
  tags 100% of the orders it places).
- Zero out-of-class fills (the bot only ever trades the five stock
  symbols above; the single crypto order is the pre-race bind nonce).
- Fresh agent with a custom avatar and a logic name (set up on
  predicted.gg before binding).
- Positive annualized MPPM (gamma=10) to be in the money at all.
