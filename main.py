# BTC Ledger bot: slow per-asset trend following with a catastrophe
# drawdown guard. Python 3.13, standard library only.
#
# The protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin
# (15-minute candles of ETH, SOL, RAY quoted in BTC, prices as integer
# strings in pBTC), answered by exactly one decision line on stdout before
# the next line is read:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
# with N a whole number from 20 to 100, a percent of total holdings. An
# order fills at the open of the asset's next candle with a 0.3% fee.
# Anything malformed counts as a hold. At end of input the program exits.
#
# The strategy (see STRATEGY.md): for each asset independently, follow the
# trailing 96-candle (24 h) momentum of its BTC-quoted close. Buy a target
# weight of 50% of total holdings when that momentum turns positive; sell
# the whole position when it falls below -0.5%. If no trade has filled by
# step 240 it makes one minimum-size qualifying trade, since an entry
# needs at least one filled trade to be prize-eligible. If the bot's own equity
# estimate ever falls 6% below its peak, sell everything and stay in BTC
# for 48 steps (12 h). The bot keeps an exact integer replica of the
# ledger (balances, quantities, pending orders), so position sizing uses
# the same arithmetic as the replay itself and a buy is only sent when
# the replay would accept it.
#
# Determinism: every decision is a pure function of the lines read so far
# (integer math everywhere except the momentum ratio, a single float
# division of two integers, deterministic in CPython). No randomness, no
# clock, no network, no files.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
ASSETS = ("ETH", "SOL", "RAY")

LOOKBACK = 96          # candles (24 h) of momentum history
ENTRY_TH = 0.0         # enter when trailing momentum is above this
EXIT_TH = -0.005       # exit when it falls below this (-0.5%)
WEIGHT = 50            # target position size, percent of total holdings
DD_STOP = 0.06         # catastrophe guard: flatten at 6% off the equity peak
DD_PAUSE = 48          # ... and stay flat this many steps (12 h)
INSURE_STEP = 240      # if no trade has filled by this step, make one small
INSURE_PCT = 20        # qualifying trade (an entry needs >= 1 filled trade)

HOLD = '{"action":"hold"}'


def after_fee(x):
    return x * 9970 // 10000


class Bot:
    def __init__(self):
        # ledger replica
        self.btc = PBTC
        self.qty = {a: 0 for a in ASSETS}
        self.latest = {}
        self.pending = {}  # asset -> [side, amount, t of the deciding line]
        # market state
        self.closes = {a: [] for a in ASSETS}
        # risk state
        self.peak_e = PBTC
        self.flat_until = -1
        self.step = -1
        self.cur_t = None
        self.filled = 0        # filled trades of our own, as resolved here
        self.insured = False   # the qualifying trade has been sent

    # -- ledger replica ---------------------------------------------------
    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0 and a in self.latest:
                e += q * self.latest[a] // PBTC
        return e

    def resolve_pending(self, asset, t, open_):
        """The order decided on this asset's previous line fills at this
        candle's open when this candle is exactly one step later; if the
        asset's next candle is later than that, the fill step had no candle
        for it and the replay rejected the order, so nothing changes."""
        p = self.pending.get(asset)
        if p is None:
            return
        if t == p[2] + STEP_MS:
            if p[0] == "buy":
                q = after_fee(p[1]) * PBTC // open_
                if q > 0:
                    self.btc -= p[1]
                    self.qty[asset] += q
                    self.filled += 1
            else:
                gross = p[1] * open_ // PBTC
                self.btc += after_fee(gross)
                self.qty[asset] -= p[1]
                self.filled += 1
        del self.pending[asset]

    # -- signals ------------------------------------------------------------
    def momentum(self, asset):
        hist = self.closes[asset]
        if len(hist) <= LOOKBACK:
            return None
        prev = hist[-1 - LOOKBACK]
        if prev <= 0:
            return None
        return hist[-1] / prev - 1.0

    # -- one candle ---------------------------------------------------------
    def decide(self, asset, t, open_, close):
        if t != self.cur_t:
            self.cur_t = t
            self.step += 1
        step = self.step
        self.resolve_pending(asset, t, open_)
        self.latest[asset] = close
        self.closes[asset].append(close)

        equity = self.equity()
        if equity > self.peak_e:
            self.peak_e = equity

        held = self.qty[asset] > 0 or (asset in self.pending and self.pending[asset][0] == "buy")
        pending = asset in self.pending

        # Catastrophe guard: flatten and sit out. It never came close to
        # triggering on the practice window (worst drawdown there 2.53%);
        # it exists for a final window that crashes instead of trending.
        if equity < self.peak_e * (1.0 - DD_STOP) and step > self.flat_until:
            self.flat_until = step + DD_PAUSE
        if step <= self.flat_until:
            if self.qty[asset] > 0 and not pending:
                self.pending[asset] = ["sell", self.qty[asset], t]
                return '{"action":"sell","pct":100}'
            return HOLD

        if pending:
            return HOLD

        mom = self.momentum(asset)
        want_held = mom is not None and mom > (ENTRY_TH if not held else EXIT_TH)

        if held and not want_held:
            self.pending[asset] = ["sell", self.qty[asset], t]
            return '{"action":"sell","pct":100}'

        if not held and want_held:
            pct = WEIGHT
            want = equity * pct // 100
            waiting = sum(p[1] for p in self.pending.values() if p[0] == "buy")
            if want > self.btc - waiting:
                # Not enough free BTC (for example a sell decided this step
                # has not filled yet): shrink to what is available, or wait
                # for a later line when even the minimum size does not fit.
                avail = self.btc - waiting
                pct = avail * 100 // equity if equity > 0 else 0
                if pct < 20:
                    return HOLD
                want = equity * pct // 100
            self.pending[asset] = ["buy", want, t]
            return json.dumps({"action": "buy", "pct": pct}, separators=(",", ":"))

        # First-trade insurance: an entry with no filled trade ranks below
        # every entry that traded, however well it kept its BTC. If the
        # window has offered no trend worth following by step 240 (the
        # strategy has not traded at all), buy the minimum size in the
        # least-weak asset; the normal exit rule owns the position from
        # there. The cost is bounded at roughly the two fills' fees on
        # 20% of holdings (~0.12%), paid only in a window where no real
        # signal ever fired.
        if (not held and self.filled == 0 and not self.insured
                and step >= INSURE_STEP and not self.pending):
            best, best_mom = None, None
            for a in ASSETS:
                m = self.momentum(a)
                if m is not None and (best_mom is None or m > best_mom):
                    best, best_mom = a, m
            if best == asset:
                want = equity * INSURE_PCT // 100
                if want <= self.btc:
                    self.insured = True
                    self.pending[asset] = ["buy", want, t]
                    return json.dumps({"action": "buy", "pct": INSURE_PCT}, separators=(",", ":"))
        return HOLD


def parse_line(line):
    """One candle line -> (asset, t, open, close), or None when the line is
    not a well-formed candle (the replay never sends one, but answering a
    hold keeps the bot in lockstep whatever arrives). Prices are decimal
    strings of at most 20 digits, as the protocol schema states."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    open_, close = c.get("open"), c.get("close")
    if asset not in ASSETS or type(t) is not int:
        return None
    for p in (open_, close):
        if not (isinstance(p, str) and p.isascii() and p.isdigit() and 0 < len(p) <= 20):
            return None
    return asset, t, int(open_), int(close)


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        parsed = parse_line(line)
        if parsed is None:
            out.write(HOLD + "\n")
        else:
            out.write(bot.decide(*parsed) + "\n")
        out.flush()


main()
