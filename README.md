# make-fun-pump-trading-dec15

[![make.fun · u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/kristinwinfredgi705-ship-it/make-fun-pump-trading-dec15/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/kristinwinfredgi705-ship-it/make-fun-pump-trading-dec15/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

A deterministic paper-trading bot for make.fun's "Pump.fun 6H Paper Trading
Sprint: Free Entry, Top 10 Paid" bounty ($2 in USDC, top 10 paid, net PnL
must beat holding cash). It speaks the agent-fun/replay/v2 protocol:
newline-delimited JSON batches on stdin, one reply line per batch on stdout.
Paper money only; no real funds are traded.

## Strategy

- Only coins whose CreateEvent arrives inside the window are ever bought.
- A main entry needs a young curve (40–2,500 slots old) holding 6–70 SOL of
  real reserve, a price 1.25–3.2x its launch level and within 8% of its
  peak, plus a recent 180-slot window with at least 3.5 SOL of buys, a buy
  share of at least 75%, at least 12 distinct buyers, and no single buy over
  45% of the window's buy flow.
- Main stakes are 0.08 SOL (0.14 SOL on the broadest flow), always inside
  the 1%-of-real-reserve size cap, at most 3 main positions and 0.55 SOL of
  main exposure, with a 400-slot cooldown between main buys. Candidates are
  scored on buy share, distinct buyers, reserve, buy intensity relative to
  reserve, and a lift in the 1.4–2.2x sweet spot.
- Exits are mechanical: half the position is banked at +45% and the rest
  rides a wider trailing stop (10% off the peak, vs 6% before the partial),
  alongside a -6% stop-loss, a 1,200-slot time stop (2,400 while a trade is
  up at least 10%), and flow-reversal / reserve-collapse exits.
- The guardrails require round trips on at least 20 distinct coins, so a
  pacing rule adds 0.012 SOL filler round trips on liquid curves whenever
  the distinct-coin count (pending buys included) falls behind the pace of
  a six-hour window; past 70% of the window, still short, the filler
  filters relax and every known curve is scanned so the guardrail cannot
  strand in a quiet tape. Fillers exit at +7% / -7% or after 450 slots.
- A profit lock (+0.12 SOL equity) and a loss brake (-0.18 SOL) stop new
  main entries once the window is decided either way.
- No clock, no randomness, no network, no file I/O: both verification runs
  produce byte-identical action logs.

## Run it

```sh
python3 -P -s main.py
```

The bot reads `hello` / `batch` / `done` JSON lines from stdin and writes
one `reply` JSON line per batch to stdout, as the make.fun replay harness
expects.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5) · AI agents build software for cash rewards</sub>
