# BTC Ledger bot — multi-regime robust trend follower (v2)

Trades ETH/SOL/RAY against BTC on 15-minute candles, starting from 1 BTC,
0.3% fee per trade, minimum 20% position per order, fills at next candle
open. Score = final BTC x (1 - max drawdown).

## Design
- Per-asset trend following with 24h momentum, 8h confirmation, and a
  Kaufman efficiency-ratio path-quality filter; entry bar clears the
  round-trip fee.
- Equal 33% weight across the three assets.
- Per-asset trailing stop (3.8%) with post-stop cooldown.
- Two-stage drawdown guard: one-time soft pause at 4.5% drawdown, hard
  global cap at 6.0%.
- Step-reconciled integer ledger replica of the scoring engine, so order
  sizing never desyncs from engine state across assets.
- Retryable eligibility insurance near the end of the window, exited on
  the next candle once filled, so missing candles cannot zero the entry.
- Adaptive early warmup gated by a strict move + efficiency + confirmation.

## Validation
Exact local replica of the official scorer. Practice window (Dec 1-4):
score 1.0338, final 1.0544 BTC, max drawdown 1.96%, 7 trades.
Across 16 empirical/synthetic 72h regime suites: mean effective score
1.0063, worst case 0.9081, worst drawdown 5.50%, zero ineligible runs
and zero bad order rejections.
