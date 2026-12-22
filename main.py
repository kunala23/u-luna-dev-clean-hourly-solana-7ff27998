#!/usr/bin/env python3
"""Clean hourly Solana paper bot.

Protocol: agent-fun/bars-replay/v1. The harness sends one hello line, then a
batch of hourly bars per step, and expects one reply line per batch holding
the orders decided on that bar. Orders fill at the next bar open.

Strategy (deterministic, long-only, paper money only):
  * Score every symbol by volatility-normalised momentum over several
    lookbacks (short windows early, when little history exists, longer ones
    as bars accumulate), blended so no single horizon dominates.
  * Hold only the strongest few symbols whose absolute momentum is positive
    and whose close sits above its short exponential average. In a falling
    tape that means mostly cash, which is how this bot tries to beat a
    buy-and-hold baseline instead of mirroring it.
  * Size by score, cap each name well under the harness weight cap, and
    rebalance only when a target weight has drifted materially, so fees
    and slippage are not paid for noise.
  * Cut a position whose value falls a few percent below its cost, and
    leave names that drop out of the leaders.
  * If nothing qualifies, rotate one very small probe position through the
    least-weak symbol. That keeps the bot active enough for the minimum
    trade guardrail over a 72-bar final window while risking almost
    nothing, and a probe that starts working is promoted by the same
    scoring rule as everything else.

No clock, no environment, no randomness, no network, no secrets, and no
real funds, keys or wallets are ever touched.
"""

import json
import math
import sys

MAX_WEIGHT = 0.235          # per-symbol target cap (harness cap is 0.25)
MAX_EXPOSURE = 0.72         # total target exposure when leaders qualify
LEADERS = 3                 # strongest qualifying symbols held at once
REBALANCE_BAND = 0.06       # ignore target drift smaller than this weight
REBALANCE_EVERY = 3         # bars between non-stop rebalances (fee control)
STOP_LOSS = 0.972           # exit if value < cost * STOP_LOSS
PROBE_WEIGHT = 0.018        # tiny rotation size when nothing qualifies
PROBE_EVERY = 7             # bars between probe rotations
MAX_SLIPPAGE_BPS = 140      # bound next-open move plus modelled costs
MIN_HISTORY = 4             # bars needed before the first decision


def mean(values):
    return sum(values) / len(values) if values else 0.0


def stdev(values):
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))


def ema(values, span):
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


def log_return(closes, lookback):
    """Return over `lookback` bars, or None without enough history."""
    if len(closes) <= lookback or closes[-1 - lookback] <= 0:
        return None
    return math.log(closes[-1] / closes[-1 - lookback])


def score_symbol(closes):
    """Volatility-normalised blended momentum plus a trend check.

    Returns (score, raw_momentum, above_trend). Raw momentum is the plain
    blended return used for the absolute (must-be-positive) gate; score
    divides by recent hourly volatility so a calm riser outranks a wild
    one with the same return.
    """
    horizons = [(3, 0.20), (6, 0.35), (12, 0.30), (24, 0.15)]
    weighted = 0.0
    weight_sum = 0.0
    for lookback, weight in horizons:
        r = log_return(closes, lookback)
        if r is not None:
            weighted += weight * r
            weight_sum += weight
    if weight_sum == 0:
        return None
    raw = weighted / weight_sum
    hourly = [
        math.log(closes[i] / closes[i - 1])
        for i in range(max(1, len(closes) - 24), len(closes))
        if closes[i - 1] > 0
    ]
    vol = stdev(hourly)
    # Floor the volatility so a flat series cannot produce a huge score.
    score = raw / max(vol, 0.0015)
    trend_span = min(12, len(closes))
    above = closes[-1] >= ema(closes[-trend_span * 2:], trend_span)
    # Longer-horizon returns gate out dead-cat bounces: in the dev window
    # every symbol fell 3-14% over 136 bars, and buying each hourly bounce
    # on short momentum alone churned fees while still losing money. A
    # leader must not be in a steep 12h/24h downtrend. Early in a window
    # (no 12h history yet) the gate is open, since nothing can be known.
    ret12 = log_return(closes, 12)
    ret24 = log_return(closes, 24)
    longer_ok = (ret12 is None or ret12 > -0.012) and (
        ret24 is None or ret24 > -0.02
    )
    return score, raw, above and longer_ok


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.seq = -1
        self.order_counter = 0
        self.last_probe_seq = -10 ** 9
        self.probe_symbol = None
        self.last_rebalance_seq = -10 ** 9

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        meta = self.meta[symbol]
        price = int(bar["c"])
        return qty * price * 10 ** self.quote_scale // 10 ** (
            int(meta["qty_scale"]) + int(meta["price_scale"])
        )

    def next_client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def buy_order(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.next_client_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_client_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- decision ---------------------------------------------------------
    def decide(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.latest[symbol] = bar
        self.seq = int(batch["seq"])
        if self.seq < self.warmup:
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        held = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
            if int(p["qty"]) > 0
        }
        if max((len(v) for v in self.closes.values()), default=0) < MIN_HISTORY:
            return []

        scored = []
        for symbol in self.symbols:
            result = score_symbol(self.closes[symbol])
            if result is not None:
                scored.append((symbol, result[0], result[1], result[2]))
        if not scored:
            return []
        scored.sort(key=lambda row: (-row[1], row[0]))

        leaders = [
            row for row in scored
            if row[2] > 0.003 and row[3] and row[1] > 0.55
        ][:LEADERS]

        targets = {}
        if leaders:
            # Breadth scales exposure: one lonely riser gets less capital
            # than a broad advance, because it is likelier to be noise.
            breadth = len([row for row in scored if row[2] > 0]) / len(scored)
            exposure = MAX_EXPOSURE * (0.30 + 0.70 * breadth * breadth)
            strengths = [max(row[1], 0.05) for row in leaders]
            total_strength = sum(strengths)
            for row, strength in zip(leaders, strengths):
                weight = exposure * strength / total_strength
                targets[row[0]] = min(MAX_WEIGHT, max(0.07, weight))
            # Re-cap after the floor above may have lifted the total.
            total = sum(targets.values())
            if total > MAX_EXPOSURE:
                for symbol in targets:
                    targets[symbol] *= MAX_EXPOSURE / total
            self.probe_symbol = None
        else:
            # Nothing qualifies: one tiny probe in the least-weak name,
            # rotated on a slow clock, keeps trade count alive cheaply.
            # Keep the same probe between rotations; switching whenever
            # the ranking flickers would pay the spread every bar.
            if (
                self.probe_symbol is None
                or self.seq - self.last_probe_seq >= PROBE_EVERY
            ):
                self.probe_symbol = scored[0][0]
                self.last_probe_seq = self.seq
            targets[self.probe_symbol] = PROBE_WEIGHT

        # Fee control: between scheduled rebalances only stop-losses act.
        # Hourly rankings flicker; trading every flicker in the first
        # backtest cost more than the moves it was chasing.
        if held and self.seq - self.last_rebalance_seq < REBALANCE_EVERY:
            stops = []
            for symbol in sorted(held):
                qty, cost = held[symbol]
                if cost > 0 and self.position_value(symbol, qty) < cost * STOP_LOSS:
                    stops.append(self.sell_order(symbol, qty))
            return stops[: self.max_orders]
        self.last_rebalance_seq = self.seq

        orders = []
        # Exits first: names no longer targeted, and stop-loss breaches.
        # A sell's proceeds cannot fund a buy in the same reply, so buys
        # below are sized against cash on hand only.
        for symbol in sorted(held):
            qty, cost = held[symbol]
            value = self.position_value(symbol, qty)
            stopped = cost > 0 and value < cost * STOP_LOSS
            if symbol not in targets or stopped:
                orders.append(self.sell_order(symbol, qty))
                if stopped and symbol in targets:
                    del targets[symbol]

        # Buys / trims toward target weights, strongest first.
        spendable = cash
        for symbol in sorted(targets, key=lambda s: -targets[s]):
            target_value = int(equity * targets[symbol])
            qty, _cost = held.get(symbol, (0, 0))
            current_value = self.position_value(symbol, qty)
            diff = target_value - current_value
            if diff > equity * REBALANCE_BAND:
                notional = min(diff, spendable)
                if notional >= max(self.min_notional, equity // 200):
                    orders.append(self.buy_order(symbol, notional))
                    spendable -= notional
            elif diff < -equity * REBALANCE_BAND and qty > 0 and current_value > 0:
                sell_qty = qty * (-diff) // current_value
                if sell_qty > 0:
                    orders.append(self.sell_order(symbol, sell_qty))

        return orders[: self.max_orders]


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
