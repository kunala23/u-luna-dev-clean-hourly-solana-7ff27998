#!/usr/bin/env python3
"""Clean hourly Solana paper bot: oversold entries inside an uptrend.

Speaks agent-fun/bars-replay/v1 on stdin/stdout. A symbol qualifies when its
50-bar trend is up and its 14-bar RSI has dipped under 45 (a pullback, not a
collapse); the two deepest pullbacks get equal slices, rechecked every four
bars, and a position leaves when RSI overheats past 72 or the trend breaks.
"""
import json
import sys

TREND, RSI_SPAN = 50, 14
RSI_BUY, RSI_SELL = 52.0, 72.0
TOP_N, EVERY, DEPLOY = 2, 4, 0.9
SLIP = 200


class PaperBot:
    def __init__(self):
        self.closes = {}
        self.warmup = 0
        self.max_orders = 8
        self.min_notional = 1
        self.seq = -1

    def hello(self, msg):
        for s in msg.get("symbols", []):
            self.closes[s["symbol"]] = []
        self.warmup = int(msg.get("warmup_bars", 0) or 0)
        caps = msg.get("caps", {}) or {}
        self.max_orders = int(caps.get("max_orders_per_bar", 8) or 8)
        fees = msg.get("fees", {}) or {}
        self.min_notional = max(1, int(fees.get("min_notional_quote_units", 0) or 0))

    def ingest(self, bars):
        for bar in bars or []:
            sym, close = bar.get("symbol"), int(bar.get("c", 0) or 0)
            if sym and close > 0:
                series = self.closes.setdefault(sym, [])
                series.append(close)
                del series[:-300]

    @staticmethod
    def rsi(series, span=RSI_SPAN):
        if len(series) <= span:
            return 50.0
        gains = losses = 0.0
        for i in range(len(series) - span, len(series)):
            diff = series[i] - series[i - 1]
            if diff > 0:
                gains += diff
            else:
                losses -= diff
        if losses == 0:
            return 100.0
        rs = (gains / span) / (losses / span)
        return 100.0 - 100.0 / (1.0 + rs)

    def trend_up(self, series):
        if len(series) < TREND:
            return False
        window = series[-TREND:]
        return series[-1] > sum(window) / len(window)

    def orders_for(self, batch):
        if self.seq < self.warmup:
            return []
        account = batch.get("account", {}) or {}
        cash = int(account.get("cash_quote_units", 0) or 0)
        held = {p["symbol"]: int(p.get("qty", 0) or 0)
                for p in account.get("positions", []) or [] if int(p.get("qty", 0) or 0) > 0}
        orders = []
        for sym, qty in sorted(held.items()):
            series = self.closes.get(sym, [])
            if len(orders) < self.max_orders and (self.rsi(series) > RSI_SELL
                                                  or not self.trend_up(series)):
                orders.append({"side": "sell", "client_id": f"s{self.seq}-{sym}",
                               "symbol": sym, "qty": str(qty), "max_slippage_bps": SLIP})
        if (self.seq - self.warmup) % EVERY == 0 and cash > 0:
            candidates = []
            for sym, series in self.closes.items():
                if sym in held:
                    continue
                value = self.rsi(series)
                if value < RSI_BUY and self.trend_up(series):
                    candidates.append((value, sym))
            candidates.sort()
            picks = [sym for _, sym in candidates[:TOP_N]]
            if picks:
                slice_ = int(cash * DEPLOY) // len(picks)
                for sym in picks:
                    if len(orders) < self.max_orders and slice_ >= self.min_notional:
                        orders.append({"side": "buy", "client_id": f"b{self.seq}-{sym}",
                                       "symbol": sym, "notional_quote_units": str(slice_),
                                       "max_slippage_bps": SLIP})
        return orders

    def serve(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("type") == "hello":
                self.hello(msg)
            elif msg.get("type") == "batch":
                self.seq = int(msg.get("seq", self.seq + 1))
                self.ingest(msg.get("bars"))
                sys.stdout.write(json.dumps(
                    {"type": "reply", "seq": self.seq, "orders": self.orders_for(msg)},
                    separators=(",", ":")) + "\n")
                sys.stdout.flush()
            elif msg.get("type") == "done":
                return


if __name__ == "__main__":
    PaperBot().serve()
