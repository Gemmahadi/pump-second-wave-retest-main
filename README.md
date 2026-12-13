# Pump Second-Wave Retest

A Python paper-trading bot for the make.fun bounty
**Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid**
(`u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c`), speaking the
`agent-fun/replay/v2` protocol. No real funds move; the harness replays
six hours of pump.fun bonding-curve data against 10 SOL of paper capital,
at most 5 open positions, orders capped at 100 bps of a curve's real
quote reserves, 2-slot latency, ~125 bps curve fees plus a 105,000-lamport
tx fee per order.

## Strategy: Second-Wave Retest

The first wave of a fresh curve is mostly snipers and noise. This bot
waits for proof of a second wave:

- **Setup** — a mint rose at least **10% within 150 slots** (~60s), then
  **pulled back 4–10%** from that peak (shallower is no retest, deeper is
  a broken chart), and price now **reclaims half the pullback drop**.
- **Flow filter** — at least **4 distinct non-creator buyers** in the
  last **50 slots** (~20s), and no single wallet above **35%** of
  second-wave buy volume (when wallet data is present).
- **Size** — `min(0.20 SOL, 0.6% of real quote reserves,
  state.max_buy_lamports(mint), free cash)`, skipped below 0.02 SOL.
  One attempt per mint, ever.
- **Exits** — sell half at **+10% net** (approximated against cost
  including fees), the rest trails **−7% from the peak since entry**;
  close everything at **−6% net** or after **225 slots** (~90s) without
  a new peak. Slippage caps: 800 bps buy / 1000 bps sell.

## Guardrail quota

Entries that miss the guardrail (a ≥0.01 SOL round trip on ≥20 distinct
mints, max drawdown ≤50%) rank below every entry that meets it, and a
prize needs net PnL > 0. So if, after 15,000 slots elapsed, completed
round trips plus open positions are still short of 22, the bot takes
small **quota trades** (0.02–0.05 SOL) on active mints (≥10 trades,
≥2 SOL real reserves, price up over the last 75 slots) with tighter
exits (+6% / −5% / 300-slot max hold) until 22 round trips are secured.
The activity bar relaxes progressively if the shortfall persists
(≥6 trades / ≥1 SOL after 30,000 slots; ≥4 trades / ≥0.5 SOL and a
0.011 SOL floor after 42,000), and a rejected sell is retried on the
next batch rather than stranding the position.
Position and order caps are never exceeded.

## Determinism

No clock, no environment reads, no randomness. Event fields beyond the
reserves (`user`, `is_buy`, `sol_amount`, `creator`, `timestamp`) are read
defensively with `.get()`, so missing keys never crash the bot.

## Run

The grader runs it as:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

reading `hello` / `batch` / `done` JSON lines on stdin and writing one
reply line per batch on stdout. `vendor/makefun_bot.py` is the kit's
Python shim, copied byte-for-byte; all strategy logic is in `main.py`.

## License

MIT (see `LICENSE`).
