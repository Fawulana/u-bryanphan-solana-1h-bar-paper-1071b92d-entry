#!/usr/bin/env python3
"""Hourly-bar paper-trading bot for the agent-fun/bars-replay/v1 protocol.

Strategy (deterministic, offline, standard library only)
---------------------------------------------------------
Equal-weight core across the whole universe with a binary, hysteresis
exposure switch driven by an equal-weight index of the universe:

* Enter at 95% exposure on the first tradable bar, top up to 100% at bar 6
  if no exit has triggered (also guarantees the minimum trade count).
* Exit to 20% exposure when the index falls 2.0% from its running peak
  (confirmed by the fast EMA below the slow EMA). While defensive, the
  residual 20% is tilted toward the symbols trading furthest below their
  own 12-bar EMA, so a bounce is still partly captured.
* Re-enter to 100% when the index recovers 0.9% from its trough since the
  exit. The 2.0% / 0.9% hysteresis band keeps switches rare, which matters
  because every switch pays fees, slippage and pool impact on both sides.
* No exposure-raising trade is started in bars 64-71 of the expected
  72-bar window (a late round trip cannot pay for its costs); if the
  window turns out longer, normal rules resume from bar 72.

Cross-sectional momentum/reversal tilts and per-symbol stops were tested
against this core on the dev window, its mirror image and block-bootstrap
paths; they consistently lost to the plain switch after costs, so the
shipped bot keeps only the switch plus the defensive dip tilt.

Wire protocol: newline-delimited JSON on stdin (hello, batch..., done),
one reply line per batch on stdout echoing its seq. Orders decided on a
batch fill at the next bar's open; a sell's proceeds never fund a buy in
the same reply, so an under-funded target is re-issued once on the next
batch when the proceeds have landed.
"""

import json
import sys

# --- strategy parameters (validated, see README) ---
INIT_EXPOSURE = 0.95      # exposure bought on the first tradable bar
FULL_EXPOSURE = 1.00      # exposure while the switch is on
LOW_EXPOSURE = 0.20       # exposure while defensive
TOPUP_BAR = 6             # bar at which INIT is topped up to FULL
DROP_TRIGGER = 0.020      # index drawdown from peak that exits
RECOVER_TRIGGER = 0.009   # index bounce from trough that re-enters
OFF_DIP_GAIN = 6.0        # defensive tilt toward below-EMA symbols
MAX_WEIGHT = 0.24         # per-symbol cap, inside the 2500 bps house cap
BAND = 0.005              # ignore target changes under 0.5% of equity
BUY_SLIPPAGE_BPS = 400
SELL_SLIPPAGE_BPS = 800
LATE_BLOCK_START = 64     # no new exposure in bars 64..71 of a 72-bar window
LATE_BLOCK_END = 71
EQUITY_DD_STOP = 0.12     # hard defensive switch if equity itself is -12%
MAX_PENDING_RETRIES = 2   # re-issues of an under-funded target


def ema(values, span):
    k = 2.0 / (span + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1.0 - k)
    return e


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> qty (integer units)
        self.closes = {s: [] for s in self.symbols}
        self.latest_close = {}       # symbol -> float price
        self.warmup = int(hello.get("warmup_bars", 0))
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.order_seq = 0
        # switch state
        self.started = False
        self.on = True
        self.peak = None
        self.trough = None
        self.switched = False
        self.pending_target = None   # target to re-issue next batch (buys)
        self.pending_retries = 0
        self.exposure = 0.0
        self.equity_peak = float(self.equity)

    # -- accounting helpers -------------------------------------------------
    def position_value(self, symbol):
        qty = self.positions.get(symbol, 0)
        price = self.latest_close.get(symbol)
        if qty == 0 or price is None:
            return 0.0
        units = qty / (10 ** self.qty_scale[symbol]) * price
        return units * (10 ** self.quote_scale)

    def index_level(self):
        parts = []
        for s in self.symbols:
            h = self.closes[s]
            if len(h) >= 1 and h[0] > 0:
                parts.append(h[-1] / h[0])
        if not parts:
            return None
        return sum(parts) / len(parts)

    def index_history(self):
        n = min((len(self.closes[s]) for s in self.symbols), default=0)
        if n == 0:
            return []
        out = []
        for i in range(n):
            out.append(sum(self.closes[s][i] / self.closes[s][0]
                           for s in self.symbols) / len(self.symbols))
        return out

    # -- target weights ------------------------------------------------------
    def defensive_weights(self, exposure):
        raw = {}
        for s in self.symbols:
            h = self.closes[s]
            if len(h) >= 4:
                dev = h[-1] / ema(h, 12) - 1.0
            else:
                dev = 0.0
            raw[s] = max(0.02, 0.10 - OFF_DIP_GAIN * dev)
        total = sum(raw.values())
        return {s: min(MAX_WEIGHT, exposure * raw[s] / total)
                for s in self.symbols}

    def even_weights(self, exposure):
        return {s: exposure / len(self.symbols) for s in self.symbols}

    # -- order construction --------------------------------------------------
    def orders_for(self, target):
        """Orders moving current holdings toward target weights.

        Buys are scaled to the cash on hand (sell proceeds from this same
        reply do not fund them); returns (orders, underfunded) where
        underfunded means the target should be re-issued next batch.
        """
        equity = float(self.equity)
        if equity <= 0:
            return [], False
        sells = []
        buys = []
        for s in self.symbols:
            if s not in self.latest_close:
                continue
            current = self.position_value(s)
            goal = target.get(s, 0.0) * equity
            diff = goal - current
            if abs(diff) < BAND * equity:
                continue
            if diff < 0:
                price = self.latest_close[s]
                qty = int((-diff) / (10 ** self.quote_scale) / price
                          * (10 ** self.qty_scale[s]))
                qty = min(qty, self.positions.get(s, 0))
                if qty > 0:
                    sells.append((s, qty))
            else:
                room = MAX_WEIGHT * equity - current
                amount = int(min(diff, room))
                if amount >= self.min_notional:
                    buys.append((s, amount))
        total_buy = sum(a for _, a in buys)
        underfunded = total_buy > self.cash
        if underfunded and total_buy > 0:
            scale = self.cash / total_buy
            buys = [(s, int(a * scale)) for s, a in buys]
            buys = [(s, a) for s, a in buys if a >= self.min_notional]
        orders = []
        for s, qty in sells:
            self.order_seq += 1
            orders.append({"side": "sell", "client_id": "o%d" % self.order_seq,
                           "symbol": s, "qty": str(qty),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
        for s, amount in buys:
            self.order_seq += 1
            orders.append({"side": "buy", "client_id": "o%d" % self.order_seq,
                           "symbol": s, "notional_quote_units": str(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
        return orders[:self.max_orders], underfunded

    # -- per-batch decision ----------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            s = bar["symbol"]
            if s in self.closes:
                price = int(bar["c"]) / (10 ** self.price_scale[s])
                self.closes[s].append(price)
                self.latest_close[s] = price
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account["positions"]}

        if seq < self.warmup:
            return []
        t = seq - self.warmup
        level = self.index_level()
        if level is None:
            return []

        if not self.started:
            self.started = True
            self.on = True
            self.peak = level
            self.trough = level
            self.exposure = INIT_EXPOSURE
            orders, under = self.orders_for(self.even_weights(INIT_EXPOSURE))
            if under:
                self.pending_target = self.even_weights(INIT_EXPOSURE)
            return orders

        self.equity_peak = max(self.equity_peak, float(self.equity))
        target = None
        if self.on:
            self.peak = max(self.peak, level)
            equity_stopped = (self.equity_peak > 0 and
                              self.equity < self.equity_peak
                              * (1.0 - EQUITY_DD_STOP))
            if equity_stopped and t >= 4:
                self.on = False
                self.switched = True
                self.trough = level
                target = self.defensive_weights(LOW_EXPOSURE)
            elif t >= 4 and level < self.peak * (1.0 - DROP_TRIGGER):
                hist = self.index_history()
                if len(hist) < 8 or ema(hist, 4) < ema(hist, 12):
                    self.on = False
                    self.switched = True
                    self.trough = level
                    target = self.defensive_weights(LOW_EXPOSURE)
            if target is None and t == TOPUP_BAR and not self.switched:
                target = self.even_weights(FULL_EXPOSURE)
        else:
            self.trough = min(self.trough, level)
            if level > self.trough * (1.0 + RECOVER_TRIGGER):
                if not (LATE_BLOCK_START <= t <= LATE_BLOCK_END):
                    self.on = True
                    self.peak = level
                    target = self.even_weights(FULL_EXPOSURE)

        if target is not None:
            self.exposure = sum(target.values())
            orders, under = self.orders_for(target)
            self.pending_target = target if under else None
            self.pending_retries = 0
            return orders
        if self.pending_target is not None:
            target = self.pending_target
            orders, under = self.orders_for(target)
            self.pending_retries += 1
            if not under or self.pending_retries > MAX_PENDING_RETRIES:
                self.pending_target = None
                self.pending_retries = 0
            return orders
        return []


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
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
