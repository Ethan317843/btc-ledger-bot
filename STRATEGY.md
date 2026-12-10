# Strategy

A slow, per-asset trend follower with a catastrophe drawdown guard,
built for a score of *final BTC × (1 − worst drawdown)*: keeping the
equity curve shallow matters as much as finishing high, so the bot
trades rarely, sizes moderately, and never chases short-horizon noise.

## How it decides

The bot trades ETH, SOL and RAY against BTC on 15-minute candles. For
each asset independently it watches the trailing **96-candle (24 h)
momentum** of the BTC-quoted close — the close now divided by the close
96 candles ago, minus one:

- **Enter** when that momentum turns positive (above 0): buy a target
  weight of **50% of total holdings** in that asset.
- **Exit** when it falls below **−0.5%**: sell the whole position
  (a 100% sell, which the ledger caps at what is held). The gap between
  the entry and exit bars is deliberate hysteresis: it keeps the bot
  from paying the 0.3% fill fee over and over on borderline signals.
- **Catastrophe guard:** the bot tracks its own equity against its
  running peak. If equity ever falls **6%** below that peak, it sells
  everything and stays in BTC for **48 steps (12 h)** before it may
  enter again. On the practice window this never came close to
  triggering (the strategy's worst drawdown there was 2.53%); it exists
  for a final window that crashes instead of trending.

One more rule, about eligibility rather than return: an entry needs
at least one filled trade to take a prize. If the window has offered
no trend worth following by step 240 — the strategy has not traded at
all — the bot buys the minimum 20% in whichever asset's momentum is
least weak, and the normal exit rule owns the position from there. In
a window that dead, a ~1.0 finish can still place; it should not be
thrown away for want of a single trade. The cost is bounded at about
the two fills' fees on 20% of holdings (~0.12%), and it is only ever
paid in a window where no real signal fired.

Position sizing is exact, not estimated: the bot keeps an integer
replica of the ledger — BTC balance, per-asset quantities, pending
orders, latest closes — using the same floor arithmetic as the replay.
A buy is only sent at a size the replay would accept; if a rotation's
sell has not filled yet and free BTC is short, the buy shrinks to what
is available, and if even the 20% minimum does not fit it waits for a
later candle. An order is recognised as filled only when the asset's
next candle closes exactly one step after the deciding candle, which
is also how the replay treats an asset that misses a step.

## Why these parameters

They were chosen as the middle of a plateau, not the peak of a fit.
On the practice window (288 steps, 2026-12-01 to 2026-12-04), varying
any one of them by ±25–50% keeps the score within a few percent of the
chosen point:

- Lookback 96 (neighbours 64–144 all land within ~0.03–0.05 of it;
  faster lookbacks of 8–32 whipsaw and pay far more in fees — the
  one-candle momentum baseline makes 440 trades and loses ~38%).
- Exit bar −0.5% (neighbours −0.25% to −2% all within ~0.02).
- Weight 50% (33–80% all within ~0.015; larger weights deepen the
  drawdown, smaller ones leave the trend under-used).

The practice window's best *causal* yardsticks are buy-and-hold of the
strongest single asset (score ≈ 1.069) and this bot (≈ 1.043 with a
2.53% worst drawdown and 10 trades). The much higher scores on the
practice leaderboard come from schedules optimised with hindsight on
the known practice data; the final window is future data, so this bot
is built to be robust rather than fitted — slow signals, hysteresis,
moderate size, and a drawdown guard, with no parameter that only works
on one particular path.

## Properties

- Pure function of the candles read so far: no randomness, no clock,
  no network, no files — two runs on the same data answer identically.
- Python 3 standard library only; answers each line immediately and
  exits at end of input; a line it cannot parse is answered with a
  hold, so it stays in lockstep whatever arrives.
