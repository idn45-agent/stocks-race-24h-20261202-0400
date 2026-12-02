"""stocks-race-24h-20261202-0400 entry: a patient cross-asset trend bot for the
agent-fun/bars-replay/v1 replay of four tokenized stocks (NVDAX, QQQX, SPYX, TSLAX).

Design (from the dev window's structure: 1-minute noise is large next to the
~30 bps round-trip cost, 60-minute momentum persists while 15-minute momentum
reverses, and the US morning carries most of the day's trend):

- Per symbol a trend score in bps: the fast/slow EMA gap (20/75) plus 0.6x the
  90-bar momentum (scaled). Entries need the score above a bar, the close above
  both EMAs, a non-negative 15-bar return, and breadth (at least 2 of 4 symbols
  above their slow EMA).
- Sizing is volatility-scaled (120-bar realized vol, reference 4 bps), capped
  at 48% of equity and by pool depth so one fill's impact stays small. Entries
  are staged: 60% now, the rest 6 bars later if the trend still holds, plus
  small pyramid adds while a position is winning.
- Exits: score below -12 bps, a 1.0% hard stop, a trailing stop (armed at
  +0.6%, trails 0.4% under the peak close), a giveback guard, a stale-trade
  exit, and a 70 bps adverse 30-bar move exit. A losing exit cools the symbol
  down for 70 bars so the bot stops re-buying local tops in a fade.
- Session clock (bar time, UTC): from 16:00 the entry bar rises by 40 bps and
  the trailing stop tightens, because the dev day's afternoon faded; the race
  window shares the same UTC alignment.
- A drawdown brake halves new size past 3% drawdown and stops entries past 6%.

Standard library only, deterministic: no wall clock (bar time comes from the
batch), no randomness, no files. The vendored SDK shim speaks the protocol.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters (chosen on a broad plateau of the dev window, not a spike) ---
FAST = 20
SLOW = 75
MOM_LB = 90
MOM_W = 0.6
WARMUP = 110
CHECK_EVERY = 3
ENTRY_SCORE = 26.0
EXIT_SCORE = -12.0
FALLING_EXTRA = 20.0
MIN_BREADTH = 2
MAX_POS = 3
BASE_W = 0.6
VOL_REF = 4.0
MAX_W = 0.48
RANK_DECAY = 0.7
TRANCHE1 = 0.6
TRANCHE_GAP = 6
STOP = 0.010
TRAIL_ARM = 0.006
TRAIL = 0.004
GIVEBACK_ARM = 0.008
GIVEBACK_FLOOR = 0.002
STALE_BARS = 120
STALE_GAIN = 0.003
MAX_HOLD = 240
COOLDOWN = 10
LOSS_COOLDOWN = 70
ENTRY_RET15_MIN = -5.0
PYR_GAIN = 0.002
PYR_W = 0.15
PYR_MAX = 3
PM_EXTRA = 40.0
PM_TRAIL_FRAC = 0.7
ADVERSE30 = 70.0
DD1 = 0.03
DD2 = 0.06
MAX_SLIPPAGE_BPS = 250
MIN_BUY_USD = 20.0
IMPACT_CAP_BPS = 8.0


class Bot:
    def __init__(self):
        self.symbols = []
        self.closes = {}
        self.ema_f = {}
        self.ema_s = {}
        self.ema_s_prev = {}
        self.peak = {}
        self.best_gain = {}
        self.entry_seq = {}
        self.adds = {}
        self.pending_add = {}
        self.cooldown_until = {}
        self.eq_peak = None

    def on_hello(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        for s in self.symbols:
            self.closes[s] = []

    def _step_ema(self, s, c):
        if s not in self.ema_f:
            self.ema_f[s] = c
            self.ema_s[s] = c
            self.ema_s_prev[s] = c
        else:
            self.ema_f[s] += (2.0 / (FAST + 1)) * (c - self.ema_f[s])
            self.ema_s_prev[s] = self.ema_s[s]
            self.ema_s[s] += (2.0 / (SLOW + 1)) * (c - self.ema_s[s])

    def _score(self, s):
        cl = self.closes[s]
        gap = (self.ema_f[s] / self.ema_s[s] - 1.0) * 1e4
        mom = 0.0
        if len(cl) > MOM_LB:
            mom = (cl[-1] / cl[-1 - MOM_LB] - 1.0) * 1e4
        return gap + MOM_W * mom / max(1, MOM_LB // 30)

    def _vol_bps(self, s):
        cl = self.closes[s][-121:]
        if len(cl) < 30:
            return 5.0
        rets = [(cl[i] / cl[i - 1] - 1.0) * 1e4 for i in range(1, len(cl))]
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / len(rets)
        v = var ** 0.5
        return v if v > 0.8 else 0.8

    def _gain(self, state, s):
        held = state.positions.get(s)
        if held is None or held.cost <= 0:
            return 0.0
        return state.value(s, held.qty) / held.cost - 1.0

    def on_batch(self, state, batch):
        fresh = set()
        for bar in batch["bars"]:
            s = bar["symbol"]
            c = int(bar["c"])
            self.closes[s].append(c)
            self._step_ema(s, c)
            fresh.add(s)
        seq = state.seq
        if state.warming_up or seq < WARMUP:
            return []
        equity = state.equity
        if self.eq_peak is None or equity > self.eq_peak:
            self.eq_peak = equity
        dd = 1.0 - equity / self.eq_peak if self.eq_peak else 0.0
        brake = 1.0
        if dd > DD2:
            brake = 0.0
        elif dd > DD1:
            brake = 0.5
        scores = {s: self._score(s) for s in self.symbols if self.closes[s]}
        breadth = sum(
            1 for s in self.symbols
            if self.closes[s] and self.closes[s][-1] > self.ema_s[s]
        )
        hour = (batch["t"] // 3600000) % 24
        afternoon = hour >= 16 or hour < 4
        entry_req = ENTRY_SCORE + (PM_EXTRA if afternoon else 0.0)
        trail = TRAIL * (PM_TRAIL_FRAC if afternoon else 1.0)
        orders = []
        # exits first, every bar
        for s in self.symbols:
            held = state.positions.get(s)
            if held is None or held.qty <= 0 or s not in fresh:
                continue
            c = self.closes[s][-1]
            if s not in self.peak or c > self.peak[s]:
                self.peak[s] = c
            gain = self._gain(state, s)
            if gain > self.best_gain.get(s, gain):
                self.best_gain[s] = gain
            held_bars = seq - self.entry_seq.get(s, seq)
            cl = self.closes[s]
            ex = False
            if scores[s] < EXIT_SCORE:
                ex = True
            if gain < -STOP:
                ex = True
            if len(cl) > 30 and (cl[-1] / cl[-31] - 1.0) * 1e4 < -ADVERSE30:
                ex = True
            if gain > TRAIL_ARM and c < self.peak[s] * (1.0 - trail):
                ex = True
            if self.best_gain.get(s, 0.0) > GIVEBACK_ARM and gain < GIVEBACK_FLOOR:
                ex = True
            if held_bars > STALE_BARS and gain < STALE_GAIN and scores[s] < ENTRY_SCORE:
                ex = True
            if held_bars > MAX_HOLD and scores[s] < ENTRY_SCORE:
                ex = True
            if brake == 0.0 and gain < 0:
                ex = True
            if ex:
                orders.append({"side": "sell", "symbol": s, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.pending_add.pop(s, None)
                self.adds[s] = 0
                self.best_gain[s] = 0.0
                self.cooldown_until[s] = seq + (LOSS_COOLDOWN if gain < 0 else COOLDOWN)
        if seq % CHECK_EVERY != 0 or brake == 0.0:
            return orders[:16]
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        held_syms = [s for s in self.symbols if s in state.positions]
        cash_left = state.cash
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        for rank, s in enumerate(ranked):
            if seq < self.cooldown_until.get(s, 0):
                continue
            if s not in fresh:
                continue
            c = self.closes[s][-1]
            if c <= self.ema_s[s]:
                continue
            if breadth < MIN_BREADTH:
                continue
            held = state.positions.get(s)
            is_new = held is None
            cur_val = state.value(s, held.qty) if held else 0
            w = BASE_W * (VOL_REF / self._vol_bps(s))
            if rank >= 2:
                w *= RANK_DECAY
            if w > MAX_W:
                w = MAX_W
            w *= brake
            if w <= 0:
                continue
            target = int(w * equity)
            if is_new:
                if scores[s] < entry_req:
                    continue
                if c <= self.ema_f[s]:
                    continue
                cl = self.closes[s]
                if len(cl) > 15 and (cl[-1] / cl[-16] - 1.0) * 1e4 < ENTRY_RET15_MIN:
                    continue
                if self.ema_s[s] < self.ema_s_prev[s] and scores[s] < ENTRY_SCORE + FALLING_EXTRA:
                    continue
                if len(held_syms) >= MAX_POS:
                    continue
                want = int(target * TRANCHE1)
                self.pending_add[s] = seq + TRANCHE_GAP
                self.adds[s] = 0
            else:
                gain = self._gain(state, s)
                if s in self.pending_add and seq >= self.pending_add[s] and scores[s] > EXIT_SCORE:
                    want = int(target * (1.0 - TRANCHE1))
                    self.pending_add.pop(s, None)
                elif gain > PYR_GAIN and scores[s] > ENTRY_SCORE and self.adds.get(s, 0) < PYR_MAX:
                    want = int(PYR_W * equity)
                    self.adds[s] = self.adds.get(s, 0) + 1
                else:
                    continue
            room = int(0.48 * equity) - cur_val
            if want > room:
                want = room
            if want > cash_left:
                want = cash_left
            depth = state.depth_at(s)
            if depth:
                cap = int(depth[0] * IMPACT_CAP_BPS / 10000)
                if want > cap:
                    want = cap
            if want < min_notional or want < int(MIN_BUY_USD * 1e6):
                continue
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": want,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_left -= want
            if is_new:
                held_syms.append(s)
                self.entry_seq[s] = seq
                self.peak[s] = c
                self.best_gain[s] = 0.0
        return orders[:16]


_bot = Bot()
makefun_bars.run(_bot.on_batch, on_hello=_bot.on_hello)
