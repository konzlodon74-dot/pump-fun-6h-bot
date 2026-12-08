# Pump.fun 6H Paper Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/konzlodon74-dot/pump-fun-6h-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/konzlodon74-dot/pump-fun-6h-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

Deterministic paper-trading bot for the [Pump.fun 6H Paper Bot Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) on make.fun. It trades 10 SOL of paper money on a 6-hour replay of pump.fun bonding-curve activity, scored on net PnL after all fees.

## Strategy

Early-momentum sniper with tranched exits:

- **Enter only proven launches.** A coin must be young (under ~2 hours), up at least 8% from its first sighted price, with at least 8 trades, 4 distinct buyers, and buy volume at least 55% of total flow, still climbing over the last ~100 slots.
- **Small, capped size.** 0.10 SOL per entry at most, and never more than the harness reserve cap (100 bps of real reserves) allows, so one bad coin cannot hurt much and fees stay small relative to the trade.
- **Tranched profit-taking.** Sell half at +40%, half of the rest at +160%, everything at +300%, plus a trailing stop that arms at +40% and sells after a 20% pullback from the peak.
- **Hard risk control.** Cut the whole position at -15%. Exit dead money after ~40 minutes without progress and never hold longer than ~80 minutes, so slots free up for the next launch.
- **Breadth.** Gates loosen late in the window so at least 20 distinct mints are traded, clearing the round-trip minimum many times over. At most 5 open positions, at most 16 orders per batch, no shorts, no leverage.

Everything is deterministic: decisions use only slot numbers, reserve ratios and trade flow seen in the batches, in first-seen order. No clock, no environment, no unseeded randomness.

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks `agent-fun/replay/v2` on stdin/stdout (hello / batch / done in, one reply per batch out) through the vendored SDK shim in `vendor/`. Python 3.13 standard library only, no network.

## Files

- `main.py` - the bot (entrypoint)
- `vendor/makefun_bot.py` - the make.fun replay-v2 SDK shim (vendored, unmodified)
- `README.md` - this file
- `LICENSE` - MIT

## License

MIT. See [LICENSE](LICENSE).
