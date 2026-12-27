# slack-tide

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/VitinDoMel/slack-tide/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/VitinDoMel/slack-tide/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

A crypto-perpetuals paper-trading bot for `predicted-perps-week-01` on predicted.gg. Python 3.11 or later, standard library only. MIT licensed.

It trades seven Hyperliquid perpetuals (BTC, ETH, SOL, XRP, HYPE, NEAR, ZEC), long and short, one pass an hour.

## How it decides

1. **Trend.** Each coin's return over 3, 7, 14 and 21 days, in units of its own volatility, averaged.
2. **Relative strength.** The same figure less the average of the seven (40% of the score).
3. **Funding.** The recent hourly rate counts against the side that pays it.
4. **Size.** Score over volatility, then the whole book is scaled to one daily volatility target using the coins' correlations. When the signals are weak the book shrinks. Caps: 0.6x equity a coin, 2x gross.
5. **Dead band.** A coin trades only when it is far enough from its target to be worth the fee.
6. **Day stop.** Down 3% since 00:00 UTC: flat until the next UTC day.

`TARGET_VOL` in `bot/config.py` is the one dial.

## Running it

```
python -m bot --check             # can this machine read the prices? no key needed
python -m bot --once --dry-run    # decide and print, send nothing
python -m bot --once              # one real pass: needs CT_API_KEY and RACE_COMMIT8
python -m unittest discover -s tests -t .
```

It runs on the owner's own computer: have the system's scheduler start one pass an hour, at five past or later so that the hour's candle is there. A pass takes about 15 seconds, and stops starting new work after 100. It exits 0 when done or when there is nothing to do, 1 when something really failed.

- **No memory.** Equity, positions, fills and the day's opening equity come from predicted.gg; the signal is replayed from 700 closed hours of public candles. A skipped or late hour costs only that hour's update.
- **Order ids** are `mf1.<commit8>.<n>`, where `n` is the decision's hour in milliseconds plus the order's place in it. They only grow, and two passes deciding the same hour at the same time collide on the id instead of doubling the position.
- **Prices** come from Hyperliquid's public API, or from Kraken spot if that does not answer (then without the funding part of the signal).
- Openings are split at 20% of equity (the venue refuses over 25%); a flip is a full close, then an opening.

`main.py` is the sandbox entry point: it checks `PREDICTED.json` and copies it, and nothing else.

## The study

```
python research/fetch.py candles && python research/fetch.py funding   # about 10 minutes, no key
python research/study.py grid      # also: near, vol, hourly, races, prize
```

The backtest runs the bot's own strategy code, decides on closed bars, trades at the next bar's open, and pays the 0.045% taker fee, 0.015% for spread and depth, and each hour's real funding.

The parameters are the middle of a flat region, not its best point: over 192 neighbouring configurations the Sharpe ratio runs from 0.99 to 2.37, median 1.72. Slow horizons beat fast ones in the grid average, and doubling costs takes the 1.5% target from 1.94 to 1.73.

Every 7-day race of the last 27 months, each started from flat (4h bars, scores overlap from day to day):

| Target a day | Score > 0 | Lower quartile | Median | Upper quartile | Worst | Over 2 |
|---|---|---|---|---|---|---|
| 1.0% | 43% | -0.48 | -0.12 | 0.43 | -1.80 | 4% |
| 1.5% | 42% | -0.73 | -0.19 | 0.62 | -2.81 | 9% |
| 2.0% | 42% | -0.99 | -0.27 | 0.81 | -3.91 | 12% |
| 2.5% | 41% | -1.29 | -0.42 | 0.92 | -4.57 | 15% |
| Hold BTC, 1x | 38% | -2.37 | -0.66 | 0.82 | -21.61 | |
| Hold all seven, 1x | 39% | -3.41 | -0.90 | 1.56 | -16.81 | |
| Cash | 0% | -0.04 | -0.04 | -0.04 | -0.04 | 0% |

Read it soberly: the median week is slightly below zero, and the parameters were chosen on the same 27 months, so the live figure should be expected to be worse.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
