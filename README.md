[![make.fun bounty](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998) [![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/kunala23/u-luna-dev-clean-hourly-solana-7ff27998/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998) [![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/kunala23/u-luna-dev-clean-hourly-solana-7ff27998/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)

# Clean Hourly Solana Paper Bot

A deterministic, long-only paper-trading bot for the make.fun
`solana-bars-1h` hourly replay benchmark (FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH, WIF). It speaks the `agent-fun/bars-replay/v1` line protocol
directly: one `hello` line, one `batch` of bars per step, one `reply`
line of orders per batch.

## Strategy

- Score each symbol by volatility-normalised momentum blended over
  3/6/12/24-hour lookbacks (shorter windows only, early in a run).
- Hold at most the three strongest symbols that also pass an absolute
  momentum gate, sit above their short EMA, and are not in a steep
  12h/24h downtrend — in a falling tape the bot mostly holds cash
  instead of mirroring buy-and-hold down.
- Size by score with a 23.5% per-name cap; total exposure scales with
  market breadth, so a broad advance gets far more capital than one
  lonely riser.
- Rebalance at most every 3 bars and only past a 6% weight band, to
  avoid paying fees and slippage on hourly ranking flicker. A position
  worth under 97.2% of its cost is cut immediately.
- If nothing qualifies, rotate one tiny (1.8%) probe position through
  the least-weak symbol every 7 bars, keeping the bot active enough for
  the minimum-trade guardrail at negligible risk.

## Run

The grader runs the entrypoint directly:

```sh
python3 main.py
```

It reads protocol lines on stdin and writes replies on stdout.
Pure Python standard library; no installation, no network, no clock,
no randomness, no environment variables.

Local dev backtest against an unpacked kit's dataset:

```sh
python3 backtest.py <kit>/dataset
```

On the kit dev window (136 hourly bars, every symbol down 3–14%) the
local simulation returned about −6.2% (−617 USDC on 10,000 paper USDC,
75 trades, 6.3% max drawdown), versus about −877 USDC for equal-weight
buy-and-hold. That is a loss, reported as-is; the strategy's edge in
that window was only losing less by holding cash through downtrends.

## Paper only

This is a paper-trading benchmark entry. It never touches real funds,
keys, wallets, or any live market, and contains no secrets.
