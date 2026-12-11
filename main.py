# BTC Ledger bot: multi-regime robust per-asset trend follower with
# step-reconciled integer ledger replica, path-efficiency + medium-term
# momentum confirmation, trailing stop, two-stage drawdown guard, and
# retryable quick-exit eligibility insurance.
# Python 3.13, standard library only.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin
# (15-minute candles of ETH, SOL, RAY quoted in BTC, prices as integer
# strings in pBTC), answered immediately by one JSON decision line on stdout:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
# with integer N in 20..100 (% of total holdings). Orders fill at the asset's
# next candle open with a 0.3% fee. At EOF the program exits 0.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
ASSETS = ("ETH", "SOL", "RAY")

LOOKBACK = 96          # primary trend horizon: 96 candles (24 h)
MIN_WARMUP = 48        # earliest adaptive warmup entry: 48 candles (12 h)
WARMUP_TH = 0.018      # required return during warmup (steps 48..95): +1.8%
ENTRY_TH = 0.003       # required 24 h return after warmup: +0.3% (1-way fee)
EXIT_TH = -0.005       # 24 h momentum exit threshold: -0.5%
ER_TH = 0.08           # minimum Kaufman Efficiency Ratio (net / path move)
FAST_LB = 32           # medium-term confirmation horizon: 32 candles (8 h)
FAST_TH = 0.002        # required 8 h return to confirm active trend: +0.2%
WEIGHT = 33            # equal 1/3 target allocation per asset (33% x 3 = 99%)
TRAIL_STOP = 0.038     # per-asset trailing stop off peak close held: 3.8%
TRAIL_CD = 24          # per-asset cooldown after trailing stop: 24 steps (6 h)
DD_SOFT = 0.045        # stage-1 portfolio DD guard: flatten & pause at 4.5% DD
DD_HARD = 0.060        # stage-2 hard global DD cap: stay flat at 6.0% DD
DD_PAUSE = 32          # stage-1 pause duration: 32 steps (8 h)
INSURE_STEP = 240      # if 0 filled trades by step 240, place retryable 20% trade
INSURE_PCT = 20        # minimum valid trade size for prize eligibility

HOLD = '{"action":"hold"}'


def after_fee(x):
    return x * 9970 // 10000


class Bot:
    def __init__(
        self,
        lookback=LOOKBACK,
        min_warmup=MIN_WARMUP,
        warmup_th=WARMUP_TH,
        fast_lb=FAST_LB,
        fast_th=FAST_TH,
        er_th=ER_TH,
        entry_th=ENTRY_TH,
        exit_th=EXIT_TH,
        trail_stop=TRAIL_STOP,
        trail_cd=TRAIL_CD,
        weight=WEIGHT,
        dd_soft=DD_SOFT,
        dd_hard=DD_HARD,
        dd_pause=DD_PAUSE,
        insure_step=INSURE_STEP,
    ):
        self.lookback = int(lookback)
        self.min_warmup = int(min_warmup)
        self.warmup_th = warmup_th
        self.fast_lb = int(fast_lb)
        self.fast_th = fast_th
        self.er_th = er_th
        self.entry_th = entry_th
        self.exit_th = exit_th
        self.trail_stop = trail_stop
        self.trail_cd = int(trail_cd)
        self.weight = int(weight)
        self.dd_soft = dd_soft
        self.dd_hard = dd_hard
        self.dd_pause = int(dd_pause)
        self.insure_step = int(insure_step)

        # Confirmed ledger replica as of end of last completed step
        self.btc = PBTC
        self.qty = {a: 0 for a in ASSETS}
        self.latest = {}
        self.pending = []       # list of (asset, side, amount) from pending_t
        self.pending_t = None
        self.filled = 0

        # Current step buffer
        self.cur_t = None
        self.step = -1
        self.step_candles = []   # (asset, open, close)
        self.step_decisions = [] # ("hold", 0) | ("buy", pct) | ("sell", pct)

        # Market & risk state
        self.closes = {a: [] for a in ASSETS}
        self.pos_peak = {a: 0 for a in ASSETS}
        self.is_insure_pos = {a: False for a in ASSETS}
        self.cooldown_until = {a: -1 for a in ASSETS}
        self.global_peak = PBTC
        self.soft_used = False
        self.hard_locked = False
        self.flat_until = -1

    # -- exact step-reconciled ledger replica -------------------------------
    def _finish_prev_step(self):
        """Reconcile the completed step using exact replay integer rules."""
        if self.cur_t is None:
            return
        if self.pending and self.pending_t is not None and self.cur_t == self.pending_t + STEP_MS:
            opens = {a: o for a, o, _ in self.step_candles}
            for p_a, p_side, p_amt in self.pending:
                o = opens.get(p_a)
                if o is None:
                    continue
                if p_side == "buy":
                    q = after_fee(p_amt) * PBTC // o
                    if q > 0:
                        self.btc -= p_amt
                        self.qty[p_a] += q
                        self.filled += 1
                else:
                    gross = p_amt * o // PBTC
                    self.btc += after_fee(gross)
                    self.qty[p_a] -= p_amt
                    self.filled += 1
        self.pending = []
        self.pending_t = None

        new_pending = []
        for (a, _o, c), (act, pct) in zip(self.step_candles, self.step_decisions):
            self.latest[a] = c
            if act == "hold":
                continue
            eq = self.btc
            for x in ASSETS:
                if self.qty[x] > 0:
                    eq += self.qty[x] * self.latest[x] // PBTC
            want = eq * pct // 100
            if act == "buy":
                waiting = sum(amt for _, s, amt in new_pending if s == "buy")
                if want <= self.btc - waiting:
                    new_pending.append((a, "buy", want))
            elif act == "sell":
                selling = sum(amt for x, s, amt in new_pending if s == "sell" and x == a)
                left = self.qty[a] - selling
                if left > 0:
                    q = want * PBTC // c
                    if q > 0:
                        new_pending.append((a, "sell", min(q, left)))
        self.pending = new_pending
        self.pending_t = self.cur_t
        self.step_candles = []
        self.step_decisions = []

    def _midstep_view(self):
        """Conservative mid-step cash and equity accounting before later lines
        of the current step have revealed their opens."""
        btc = self.btc
        qty = dict(self.qty)
        latest = dict(self.latest)
        unresolved_buy = 0

        seen_opens = {a: o for a, o, _ in self.step_candles}
        if self.pending and self.pending_t is not None and self.cur_t == self.pending_t + STEP_MS:
            for p_a, p_side, p_amt in self.pending:
                if p_a in seen_opens:
                    o = seen_opens[p_a]
                    if p_side == "buy":
                        q = after_fee(p_amt) * PBTC // o
                        if q > 0:
                            btc -= p_amt
                            qty[p_a] += q
                    else:
                        gross = p_amt * o // PBTC
                        btc += after_fee(gross)
                        qty[p_a] -= p_amt
                else:
                    if p_side == "buy":
                        btc -= p_amt
                        unresolved_buy += p_amt

        gap_pad = unresolved_buy * 6 // 100
        cur_waiting_buy = 0
        cur_pending = {}
        for idx, (a, _o, c) in enumerate(self.step_candles):
            latest[a] = c
            if idx < len(self.step_decisions):
                act, pct = self.step_decisions[idx]
                if act == "buy":
                    e_at_idx = btc + unresolved_buy
                    for x in ASSETS:
                        if qty[x] > 0 and x in latest:
                            e_at_idx += qty[x] * latest[x] // PBTC
                    cur_waiting_buy += (e_at_idx + gap_pad) * pct // 100
                    cur_pending[a] = "buy"
                elif act == "sell":
                    cur_pending[a] = "sell"

        eq = btc + unresolved_buy
        for x in ASSETS:
            if qty[x] > 0 and x in latest:
                eq += qty[x] * latest[x] // PBTC

        return btc, qty, latest, eq, unresolved_buy, gap_pad, cur_waiting_buy, cur_pending

    # -- signals ------------------------------------------------------------
    def _mom_and_er(self, asset):
        hist = self.closes[asset]
        n = len(hist)
        if n > self.lookback:
            eff = self.lookback
            full_warm = True
        elif self.min_warmup < self.lookback and n > self.min_warmup:
            eff = n - 1
            full_warm = False
        else:
            return None, 0.0, False
        prev = hist[-1 - eff]
        if prev <= 0:
            return None, 0.0, full_warm
        mom = hist[-1] / prev - 1.0
        if self.er_th > 0.0:
            path = 0
            start = n - 1 - eff
            for i in range(start + 1, n):
                d = hist[i] - hist[i - 1]
                path += d if d >= 0 else -d
            er = (hist[-1] - prev) / path if path > 0 else 0.0
        else:
            er = 1.0
        return mom, er, full_warm

    def _fast_mom(self, asset):
        hist = self.closes[asset]
        if len(hist) <= self.fast_lb:
            return None
        prev = hist[-1 - self.fast_lb]
        return (hist[-1] / prev - 1.0) if prev > 0 else None

    def _want_enter(self, asset):
        if self.step <= self.cooldown_until[asset]:
            return False
        mom, er, full_warm = self._mom_and_er(asset)
        if mom is None:
            return False
        th = self.entry_th if full_warm else self.warmup_th
        if mom <= th:
            return False
        if self.er_th > 0.0 and er < self.er_th:
            return False
        if self.fast_lb > 0:
            fm = self._fast_mom(asset)
            if fm is None or fm <= self.fast_th:
                return False
        return True

    def _check_exit(self, asset, close):
        if self.is_insure_pos[asset]:
            if not self._want_enter(asset):
                return True, False
            self.is_insure_pos[asset] = False
        if self.trail_stop > 0.0 and self.pos_peak[asset] > 0:
            if close < self.pos_peak[asset] * (1.0 - self.trail_stop):
                return True, True
        mom, _er, _fw = self._mom_and_er(asset)
        if mom is not None and mom < self.exit_th:
            return True, False
        return False, False

    # -- one candle ---------------------------------------------------------
    def decide(self, asset, t, open_, close):
        if self.cur_t is not None and t < self.cur_t:
            return HOLD
        if t != self.cur_t:
            self._finish_prev_step()
            self.cur_t = t
            self.step += 1
        elif any(a == asset for a, _, _ in self.step_candles):
            return HOLD

        step = self.step
        self.step_candles.append((asset, open_, close))
        self.closes[asset].append(close)

        btc, qty, _latest, equity, unresolved_buy, gap_pad, cur_waiting_buy, cur_pending = self._midstep_view()

        held = qty[asset] > 0
        if held:
            if close > self.pos_peak[asset]:
                self.pos_peak[asset] = close
        else:
            self.pos_peak[asset] = 0
            self.is_insure_pos[asset] = False

        if equity > self.global_peak:
            self.global_peak = equity
            self.soft_used = False
            self.hard_locked = False

        # Two-stage drawdown guard:
        # 1) Soft trigger at 4.5% DD pauses 32 steps (8 h), allowing V-recovery participation.
        # 2) Hard trigger at 6.0% DD locks flat until a new equity high, capping compounded DD.
        if self.dd_hard > 0.0 and equity < self.global_peak * (1.0 - self.dd_hard):
            self.hard_locked = True
        elif (self.dd_soft > 0.0 and not self.soft_used
              and equity < self.global_peak * (1.0 - self.dd_soft) and step > self.flat_until):
            self.soft_used = True
            self.flat_until = step + self.dd_pause

        if self.hard_locked or step <= self.flat_until:
            if held:
                self.step_decisions.append(("sell", 100))
                return '{"action":"sell","pct":100}'
            self.step_decisions.append(("hold", 0))
            return HOLD

        if held:
            do_exit, via_trail = self._check_exit(asset, close)
            if do_exit:
                if via_trail and self.trail_cd > 0:
                    self.cooldown_until[asset] = step + self.trail_cd
                self.step_decisions.append(("sell", 100))
                return '{"action":"sell","pct":100}'

        if not held and self._want_enter(asset):
            avail = btc - cur_waiting_buy
            max_eq = equity + gap_pad
            pct = self.weight
            if max_eq * pct // 100 > avail:
                pct = avail * 100 // max_eq if max_eq > 0 else 0
            if pct >= 20:
                self.pos_peak[asset] = close
                self.step_decisions.append(("buy", pct))
                return json.dumps({"action": "buy", "pct": pct}, separators=(",", ":"))

        # Retryable quick-exit first-trade insurance: guarantees >= 1 filled trade
        # even when missing candles occur on the intended fill step, then exits
        # promptly on the next candle unless a real trend signal is active.
        has_any_pending_buy = (unresolved_buy > 0) or ("buy" in cur_pending.values())
        any_held = any(qty[a] > 0 for a in ASSETS)
        if (not held and not any_held and self.filled == 0 and not has_any_pending_buy
                and step >= self.insure_step):
            best, best_mom = None, None
            for a in ASSETS:
                m, _, _ = self._mom_and_er(a)
                if m is not None and (best_mom is None or m > best_mom):
                    best, best_mom = a, m
            if best == asset or best is None or step >= self.insure_step + 2:
                avail = btc - cur_waiting_buy
                max_eq = equity + gap_pad
                if max_eq * INSURE_PCT // 100 <= avail:
                    self.is_insure_pos[asset] = True
                    self.pos_peak[asset] = close
                    self.step_decisions.append(("buy", INSURE_PCT))
                    return json.dumps({"action": "buy", "pct": INSURE_PCT}, separators=(",", ":"))

        self.step_decisions.append(("hold", 0))
        return HOLD


def parse_line(line):
    """Parse one protocol candle line -> (asset, t, open, close) or None."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    open_, close = c.get("open"), c.get("close")
    if asset not in ASSETS or type(t) is not int or t < 0:
        return None
    for p in (open_, close):
        if not (isinstance(p, str) and p.isascii() and p.isdigit() and 0 < len(p) <= 20):
            return None
    oo, cc = int(open_), int(close)
    if oo <= 0 or cc <= 0:
        return None
    return asset, t, oo, cc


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
