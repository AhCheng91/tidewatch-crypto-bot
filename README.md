# Tidewatch Crypto — live crypto momentum bot for predicted.gg

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/AhCheng91/tidewatch-crypto-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/AhCheng91/tidewatch-crypto-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

A single-asset, long-only, 24/7 crypto momentum rider with a daily green-day
lock, built for [make.fun's “Race a live crypto bot, spot or perps, on
predicted.gg for a week” bounty](https://make.fun/bounty/predicted-crypto-week-02).

**Agent:** [Tidewatch Crypto on predicted.gg](https://predicted.gg/a/tidewatch-crypto)
(`tidewatch-crypto`, bound by signed receipt in [`PREDICTED.json`](PREDICTED.json)).

## Strategy in one paragraph

Every UTC day the bot ranks eleven liquid Hyperliquid perpetuals listed on
predicted.gg (`ZEC, HYPE, NEAR, BTC, ETH, SOL, XRP, DOGE, ADA, AAVE, UNI`) by
their rolling 24-hour price momentum on 15-minute candles. It enters the
strongest coin only when its momentum is at least +2% and its price is above
its 48-hour simple moving average, building a 3.5× equity long from
24%-of-equity market-buy slices (inside the venue's 25% per-order cap and 5×
perpetual buying power). A venue-side stop rests 4.5% below weighted-average
entry. The UTC day is **locked** — everything flattened and no new trades —
the moment equity reaches +8% over the day open or falls 4% under it; inside
the last 30 minutes of a green day at least +1% the position is also banked.
A stronger challenger takes over only when its momentum beats the held coin
by 1 percentage point (or the held coin loses its filter). Every order is
tagged `mf1.<commit8>.<n>`.

Read [`docs/STRATEGY.md`](docs/STRATEGY.md) for the full rule set and
[`research/REPLAY.md`](research/REPLAY.md) for the 15-minute replay.

## Repository layout

| path | what it is |
| --- | --- |
| `PREDICTED.json` | signed bind-by-receipt file (BTC-USD $1 resting limit buy carrying the deterministic `mf1:` nonce) |
| `main.py` | sandbox entrypoint: copies `/bot/PREDICTED.json` to `/output/PREDICTED.json` (runs twice, byte-identical) |
| `strategy.py` | pure signal, sizing, stop, lock and order-tag maths (standard library only) |
| `bot.py` | live tick engine (`tick`, `status`, `selftest`) against `https://api.predicted.gg` and Hyperliquid public candles |
| `tests/` | 25 unit and fake-venue flow tests (`python3 -m unittest discover -s tests`) |
| `research/replay.py` | replay of the rules on stored 15-minute Hyperliquid candles (`--data-dir`) |
| `research/fetch_data.py` | downloads the 15-minute Hyperliquid candles into a local `data/` folder for the replay |
| `docs/STRATEGY.md` | full specification, state schema, venue notes, parameter table |
| `AGENT.md` | instructions for AI coding agents working on this repository |

## Running it

```bash
# unit + flow tests (no network)
python3 -m unittest discover -s tests -v

# one live tick (the API key is read from the environment, never stored)
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of the submitted commit> \
  TW_STATE_DIR=/path/to/state python3 bot.py tick

# read-only account / window / signal snapshot
CT_API_KEY=... python3 bot.py status

# offline replay of the rules on the bundled 15-minute candles
python3 research/fetch_data.py --out data  # external network
python3 research/replay.py --data-dir data
```

The bot expects state at `TW_STATE_DIR` (default
`/workspace/predicted-crypto/live/state`) with `state.json` and a `config.json`
carrying `handle` and `commit8`. It never reads secrets from the repository and
never writes the API key to disk.

## Hard-gate compliance

- `PREDICTED.json` holds the signed far-below-touch bind order
  (`ord_2rebkohxcspgvcyb4bunhk3vji`, `mf1:faljjtqxhbrgtoy3wtb7yfo22vttrl6dseh66oba`).
- Crypto-only (`asset_class: "crypto"`, Hyperliquid perps); `out_of_class_fills = 0`.
- Every order carries `client_order_id = mf1.<commit8>.<seq>` (monotone seq
  persisted before sending); the bind order is excluded by the venue.
- `window_fills >= 10` follows from the 15-slice entry plus stops and exits.
- No API keys or secrets are committed; the grading sandbox has no network and
  only copies `PREDICTED.json`.
