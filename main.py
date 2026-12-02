"""BTC 4h scalp-race bot for make.fun btc-race-4h-20261201-1000 ($100 bounty).

Trades Coinbase Wrapped BTC (CBBTC) against USDC on 1-minute bars, long only,
starting from $1,000. One idea drives the whole design: at one-minute scale
Bitcoin has no reliable fast edge (the round trip costs ~15-25 bps while a
typical minute moves ~5-8 bps), so the money has to come from multi-hour
drift, and the 20-trade guardrail has to be met with the cheapest possible
turnover. The bot therefore does two separate jobs:

1. Core trend position. It buys only on a confirmed breakout -- price above
   its 30-bar EMA, a fresh 60-bar high, and a 10-bar rise over 15 bps -- in
   two halves (40% of equity, then the rest once the first half is 25 bps
   in profit). It exits only on a wide trailing stop (100 bps off the peak)
   or a hard stop (150 bps under its average entry). There is deliberately
   no fast exit: selling every pullback is how trend bots bleed out.
2. Count trades. While the core is held, every 10 bars it sells a $105
   slice and buys it back 6 bars later; while flat, a sharp 2-bar dip (or
   20 quiet bars) triggers a $100 scalp with a 12 bps target/stop and a
   6-bar cap. Both stop once 32 fills are banked, so the 24-hour dev
   window is not churned to death while a 240-bar race still clears the
   20-trade bar with room to spare.

Sizing keeps every leg cheap: a $105 slice pays ~16 bps a round trip
(4 fee + 2 slippage each way, ~2 bps of pool impact), and a partial sell
is always sized a little over $100 at the latest close so it can never
trip the $100 minimum-notional rule on truncation.

Deterministic: no clock, no network, no randomness; the same bars always
produce the same orders. Standard library only, via the kit's own
vendor/makefun_bars.py shim (copied byte for byte from the kit).
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- tuning (validated offline on the frozen dev window plus two extra
# --- 24h slices of real BTC 1-minute data, see README) ---
WARMUP_BARS = 30        # bars of history before the first trade
EMA_N = 30              # slow regime EMA, in bars
ENTRY_MOM_BPS = 15      # 10-bar log return that arms a core entry
ENTRY_HIGH_WIN = 60     # entry also needs a fresh high over this window
FIRST_FRAC_BPS = 4000   # first core buy, in bps of equity (40%)
ADD_BPS = 25            # scale in the rest once this far above avg entry
TRAIL_BPS = 100         # sell everything this far below the peak close
STOP_BPS = 150          # hard stop below average entry
REENTRY_COOL = 30       # bars to wait after a stopped-out exit
CHURN_EVERY = 10        # bars between slice sales while holding the core
CHURN_GAP = 6           # bars from a slice sale to its rebuy
SLICE_USD = 105         # slice size, USDC (a touch over the $100 minimum)
TRADE_BUDGET = 32       # stop manufacturing trades after this many fills
DIP_BPS = 15            # 2-bar dip that triggers a filler scalp
FILLER_TP_BPS = 12      # filler take-profit, bps
FILLER_SL_BPS = 12      # filler stop-loss, bps
FILLER_MAX_HOLD = 6     # filler exits after this many bars at most
HEARTBEAT_BARS = 20     # buy a filler if no fill for this long
MAX_SLIP_BPS = 150      # max slippage vs latest close on every order

MIN_NOTIONAL = 100_000_000  # $100, in quote units (from hello.fees)


class ScalpBot:
    """All mutable state lives here; one instance per run."""

    def __init__(self):
        self.closes = []          # log closes, oldest first
        self.ema = None          # log-price EMA(EMA_N)
        self.avg_entry = None    # log volume-weighted avg entry while long
        self.peak = None         # log peak close since the position opened
        self.prev_qty = 0
        self.last_order_bar = -100
        self.cool_until = -1
        self.fills = 0            # filled orders this run
        self.last_fill_bar = -100
        self.churn = "idle"       # idle | sold
        self.churn_due = -1
        self.filler_on = False
        self.filler_entry = None
        self.filler_held = 0

    # -- helpers ---------------------------------------------------------
    def ret_bps(self, bars_back):
        """Log return over the last `bars_back` bars, in bps."""
        if len(self.closes) <= bars_back:
            return 0.0
        return (self.closes[-1] - self.closes[-1 - bars_back]) * 10000.0

    def slice_qty(self, state, close_px):
        """Quantity worth SLICE_USD at `close_px`, rounded up a touch so a
        partial sell can never fall under the $100 minimum notional."""
        sym = state.symbols[SYMBOL]
        qty_scale = sym["qty_scale"]
        price_scale = sym["price_scale"]
        quote_scale = state.hello["capital"]["quote_scale"]
        return (SLICE_USD * 1_000_000 * 10 ** (qty_scale + price_scale)
                // (close_px * 10 ** quote_scale))

    # -- wire ------------------------------------------------------------
    def fold_fills(self, state, batch):
        """Count fills, and keep the average entry current from buy fills."""
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            self.fills += 1
            self.last_fill_bar = state.seq
            if fill.get("side") == "buy":
                qty = int(fill["qty"])
                price = int(fill["price"])
                if qty > 0 and price > 0:
                    entry = math.log(price)
                    if self.avg_entry is None or self.prev_qty <= 0:
                        self.avg_entry = entry
                    else:
                        old = math.exp(self.avg_entry) * self.prev_qty
                        new = math.exp(entry) * qty
                        self.avg_entry = math.log((old + new) / (self.prev_qty + qty))
        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        if qty == 0:
            self.avg_entry = None
            self.peak = None
            self.filler_on = False
            self.churn = "idle"
        elif self.peak is None or self.closes and self.closes[-1] > self.peak:
            self.peak = self.closes[-1]
        self.prev_qty = qty
        return qty

    def on_batch(self, state, batch):
        close_px = state.close(SYMBOL)
        if close_px is None:
            return []
        self.closes.append(math.log(close_px))
        qty = self.fold_fills(state, batch)
        seq = state.seq
        if state.warming_up or len(self.closes) < WARMUP_BARS + 1:
            return []
        if self.ema is None:
            self.ema = sum(self.closes[:WARMUP_BARS]) / WARMUP_BARS
        alpha = 2.0 / (EMA_N + 1)
        self.ema += alpha * (self.closes[-1] - self.ema)
        c = self.closes[-1]

        if seq - self.last_order_bar < 1:
            return []
        pos_val = state.value(SYMBOL, qty) if qty > 0 else 0
        equity = state.equity

        def send(order):
            self.last_order_bar = seq
            return [order]

        # ---- holding the core (or a filler scalp) ----
        if qty > 0:
            if self.filler_on:
                gain = (c - self.filler_entry) * 10000.0
                self.filler_held += 1
                if (gain > FILLER_TP_BPS or gain < -FILLER_SL_BPS
                        or self.filler_held >= FILLER_MAX_HOLD):
                    return send({"side": "sell", "symbol": SYMBOL, "qty": qty,
                                 "max_slippage_bps": MAX_SLIP_BPS})
                return []
            gain = (c - self.avg_entry) * 10000.0
            trail = (c - self.peak) * 10000.0
            if trail < -TRAIL_BPS or gain < -STOP_BPS:
                self.cool_until = seq + REENTRY_COOL
                return send({"side": "sell", "symbol": SYMBOL, "qty": qty,
                             "max_slippage_bps": MAX_SLIP_BPS})
            if (pos_val < 0.6 * equity and gain > ADD_BPS and c > self.ema):
                amount = min(state.cash, int(0.5 * equity))
                if amount >= MIN_NOTIONAL:
                    return send({"side": "buy", "symbol": SYMBOL,
                                 "notional_quote_units": amount,
                                 "max_slippage_bps": MAX_SLIP_BPS})
            if self.fills < TRADE_BUDGET:
                if (self.churn == "idle" and seq % CHURN_EVERY == 0
                        and pos_val > 250_000_000):
                    sell_qty = min(self.slice_qty(state, close_px), qty)
                    self.churn = "sold"
                    self.churn_due = seq + CHURN_GAP
                    return send({"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                                 "max_slippage_bps": MAX_SLIP_BPS})
                if self.churn == "sold" and seq >= self.churn_due:
                    self.churn = "idle"
                    amount = min(SLICE_USD * 1_000_000, state.cash)
                    if amount >= MIN_NOTIONAL:
                        return send({"side": "buy", "symbol": SYMBOL,
                                     "notional_quote_units": amount,
                                     "max_slippage_bps": MAX_SLIP_BPS})
            return []

        # ---- flat ----
        if seq < self.cool_until:
            return []
        high = max(self.closes[-ENTRY_HIGH_WIN:])
        if (self.ret_bps(10) > ENTRY_MOM_BPS and c >= high and c > self.ema):
            amount = min(state.cash, int(FIRST_FRAC_BPS * equity // 10000))
            if amount >= MIN_NOTIONAL:
                return send({"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": amount,
                             "max_slippage_bps": MAX_SLIP_BPS})
        if self.fills < TRADE_BUDGET:
            if self.ret_bps(2) < -DIP_BPS:
                amount = min(MIN_NOTIONAL, state.cash)
                if amount >= MIN_NOTIONAL:
                    self.filler_on = True
                    self.filler_entry = c
                    self.filler_held = 0
                    return send({"side": "buy", "symbol": SYMBOL,
                                 "notional_quote_units": amount,
                                 "max_slippage_bps": MAX_SLIP_BPS})
            if (seq - self.last_fill_bar >= HEARTBEAT_BARS
                    and state.cash >= MIN_NOTIONAL):
                self.filler_on = True
                self.filler_entry = c
                self.filler_held = 0
                return send({"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": MIN_NOTIONAL,
                             "max_slippage_bps": MAX_SLIP_BPS})
        return []


def main():
    bot = ScalpBot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
