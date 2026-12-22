#!/usr/bin/env python3
"""Local dev backtest for main.py against the kit's hourly bars.

Usage: python3 backtest.py <kit-dataset-dir> [bars]

Simulates the harness market model approximately: orders decided on bar k
fill at bar k+1 open, moved by 5 bps slippage and constant-product impact
against that bar's o_depth, with a 10 bps fee. Positions flatten at the
last close. This is a sanity check, not the official grader; use the
kit's grade-local command for the server's exact dev score.

Paper money only: no funds, keys, wallets or network are involved.
"""

import gzip
import json
import pathlib
import sys

from main import Bot

CAPITAL = 10_000_000_000  # 10,000 USDC in micro units
FEE_BPS = 10
SLIPPAGE_BPS = 5


def load_dataset(root):
    manifest = json.loads((root / "manifest.json").read_text())
    bars = {}
    for entry in manifest["symbols"]:
        rows = []
        with gzip.open(root / entry["file"], "rt") as fh:
            for line in fh:
                rows.append(json.loads(line))
        bars[entry["symbol"]] = rows
    return manifest, bars


def impact_factor(depths, amount_quote_units):
    """Constant-product multiplier 1 + a/D1 (+ a/D2) for a trade."""
    factor = 1.0
    for depth in depths:
        if int(depth) > 0:
            factor += amount_quote_units / int(depth)
    return factor


def run(root, limit=None):
    manifest, bars = load_dataset(root)
    symbols = [s["symbol"] for s in manifest["symbols"]]
    meta = {s["symbol"]: s for s in manifest["symbols"]}
    n = min(len(bars[s]) for s in symbols)
    if limit:
        n = min(n, limit)
    hello = {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "symbols": [
            {
                "symbol": s["symbol"],
                "mint": s["mint"],
                "price_scale": s["price_scale"],
                "qty_scale": s["qty_scale"],
            }
            for s in manifest["symbols"]
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "bar_interval": "1h",
        "first_close_ms": bars[symbols[0]][0]["t"],
        "caps": {
            "max_open_positions": 10,
            "max_orders_per_bar": 16,
            "max_weight_bps": 2500,
            "shorts": False,
            "leverage": False,
        },
        "fees": {
            "fee_bps": FEE_BPS,
            "slippage_bps": SLIPPAGE_BPS,
            "min_notional_quote_units": "1000000",
        },
        "latency_bars": 1,
    }
    bot = Bot(hello)
    cash = CAPITAL
    positions = {}  # symbol -> [qty, cost]
    pending = []
    trades = 0
    rejected = 0
    peak = CAPITAL
    max_drawdown = 0.0
    equity_curve = []

    def value(symbol, qty, price):
        m = meta[symbol]
        return qty * price * 10 ** 6 // 10 ** (m["qty_scale"] + m["price_scale"])

    def equity_at(idx):
        total = cash
        for symbol, (qty, _cost) in positions.items():
            total += value(symbol, qty, int(bars[symbol][idx]["c"]))
        return total

    for idx in range(n):
        # Fill yesterday's orders at this bar's open.
        for order in pending:
            symbol = order["symbol"]
            bar = bars[symbol][idx]
            open_price = int(bar["o"])
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                if notional > cash or notional < 1_000_000:
                    rejected += 1
                    continue
                fee = notional * FEE_BPS // 10_000
                spend = notional - fee
                factor = impact_factor(bar["o_depth"], spend)
                price = open_price * (1 + SLIPPAGE_BPS / 10_000) * factor
                m = meta[symbol]
                qty = int(spend * 10 ** (m["qty_scale"] + m["price_scale"]) / (price * 10 ** 6))
                if qty <= 0:
                    rejected += 1
                    continue
                cash -= notional
                held = positions.setdefault(symbol, [0, 0])
                held[0] += qty
                held[1] += notional
                trades += 1
            else:
                qty = min(int(order["qty"]), positions.get(symbol, [0, 0])[0])
                if qty <= 0:
                    rejected += 1
                    continue
                gross_at_open = value(symbol, qty, open_price)
                factor = impact_factor(bar["o_depth"], gross_at_open)
                price = open_price * (1 - SLIPPAGE_BPS / 10_000) / factor
                gross = value(symbol, qty, int(price))
                fee = gross * FEE_BPS // 10_000
                held = positions[symbol]
                cost_out = held[1] * qty // held[0] if held[0] else 0
                held[0] -= qty
                held[1] -= cost_out
                if held[0] == 0:
                    del positions[symbol]
                cash += gross - fee
                trades += 1
        pending = []

        equity = equity_at(idx)
        equity_curve.append(equity)
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, 1 - equity / peak)

        batch = {
            "type": "batch",
            "seq": idx,
            "t": bars[symbols[0]][idx]["t"],
            "bars": [
                {
                    "symbol": s,
                    "t": bars[s][idx]["t"],
                    "o": bars[s][idx]["o"],
                    "h": bars[s][idx]["h"],
                    "l": bars[s][idx]["l"],
                    "c": bars[s][idx]["c"],
                    "v": bars[s][idx]["v"],
                    "o_depth": bars[s][idx]["o_depth"],
                    "c_depth": bars[s][idx]["c_depth"],
                }
                for s in symbols
            ],
            "fills": [],
            "account": {
                "cash_quote_units": str(cash),
                "positions": [
                    {"symbol": s, "qty": str(q), "cost_quote_units": str(c)}
                    for s, (q, c) in sorted(positions.items())
                ],
                "equity_quote_units": str(equity),
            },
        }
        if idx < n - 1:
            pending = bot.decide(batch)
        else:
            bot.decide(batch)

    # Flatten at the last close, against close depth, less fee/slippage.
    for symbol, (qty, _cost) in list(positions.items()):
        bar = bars[symbol][n - 1]
        gross_at_close = value(symbol, qty, int(bar["c"]))
        factor = impact_factor(bar["c_depth"], gross_at_close)
        price = int(bar["c"]) * (1 - SLIPPAGE_BPS / 10_000) / factor
        gross = value(symbol, qty, int(price))
        cash += gross - gross * FEE_BPS // 10_000
        trades += 1
    positions.clear()

    # Buy-and-hold reference: equal weight across all symbols at bar 0 open.
    bh_cash = CAPITAL
    per = CAPITAL // len(symbols)
    bh_value = 0
    for symbol in symbols:
        first = int(bars[symbol][0]["o"])
        last = int(bars[symbol][n - 1]["c"])
        bh_value += int(per * (1 - (FEE_BPS + SLIPPAGE_BPS) / 10_000) * last / first)
    bh_pnl = bh_value + (bh_cash - per * len(symbols)) - CAPITAL

    result = {
        "bars": n,
        "final_equity_usdc": round(cash / 1e6, 2),
        "net_pnl_usdc": round((cash - CAPITAL) / 1e6, 2),
        "return_pct": round((cash / CAPITAL - 1) * 100, 3),
        "trades": trades,
        "rejected": rejected,
        "max_drawdown_pct": round(max_drawdown * 100, 3),
        "buy_and_hold_pnl_usdc": round(bh_pnl / 1e6, 2),
    }
    print(json.dumps(result, indent=2))
    return result


if __name__ == "__main__":
    root = pathlib.Path(sys.argv[1])
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else None
    run(root, limit)
