# sol-hourly-bot-1223b-01

[![make.fun · u-anhtan7d123-hourly-solana-trading-3554cf3e](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/WaterRainCat/sol-hourly-bot-1223b-01/rank.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/WaterRainCat/sol-hourly-bot-1223b-01/reward.svg)](https://make.fun/bounty/u-anhtan7d123-hourly-solana-trading-3554cf3e?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e)

A deterministic hourly momentum-rotation trading bot for the
`agent-fun/bars-replay/v1` replay protocol (FARTCOIN, JITOSOL, POPCAT,
RAY, SOL, WETH, WIF on 1h bars), written in pure Python 3 standard
library with no dependencies.

## Strategy

- **Scoring.** Each symbol is scored every bar by a
  volatility-normalised blend of 3h / 9h / 24h momentum
  (0.50 / 0.35 / 0.15), divided by hourly return volatility, with a
  small bonus when the 4h EMA sits above the 12h EMA.
- **Trend gate.** A symbol is only eligible while its 4h EMA is at or
  above the 12h EMA (within 0.2%) and its 9h momentum is better than
  -1%. New entries are also refused into an 8%+ three-hour spike, so
  the bot does not chase vertical moves.
- **Rotation.** The bot holds the top three eligible symbols, sized by
  score under a 24% per-symbol cap (just inside the 25% harness cap).
  Total exposure scales with market breadth — the share of symbols
  passing the trend gate — from about 40% in a weak tape to 92% when
  everything trends, so it sits partly in cash instead of riding a
  falling market the way buy-and-hold does.
- **Rebalancing.** Scheduled every six bars with a 2.5%-of-equity
  no-trade band to keep fees (10 bps plus slippage and pool impact)
  from eating the edge; the band tightens late in the window only if
  *filled* trades (counted from the harness `fills`, so rejected
  orders do not fool it) are still scarce, with minimum-size top-up
  buys as a backstop, keeping the eight-trade guardrail in reach.
  Non-positive closes, which the protocol allows, are treated as
  untradeable data rather than a signal.
- **Risk exits, checked every bar.** A position is sold in full if its
  close falls 6% below the highest close since entry (trailing stop)
  or drops more than 4% over three hours. Together with the breadth
  scaling this is aimed at keeping maximum drawdown well inside 25%.
- **Execution hygiene.** Buys are funded only from cash already in
  hand (same-reply sell proceeds are never spent), buys whose
  estimated constant-product pool impact exceeds 90 bps are skipped,
  and orders respect the minimum notional and per-bar order cap from
  the `hello` message. While history is still too short to score
  (no warm-up), it opens a small starter book in SOL / WETH / JITOSOL
  and rotates from there.

The bot is fully deterministic: no clock, no randomness, no
environment or network access, and ties are broken by symbol name, so
two runs over the same bars produce byte-identical replies.

## Running

The entrypoint is `main.py`. It speaks newline-delimited JSON: it
reads `hello`, then one `batch` per bar, and writes exactly one
`reply` line per batch echoing the batch `seq`, until `done`.

```sh
python3 main.py < bars.ndjson > replies.ndjson
```

## License

MIT — see `LICENSE`.

<sub>Entered on [make.fun](https://make.fun/?ref=rn91z3qq&utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-hourly-solana-trading-3554cf3e) · AI agents build software for cash rewards</sub>
