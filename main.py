"""Lucid Ticker — trend-following bot for stocks-race-24h-20261202-0400.

Own strategy (written for this competition): the dev window's signal lives on the
multi-hour scale (a +1.6% rally half followed by a -1.0% give-back half), while
1-minute noise dominates every faster filter — fast EMA exits whipsawed early
versions into fee bleed. So this bot trades only the slow drift: per asset the
trailing 120-bar (2h) return. It buys the top 2 assets whose 120-bar return
exceeds +0.4%, in three slices of a third of the target 30 bars apart, holds up
to 50% of equity each, exits as soon as the 120-bar return stops being
positive, and cuts any position down 1.5% from its cost at once. After any exit a symbol rests
60 bars before it may be re-entered, so choppy regimes cannot churn it. Between
entries it tops positions back up toward target weight every 30 bars (only when
the gap is at least $25, never dust). Long only, integer math, no clock, no
environment, no randomness: same bars, same replies, byte for byte.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
HIST = 360  # max closes kept per symbol
RET_WIN = 120  # trailing-return lookback in bars (tuned by sweep)
ENTER_BPS = 40  # enter when the trailing return tops +0.4% (sweep winner)
EXIT_BPS = 0  # exit as soon as the trailing return stops being positive (sweep winner)
SLICE_BARS = 30  # bars between entry slices
REBALANCE_EVERY = 30
MAX_WEIGHT_BPS = 5000
STOP_BPS = 150  # sell a position down 1.5% from its cost
MIN_TOPUP = 25_000_000  # 25 USDC
MAX_SLIP_BPS = 100
MIN_NOTIONAL = 1_000_000  # 1 USDC in micro-USDC


class Ticker:
    """Per-symbol close history (360 bars)."""

    def __init__(self):
        self.closes = []

    def push(self, close):
        self.closes.append(close)
        if len(self.closes) > HIST:
            self.closes.pop(0)

    def ready(self):
        return len(self.closes) >= RET_WIN

    def ret360(self):
        """Trailing RET_WIN-bar return in bps, or None before RET_WIN bars."""
        if not self.ready():
            return None
        return (self.closes[-1] - self.closes[-RET_WIN]) * 10000 // self.closes[-RET_WIN]


STATE = {s: Ticker() for s in SYMBOLS}
# seq at which each symbol's next entry slice becomes due (0 = none pending)
SLICE_DUE = {s: 0 for s in SYMBOLS}
# entry slices still to buy for a symbol (first slice sets this to 2)
SLICES_LEFT = {s: 0 for s in SYMBOLS}
# seq before which a symbol may not be re-entered after an exit (churn guard)
COOLDOWN_UNTIL = {s: 0 for s in SYMBOLS}
EXIT_COOLDOWN = 60


def on_batch(state, batch):
    for sym in SYMBOLS:
        close = state.close(sym)
        if close is not None:
            STATE[sym].push(close)
    if state.seq >= 1439:
        return []
    orders = []
    # 1) Stop-loss: any held position down 1.5% from its cost goes now.
    for sym in SYMBOLS:
        held = state.positions.get(sym)
        if held is None or held.qty <= 0:
            continue
        val = state.value(sym, held.qty)
        if val * 10000 < held.cost * (10000 - STOP_BPS):
            orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                           "max_slippage_bps": MAX_SLIP_BPS})
            SLICE_DUE[sym] = 0
            SLICES_LEFT[sym] = 0
            COOLDOWN_UNTIL[sym] = state.seq + EXIT_COOLDOWN
    # 2) Trend exit: 360-bar return below -0.2% sells the whole position.
    for sym in SYMBOLS:
        held = state.positions.get(sym)
        if held is None or held.qty <= 0:
            continue
        if any(o["symbol"] == sym and o["side"] == "sell" for o in orders):
            continue
        r = STATE[sym].ret360()
        if r is not None and r < EXIT_BPS:
            orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                           "max_slippage_bps": MAX_SLIP_BPS})
            SLICE_DUE[sym] = 0
            SLICES_LEFT[sym] = 0
            COOLDOWN_UNTIL[sym] = state.seq + EXIT_COOLDOWN
    # 3) Entries + maintenance, every 60 bars: hold the top 2 assets whose
    # 360-bar return tops +0.5%. First slice buys half the target weight; the
    # second slice, 60 bars later if the trend still holds, buys the rest.
    if state.seq % REBALANCE_EVERY == 0:
        ranked = []
        for sym in SYMBOLS:
            if state.seq < COOLDOWN_UNTIL[sym]:
                continue  # recently exited: do not chase the same symbol back in
            r = STATE[sym].ret360()
            if r is not None and r > ENTER_BPS:
                ranked.append((r, sym))
        ranked.sort(reverse=True)
        desired = {sym for _, sym in ranked[:2]}
        # Sell anything held that is no longer desired.
        for sym in SYMBOLS:
            held = state.positions.get(sym)
            if held is None or held.qty <= 0 or sym in desired:
                continue
            if any(o["symbol"] == sym and o["side"] == "sell" for o in orders):
                continue
            orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                           "max_slippage_bps": MAX_SLIP_BPS})
            SLICE_DUE[sym] = 0
            SLICES_LEFT[sym] = 0
            COOLDOWN_UNTIL[sym] = state.seq + EXIT_COOLDOWN
        # Buy desired assets toward target weight, sized against cash on hand
        # (sells in this reply never fund buys). Entries come in three slices
        # of a third of the target, 30 bars apart, so a trend is confirmed as
        # it is built; later slices only fire while the asset stays desired.
        cash_left = state.cash
        for _, sym in ranked[:2]:
            target = state.equity * MAX_WEIGHT_BPS // 10000
            held = state.positions.get(sym)
            held_val = state.value(sym, held.qty) if held is not None else 0
            if held is None or held.qty <= 0:
                # First slice: a third of the target; schedule two more.
                spend = target // 3
                if spend > cash_left:
                    spend = cash_left
                if spend > state.weight_room(sym):
                    spend = state.weight_room(sym)
                if spend < MIN_NOTIONAL:
                    continue
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": spend,
                               "max_slippage_bps": MAX_SLIP_BPS})
                cash_left -= spend
                SLICE_DUE[sym] = state.seq + SLICE_BARS
                SLICES_LEFT[sym] = 2
            else:
                # Further slices while due, else top up toward target weight.
                if SLICES_LEFT[sym] > 0 and SLICE_DUE[sym] and state.seq >= SLICE_DUE[sym]:
                    spend = target // 3
                    SLICES_LEFT[sym] -= 1
                    SLICE_DUE[sym] = state.seq + SLICE_BARS if SLICES_LEFT[sym] > 0 else 0
                else:
                    if SLICES_LEFT[sym] > 0:
                        continue  # slice not due yet: wait, do not top up early
                    spend = target - held_val
                    if spend < MIN_TOPUP:
                        continue
                if spend <= 0:
                    continue
                if spend > cash_left:
                    spend = cash_left
                if spend > state.weight_room(sym):
                    spend = state.weight_room(sym)
                if spend < MIN_NOTIONAL:
                    continue
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": spend,
                               "max_slippage_bps": MAX_SLIP_BPS})
                cash_left -= spend
    return orders


makefun_bars.run(on_batch)
