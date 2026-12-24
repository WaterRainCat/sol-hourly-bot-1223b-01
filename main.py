#!/usr/bin/env python3
"""Hourly Solana momentum-rotation bot for agent-fun/bars-replay/v1.

Protocol: newline-delimited JSON on stdin (hello, batch..., done); one
reply line per batch on stdout echoing the batch seq.  Standard library
only, fully deterministic: no clock, no randomness, no environment reads.

Strategy in one paragraph: every hour each symbol is scored by a
volatility-normalised blend of 3h/9h/24h momentum, gated by a fast/slow
EMA trend filter.  The bot holds the top three eligible symbols, sized
by score under the 25% per-symbol cap, with total exposure scaled by
market breadth (how many symbols pass the trend gate), so it sits
partly in cash when the tape is weak instead of riding buy-and-hold
down.  Rebalances run every six bars with a no-trade band to keep
fees down; a 6% trailing stop and a sharp 3h drop exit a position
immediately on any bar.  Buys whose estimated pool impact is too large
are skipped, and buys are only ever funded from cash already in hand
(sell proceeds from the same reply never fund a buy).
"""

import json
import math
import sys

TOP_N = 3                 # symbols held at once
REBALANCE_EVERY = 6       # bars between scheduled rebalances
BAND = 0.025              # no-trade band, fraction of equity
MAX_WEIGHT = 0.24         # stay just under the 25% harness cap
TRAIL_STOP = 0.94         # exit if close falls 6% below its peak since entry
CRASH_3H = -0.04          # exit on a 4% drop over three hours
CHASE_3H = 0.08           # do not open into an 8%+ three-hour spike
MAX_IMPACT_BPS = 90       # skip buys whose pool impact estimate exceeds this
BUY_SLIPPAGE_BPS = 120
SELL_SLIPPAGE_BPS = 200


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {name: [] for name in self.symbols}
        self.latest = {}          # symbol -> latest bar dict
        self.peaks = {}           # symbol -> highest close since held
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty, cost)
        self.orders_sent = 0
        self.filled_trades = 0   # filled orders per batch fills (guardrail)
        self.tradable_bars = 0
        self.counter = 0

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        meta = self.symbols[symbol]
        # SDK formula; stays integral even if qty+price scales < quote scale.
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    def impact_bps(self, symbol, amount):
        """Constant-product impact estimate from the latest close depth."""
        bar = self.latest.get(symbol)
        if bar is None:
            return None
        depth = [int(d) for d in bar.get("c_depth") or [] if int(d) > 0]
        if not depth:
            return None
        # amount is in quote units; depths are USDC raw units (6 decimals).
        raw = amount * 10 ** (6 - self.quote_scale) if self.quote_scale <= 6 \
            else amount // 10 ** (self.quote_scale - 6)
        return int(sum(raw / d for d in depth) * 10000)

    def next_id(self):
        self.counter += 1
        return "r%d" % self.counter

    # -- signal -------------------------------------------------------------
    def score(self, symbol):
        """Return (score, eligible, mom3) or None without enough history."""
        closes = self.closes[symbol]
        # Prices may legally be "0" in the protocol; a non-positive latest
        # close is untradeable data, not a signal (and log(0) would crash).
        if len(closes) < 13 or closes[-1] <= 0:
            return None
        def mom(hours):
            if len(closes) <= hours or closes[-1 - hours] <= 0:
                return 0.0
            return closes[-1] / closes[-1 - hours] - 1.0
        mom3, mom9, mom24 = mom(3), mom(9), mom(24)
        # Hourly volatility over the last day (or what history exists).
        window = closes[-25:]
        rets = [math.log(window[i] / window[i - 1])
                for i in range(1, len(window))
                if window[i - 1] > 0 and window[i] > 0]
        if len(rets) >= 4:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        else:
            vol = 0.01
        ema_fast = self._ema(closes, 4)
        ema_slow = self._ema(closes, 12)
        trend_ok = ema_fast >= ema_slow * 0.998 and mom9 > -0.01
        blended = 0.50 * mom3 + 0.35 * mom9 + 0.15 * mom24
        score = blended / (vol + 0.002)
        if ema_fast > ema_slow:
            score += 0.25
        return score, trend_ok, mom3

    @staticmethod
    def _ema(values, span):
        alpha = 2.0 / (span + 1.0)
        ema = float(values[0])
        for v in values[1:]:
            ema += alpha * (v - ema)
        return ema

    # -- decision -----------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.symbols:
                self.latest[symbol] = bar
                self.closes[symbol].append(int(bar["c"]))
                if len(self.closes[symbol]) > 96:
                    del self.closes[symbol][:-96]
        # Count trades the harness actually filled, not orders sent:
        # rejected orders (slippage, weight cap, no bar) do not count
        # toward the eight-trade guardrail.  Harness flatten closes
        # (client ids starting with "_") are not our trades either.
        for fill in batch.get("fills") or []:
            if (fill.get("status") == "filled"
                    and not str(fill.get("client_id", "")).startswith("_")):
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"] if int(p["qty"]) > 0}
        # Track peaks for held symbols; forget peaks once flat.
        for symbol in list(self.peaks):
            if symbol not in self.positions:
                del self.peaks[symbol]
        for symbol in self.positions:
            close = int(self.latest[symbol]["c"]) if symbol in self.latest else 0
            self.peaks[symbol] = max(self.peaks.get(symbol, close), close)

        if batch["seq"] < self.warmup:
            return []
        self.tradable_bars += 1
        if self.equity <= 0:
            return []

        scores = {}
        for symbol in self.symbols:
            result = self.score(symbol)
            if result is not None:
                scores[symbol] = result

        orders = []
        # 1) Hard exits first, checked every bar.
        stopped = set()
        for symbol, (qty, _cost) in sorted(self.positions.items()):
            if symbol not in self.latest:
                continue
            close = int(self.latest[symbol]["c"])
            peak = self.peaks.get(symbol, close)
            mom3 = scores.get(symbol, (0.0, False, 0.0))[2]
            if (peak > 0 and close < peak * TRAIL_STOP) or mom3 < CRASH_3H:
                orders.append(self._sell(symbol, qty))
                stopped.add(symbol)

        # 2) Scheduled rotation every few bars (and an opening position
        #    while history is still too short to score anything).
        if not scores:
            # Retry the opening book while still flat with nothing filled:
            # the first bar may lack the majors, or the opening buys may
            # have been rejected (e.g. slippage at the next open).
            if not self.positions and self.filled_trades == 0:
                orders.extend(self._opening_book())
            return self._finish(orders)
        # Late in the window with the trade guardrail still unmet, do not
        # wait for the next scheduled rebalance to generate trades.
        guardrail_short = self.filled_trades < 8
        if ((self.tradable_bars - 1) % REBALANCE_EVERY != 0
                and not (guardrail_short and self.tradable_bars >= 48)):
            return self._finish(orders)

        eligible = [(sym, sc) for sym, (sc, ok, mom3) in scores.items()
                    if ok and (mom3 <= CHASE_3H or sym in self.positions)]
        eligible.sort(key=lambda item: (-item[1], item[0]))
        chosen = eligible[:TOP_N]
        breadth = len(eligible) / max(1, len(scores))
        exposure = min(0.92, 0.40 + 0.60 * breadth) if chosen else 0.0

        targets = {}
        if chosen:
            weights = [max(0.05, sc - chosen[-1][1] + 0.30) for _s, sc in chosen]
            total = sum(weights)
            for (symbol, _sc), weight in zip(chosen, weights):
                targets[symbol] = min(MAX_WEIGHT, exposure * weight / total)

        # Late in the window, tighten the band if filled trades are still
        # scarce so the eight-trade guardrail is met without pointless
        # churn early.  Filled count, not orders sent: rejections do not
        # count toward the guardrail.
        band = BAND
        if guardrail_short and self.tradable_bars >= 48:
            band = 0.0
        elif guardrail_short and self.tradable_bars >= 36:
            band = 0.005

        # Sells: anything held that is no longer chosen, or overweight.
        for symbol, (qty, _cost) in sorted(self.positions.items()):
            if symbol in stopped:
                continue
            held_value = self.value(symbol, qty)
            target_value = int(targets.get(symbol, 0.0) * self.equity)
            excess = held_value - target_value
            if excess > band * self.equity and held_value > 0:
                sell_qty = qty if target_value == 0 else \
                    max(1, qty * excess // held_value)
                orders.append(self._sell(symbol, sell_qty))

        # Buys: underweight chosen symbols, funded only from cash in hand.
        cash_left = int(self.cash * 0.98)
        min_trade = max(self.min_notional, int(self.equity * 0.008))
        for symbol, target_weight in sorted(targets.items(),
                                            key=lambda kv: -kv[1]):
            bar = self.latest.get(symbol)
            if symbol in stopped or bar is None or int(bar["c"]) <= 0:
                continue
            held_value = self.value(symbol, self.positions.get(symbol, (0, 0))[0])
            want = int(target_weight * self.equity) - held_value
            if want <= band * self.equity or want < min_trade:
                continue
            notional = min(want, cash_left)
            if notional < min_trade:
                continue
            impact = self.impact_bps(symbol, notional)
            if impact is not None and impact > MAX_IMPACT_BPS:
                continue
            orders.append({"side": "buy", "client_id": self.next_id(),
                           "symbol": symbol,
                           "notional_quote_units": str(notional),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            cash_left -= notional

        # Guardrail backstop: missing the eight-trade minimum ranks below
        # every entry that meets it, so late in the window top up with
        # minimum-size buys in liquid symbols rather than fall short
        # because the tape never offered a rotation (e.g. everything
        # sold off and nothing became eligible again).
        if self.tradable_bars >= 60:
            need = 8 - self.filled_trades - len(orders)
            ordered = {o["symbol"] for o in orders}
            filler = max(self.min_notional, self.equity // 1000)
            for symbol in ("SOL", "WETH", "JITOSOL", "RAY"):
                if need <= 0:
                    break
                bar = self.latest.get(symbol)
                if (symbol not in self.symbols or bar is None
                        or int(bar["c"]) <= 0 or symbol in stopped
                        or symbol in ordered or filler > cash_left):
                    continue
                impact = self.impact_bps(symbol, filler)
                if impact is not None and impact > MAX_IMPACT_BPS:
                    continue
                orders.append({"side": "buy", "client_id": self.next_id(),
                               "symbol": symbol,
                               "notional_quote_units": str(filler),
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                cash_left -= filler
                need -= 1
        return self._finish(orders)

    def _opening_book(self):
        """Small starter book in the deepest majors while history builds."""
        orders = []
        cash_left = int(self.cash * 0.98)
        for symbol in ("SOL", "WETH", "JITOSOL"):
            bar = self.latest.get(symbol)
            if (symbol not in self.symbols or bar is None
                    or int(bar["c"]) <= 0):
                continue
            notional = min(int(self.equity * 0.10), cash_left)
            if notional < max(self.min_notional, int(self.equity * 0.008)):
                continue
            orders.append({"side": "buy", "client_id": self.next_id(),
                           "symbol": symbol,
                           "notional_quote_units": str(notional),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            cash_left -= notional
        return orders

    def _sell(self, symbol, qty):
        return {"side": "sell", "client_id": self.next_id(), "symbol": symbol,
                "qty": str(qty), "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def _finish(self, orders):
        orders = orders[:self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
