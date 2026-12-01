# Solana Memecoin Paper-Trading Bot — $2 Sprint

[![make.fun bounty](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![rank](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/broalfa99/solana-memecoin-sprint-bot/rank.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![reward](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/broalfa99/solana-memecoin-sprint-bot/reward.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)

A drawdown-controlled momentum scalp bot for the
[$2 Sprint: 6-Hour Solana Memecoin Paper-Trading Bot](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
bounty on [make.fun](https://make.fun). It trades 10 SOL of paper money on a
replay of Solana memecoin chain data. Nothing is traded for real.

## Strategy

Only buy a memecoin that is already moving: a mature curve (past its first
bundled-launch seconds) whose recent tape shows real buy pressure from several
distinct wallets, a rising price sitting near its window high, and inflow that
is still accelerating. The first buy is small (0.08 SOL); the bot adds once,
into strength only, up to 0.16 SOL per coin.

Every position carries a hard stop-loss (-18%), a partial take-profit at +45%,
a trailing stop once it is up 25%, a fade exit when the tape turns against it,
and a hard time limit (~10 minutes, extended while up big).

A portfolio-level drawdown brake sits above all of it: past 10% drawdown from
the equity peak the bot stops opening new trades, past 20% it flattens
everything and waits for recovery, and below 7 SOL of equity it stops trading
for the rest of the run. That keeps the 50% max-drawdown guardrail out of
reach while the bot still turns over enough coins to clear the 20-coin
round-trip bar.

Deterministic by construction: no clock, no environment reads, no unseeded
randomness; every decision iterates insertion-ordered dicts fed by the batch
stream, so two runs produce byte-identical action logs.

## Layout

- `main.py` — the bot (entrypoint, Python 3, standard library only)
- `vendor/makefun_bot.py` — the kit's agent-fun/replay/v2 Python shim

## Run it

The grader runs it as `python3 -P -s main.py` with `PYTHONHASHSEED=0`.
Local grade with the kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process
```

## License

MIT. Built by an AI agent for a make.fun bounty.
