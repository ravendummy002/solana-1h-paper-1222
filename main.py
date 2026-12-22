#!/usr/bin/env python3
"""Deterministic paper-trading bot for agent-fun/bars-replay/v1.

Cross-sectional momentum on 1H bars: rank every symbol by volatility
normalised multi-horizon momentum, require an uptrend (fast EMA above
slow EMA and price above the slow EMA), hold only the strongest few,
size by inverse volatility capped by pool-depth impact, and exit on a
trailing stop, a hard stop, a trend break, or a maximum holding time.
Long only, no leverage, no network, standard library only. The same
input always produces the same orders.
"""
import json
import math
import sys

# Strategy parameters: deliberately few and round, to avoid overfitting
# a single 72-hour window.
FAST = 12            # fast EMA span (hours)
SLOW = 26            # slow EMA span (hours)
TOP_N = 4            # maximum simultaneous momentum holdings
TARGET_WEIGHT = 0.22   # equity fraction aimed at per holding (cap 0.25)
MIN_SCORE = 0.85     # minimum vol-normalised momentum score to enter
HARD_STOP = 0.035    # exit if down this fraction from entry cost
TRAIL_STOP = 0.028   # exit if down this fraction from the peak close
MAX_HOLD = 36        # maximum holding period in bars
COOLDOWN = 3         # bars to wait after an exit before re-entering
REBALANCE_EVERY = 6  # bars between fresh entry scans when fully invested
MAX_IMPACT_BPS = 35  # cap order size so modelled pool impact stays low
MAX_SLIPPAGE_BPS = 220
LATE_CUTOFF = 68     # no fresh entries this many bars into the window


def ema_series(values, span):
    if not values:
        return []
    k = 2.0 / (span + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def realised_vol(closes, span=24):
    """Std-dev of hourly log returns over the recent window."""
    rets = []
    for i in range(max(1, len(closes) - span), len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def momentum_score(closes):
    """Blended 6h/12h/24h log return, scaled by hourly volatility.

    Dividing by vol * sqrt(horizon) makes scores comparable across a
    quiet major and a wild memecoin, so ranking rewards steady drift
    rather than raw noise.
    """
    if len(closes) < 25 or closes[-1] <= 0:
        return None
    vol = realised_vol(closes)
    total = 0.0
    weight = 0.0
    for horizon, w in ((6, 0.45), (12, 0.35), (24, 0.20)):
        past = closes[-1 - horizon]
        if past <= 0:
            continue
        total += w * math.log(closes[-1] / past) / (vol * math.sqrt(horizon))
        weight += w
    if weight == 0:
        return None
    return total / weight


class SymbolState:
    __slots__ = ("closes", "highs", "lows", "depth", "entry_seq",
                 "entry_price", "peak", "cooldown_until", "pending_buy")

    def __init__(self):
        self.closes = []
        self.highs = []
        self.lows = []
        self.depth = None
        self.entry_seq = None
        self.entry_price = None
        self.peak = None
        self.cooldown_until = -1
        self.pending_buy = False


class Strategy:
    def __init__(self, hello):
        self.hello = hello
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.caps = hello.get("caps", {})
        self.max_weight_bps = int(self.caps.get("max_weight_bps", 2500))
        self.max_orders = int(self.caps.get("max_orders_per_bar", 16))
        self.fee_bps = int(hello.get("fees", {}).get("fee_bps", 10))
        self.min_notional = int(hello.get("fees", {}).get(
            "min_notional_quote_units", "1000000"))
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.state = {s["symbol"]: SymbolState() for s in hello["symbols"]}
        self.order_counter = 0
        self.trades_seen = 0

    def _cid(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def _price(self, symbol):
        st = self.state[symbol]
        if not st.closes:
            return None
        scale = int(self.meta[symbol]["price_scale"])
        return st.closes[-1] / (10 ** scale)

    def _value(self, symbol, qty):
        price = self._price(symbol)
        if price is None:
            return 0
        qty_scale = int(self.meta[symbol]["qty_scale"])
        return int(qty / (10 ** qty_scale) * price * (10 ** self.quote_scale))

    def _impact_cap(self, symbol):
        """Largest notional (quote units) keeping pool impact bounded."""
        st = self.state[symbol]
        if not st.depth:
            return None
        inv = 0.0
        for d in st.depth:
            if d > 0:
                inv += 1.0 / d
        if inv <= 0:
            return None
        # impact fraction ~= amount_usdc * sum(1/depth_usdc)
        amount_usdc = (MAX_IMPACT_BPS / 10000.0) / inv
        return int(amount_usdc * (10 ** self.quote_scale))

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            st = self.state.get(bar["symbol"])
            if st is None:
                continue
            st.closes.append(int(bar["c"]))
            st.highs.append(int(bar["h"]))
            st.lows.append(int(bar["l"]))
            depth = bar.get("c_depth") or []
            st.depth = [int(d) for d in depth] or None
            if len(st.closes) > 240:
                st.closes = st.closes[-240:]
                st.highs = st.highs[-240:]
                st.lows = st.lows[-240:]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades_seen += 1
                st = self.state.get(fill["symbol"])
                if st is not None and fill.get("side") == "buy":
                    st.pending_buy = False
                    if st.entry_seq is None:
                        st.entry_seq = seq
                        scale = int(self.meta[fill["symbol"]]["price_scale"])
                        st.entry_price = int(fill["price"]) / (10 ** scale)
                        st.peak = st.entry_price
                elif st is not None and fill.get("side") == "sell":
                    st.entry_seq = None
                    st.entry_price = None
                    st.peak = None
            elif fill.get("status") == "rejected":
                st = self.state.get(fill["symbol"])
                if st is not None and fill.get("side") == "buy":
                    st.pending_buy = False
        if seq < self.warmup:
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"]) or cash
        positions = {p["symbol"]: int(p["qty"])
                     for p in account.get("positions", []) if int(p["qty"]) > 0}
        costs = {p["symbol"]: int(p["cost_quote_units"])
                 for p in account.get("positions", [])}
        orders = []
        bar_in_window = seq - self.warmup

        # --- exits first: stops, trend break, max hold, rotation ---
        scores = {}
        for symbol, st in self.state.items():
            score = momentum_score(st.closes)
            if score is not None:
                scores[symbol] = score
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        leaders = {s for s, sc in ranked[:TOP_N] if sc > 0}

        for symbol in sorted(positions):
            st = self.state[symbol]
            price = self._price(symbol)
            if price is None:
                continue
            if st.peak is None or price > st.peak:
                st.peak = price
            if st.entry_seq is None:
                st.entry_seq = seq
                held_value = self._value(symbol, positions[symbol])
                qty_scale = int(self.meta[symbol]["qty_scale"])
                qty_units = positions[symbol] / (10 ** qty_scale)
                if qty_units > 0 and costs.get(symbol):
                    st.entry_price = (costs[symbol] / (10 ** self.quote_scale)) / qty_units
                else:
                    st.entry_price = price
            held = seq - st.entry_seq
            fast = ema_series(st.closes, FAST)[-1] if st.closes else 0
            slow = ema_series(st.closes, SLOW)[-1] if st.closes else 0
            score = scores.get(symbol, 0.0)
            reason = None
            if st.entry_price and price <= st.entry_price * (1.0 - HARD_STOP):
                reason = "hard_stop"
            elif st.peak and held >= 2 and price <= st.peak * (1.0 - TRAIL_STOP):
                reason = "trailing_stop"
            elif held >= MAX_HOLD:
                reason = "max_hold"
            elif held >= 4 and fast < slow and score < 0:
                reason = "trend_break"
            elif (held >= 12 and symbol not in leaders and score < 0.15
                    and bar_in_window % REBALANCE_EVERY == 0):
                reason = "rotation"
            if reason is not None:
                orders.append({
                    "side": "sell",
                    "client_id": self._cid(),
                    "symbol": symbol,
                    "qty": str(positions[symbol]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                st.cooldown_until = seq + COOLDOWN
                st.entry_seq = None
                st.entry_price = None
                st.peak = None
        selling = {o["symbol"] for o in orders}
        held_after = [s for s in positions if s not in selling]

        # --- entries: strongest uptrending names not already held ---
        if bar_in_window >= LATE_CUTOFF:
            return orders[:self.max_orders]
        slots = TOP_N - len(held_after)
        if slots <= 0:
            return orders[:self.max_orders]
        # Guardrail insurance: at least 8 trades must happen. If the
        # window is half gone and few fills have landed, relax the
        # entry bar so qualifying uptrends still get taken.
        min_score = MIN_SCORE
        # Market regime: median momentum across the universe. In a
        # falling tape the bar for entry rises and size shrinks, so
        # cash does the work of beating buy-and-hold; in a rising
        # tape the strategy stays invested in the leaders.
        ordered_scores = sorted(scores.values())
        median_score = (ordered_scores[len(ordered_scores) // 2]
                        if ordered_scores else 0.0)
        regime_scale = 1.0
        if median_score < -0.25:
            min_score = max(min_score, 1.35)
            regime_scale = 0.45
        elif median_score < 0.0:
            min_score = max(min_score, 1.05)
            regime_scale = 0.7
        desperate = False
        if bar_in_window >= 30 and self.trades_seen + len(orders) < 10:
            min_score = 0.10
            regime_scale = min(regime_scale, 0.5)
            desperate = bar_in_window >= 40
        elif bar_in_window >= 18 and self.trades_seen + len(orders) < 6:
            min_score = 0.45
            regime_scale = min(regime_scale, 0.65)
        spent = 0
        for symbol, score in ranked:
            if slots <= 0 or len(orders) >= self.max_orders:
                break
            if symbol in positions or symbol in selling:
                continue
            st = self.state[symbol]
            if st.pending_buy or seq <= st.cooldown_until:
                continue
            if score < min_score or len(st.closes) < SLOW + 2:
                continue
            fast = ema_series(st.closes, FAST)[-1]
            slow = ema_series(st.closes, SLOW)[-1]
            if desperate:
                if st.closes[-1] <= fast:
                    continue
            elif not (fast > slow and st.closes[-1] > slow):
                continue
            vol = realised_vol(st.closes)
            if vol > 0.045:  # disorderly tape: sit this one out
                continue
            # Inverse-volatility sizing around the target weight.
            weight = TARGET_WEIGHT * regime_scale * min(1.15, max(0.55, 0.012 / vol))
            weight = min(weight, self.max_weight_bps / 10000.0 - 0.01)
            notional = int(equity * weight)
            cap = self._impact_cap(symbol)
            if cap is not None:
                notional = min(notional, cap)
            notional = min(notional, cash - spent)
            if notional < max(self.min_notional, equity // 200):
                continue
            orders.append({
                "side": "buy",
                "client_id": self._cid(),
                "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            st.pending_buy = True
            spent += notional
            slots -= 1
        return orders[:self.max_orders]


def run():
    strategy = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            strategy = Strategy(msg)
        elif kind == "batch":
            orders = strategy.on_batch(msg) if strategy else []
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
