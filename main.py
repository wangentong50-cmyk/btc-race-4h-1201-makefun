"""Slow-trend BTC scalp bot for make.fun's btc-race-4h-20261201-1000 (bars-replay/v1).

Trades Coinbase Wrapped BTC (CBBTC) against USDC on 1-minute bars, long only,
starting from $1,000 of paper money. One idea, kept deliberately slow and cheap:

  * Trend: long only while the market is actually trending up. EMA(40) above
    EMA(360) of the closes says the trend is up; a 5 bps hysteresis band on the
    gap between them keeps a flat, choppy market from whipsawing the bot in and
    out. The EMAs are seeded at the first close so the bot can trade from the
    first hour of a window, short or long.
  * Ladder: the position is built and unwound in $100 rungs, one rung per bar.
    Small orders pay far less price impact than one $1,000 order (each bar's
    pool starts again from its own depth), and $100 is this race's minimum buy,
    so a rung is never below it. A sell rung is sized by ceiling division so it
    is always worth at least $100 at the close it was decided on.
  * Pacing: this race only ranks entries with at least 20 trades, so while the
    bot is behind that pace it tops up with tiny round trips (sell one rung,
    buy it back a few bars later while long; buy one rung, sell it a few bars
    later while flat). The round trips stop once 22 orders have been sent, so
    they cost about $1-2 in a quiet window and nothing in a busy one.

Everything is deterministic: decisions use only the closes the harness sent,
plain float64 arithmetic for the trend and integer arithmetic for the amounts,
no clock, no randomness, no network, no files outside this repository. Two
runs on the same bars send the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# $100 per ladder rung, in quote units (1e-6 USDC). This race's minimum buy.
RUNG_QUOTE = 100_000_000
# Trend filter: fast EMA above slow EMA, with a hysteresis band on their gap.
EMA_FAST_SPAN = 40
EMA_SLOW_SPAN = 360
HYST_BPS = 5.0
# Bars a crossed-down gap is tolerated while holding before exiting.
CONFIRM_BARS = 0
# Slippage cap per order, in bps past the close it was decided on.
MAX_SLIPPAGE_BPS = 100
# Trade pacing: send at least this many orders (the race needs 20 trades).
PACE_TARGET = 22
# Bars between pacing round trips; 2 once behind pace after this bar.
PACE_GAP = 4
PACE_URGENT_BAR = 150
PACE_URGENT_GAP = 2


class Ema:
    """One EMA, seeded at the first close, then the usual 2 / (span + 1) step."""

    def __init__(self, span):
        self.span = span
        self.value = None
        self.alpha = 2.0 / (span + 1)

    def push(self, close):
        if self.value is None:
            self.value = close
        else:
            self.value += (close - self.value) * self.alpha
        return self.value


class Bot:
    def __init__(self):
        self.fast = Ema(EMA_FAST_SPAN)
        self.slow = Ema(EMA_SLOW_SPAN)
        # Whether the trend says to be long.
        self.target_long = False
        # Bars since the long signal was last true.
        self.off = 0
        # Orders sent so far (the pacing counter).
        self.sent = 0
        # Bar of the last pacing round trip.
        self.last_churn = -10 ** 9
        # Next pacing step: buy a rung, then sell it, then buy again.
        self.churn_phase = "buy"
        self.min_notional = 0
        self.qty_scale = 8
        self.price_scale = 5
        self.quote_scale = 6

    def on_hello(self, state):
        hello = state.hello
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        for symbol in hello["symbols"]:
            if symbol["symbol"] == SYMBOL:
                self.qty_scale = int(symbol["qty_scale"])
                self.price_scale = int(symbol["price_scale"])
                self.quote_scale = int(hello["capital"]["quote_scale"])

    def qty_for_value(self, price_raw, quote_units):
        """Base qty worth `quote_units` at `price_raw`, rounded up so the value
        the harness checks at the decision close is never below it."""
        if price_raw <= 0:
            # A corrupt bar must never crash the bot with a division by zero;
            # a zero qty means "do not sell this bar", and the trend logic
            # retries on the next bar.
            return 0
        num = quote_units * 10 ** (self.qty_scale + self.price_scale)
        den = price_raw * 10 ** self.quote_scale
        return (num + den - 1) // den

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            if bar["symbol"] != SYMBOL:
                continue
            close = int(bar["c"]) / 1e5
            fast = self.fast.push(close)
            slow = self.slow.push(close)
            gap_bps = (fast - slow) / close * 10000.0
            if gap_bps > HYST_BPS:
                self.off = 0
                self.target_long = True
            elif gap_bps < -HYST_BPS:
                self.off += 1
                if self.off > CONFIRM_BARS:
                    self.target_long = False
            else:
                # Inside the dead band: hold the current target.
                self.off = 0
        if state.warming_up:
            return []

        close_raw = state.close(SYMBOL)
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        held_value = state.value(SYMBOL, held_qty) if held_qty else 0
        orders = []

        if self.target_long:
            # Build the position one rung per bar, up to full equity.
            room = state.equity - held_value
            amount = min(RUNG_QUOTE, room, state.cash)
            if amount >= self.min_notional:
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": amount,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif held_qty:
            # Unwind one rung per bar; the last rung sells the whole remainder
            # so a sub-minimum remainder never blocks the exit.
            if held_value - RUNG_QUOTE < self.min_notional:
                orders.append({"side": "sell", "symbol": SYMBOL, "qty": held_qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
            else:
                orders.append({"side": "sell", "symbol": SYMBOL,
                               "qty": self.qty_for_value(close_raw, RUNG_QUOTE),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})

        self.sent += len(orders)
        if not orders and self.sent < PACE_TARGET:
            gap = PACE_URGENT_GAP if state.seq >= PACE_URGENT_BAR else PACE_GAP
            if state.seq - self.last_churn >= gap:
                orders = self._churn(state, held_qty, held_value, close_raw)
                self.sent += len(orders)
        return orders

    def _churn(self, state, held_qty, held_value, close_raw):
        """One pacing round trip: buy a $100 rung, then sell it a few bars
        later (or the reverse while long). Never blocks on cash: fully
        invested, it frees a rung by selling one instead, and the trend logic
        rebuys it on the next bar, which counts as the other leg."""
        if held_qty <= 0:
            if state.cash < RUNG_QUOTE:
                return []
            self.churn_phase = "sell"
            self.last_churn = state.seq
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": RUNG_QUOTE,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        if self.churn_phase == "sell" or state.cash < RUNG_QUOTE:
            if held_value - RUNG_QUOTE < self.min_notional:
                qty = held_qty
            else:
                qty = self.qty_for_value(close_raw, RUNG_QUOTE)
            self.churn_phase = "buy"
            self.last_churn = state.seq
            return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        self.churn_phase = "sell"
        self.last_churn = state.seq
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": RUNG_QUOTE,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]


bot = Bot()
makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)
