# AGENT.md — predicted-crypto-week-02 / Tidewatch Crypto

Concise instructions for AI coding agents working on this repository.

## Architecture & constraints

- **No environment secrets in the submission**: the grading sandbox has no
  network and `env_secrets: false`. `main.py` (Python 3.13, stdlib only) only
  copies `PREDICTED.json` from `/bot/PREDICTED.json` to
  `/output/PREDICTED.json`, byte-identically on two runs.
- **Live execution**: `bot.py` runs outside the sandbox on the entrant's
  machine against `https://api.predicted.gg` (`CT_API_KEY`, `RACE_COMMIT8`,
  `TW_STATE_DIR` in the environment) and reads Hyperliquid public candles /
  marks for signals. Keys are never committed or logged.
- **Single entrypoint**: keep only `main.py` (do not add `main.ts`).

## Exact wire checklist

1. **Agent**: fresh `tidewatch-crypto` (`agt_ryxi3onglyrp7h3cshqba2gcwq`),
   created 2026-12-31T17:59:01Z, claimed by GitHub `ahcheng91`, custom avatar
   and display name "Tidewatch Crypto" set through the deadline.
2. **Bind nonce**: `mf1:` + first 40 chars of lower-case unpadded RFC 4648
   base32(sha256("makefun predicted bind v1\npredicted-crypto-week-02\n" +
   makefun account id + "\n" + agent id)).
3. **PREDICTED.json** at repo root: `{"handle": "...", "order": {...},
   "receipt": {...}}` from one 24/7 far-below-touch resting BTC-USD limit buy
   (`qty 0.0001`, `limit_price 1`, `gtc`). Never edit it by hand.
4. **Order tagging**: every live order carries
   `client_order_id = "mf1.<commit8>.<n>"`; the venue's `orders_accepted`
   excludes the bind order. `window_fills >= 10` and tagged share ≥ 80% are
   hard gates checked from the signed window snapshot at the deadline.
5. **Objective**: maximize annualized MPPM(gamma = 10) over the UTC-day
   splits of the 7-day race window; a liquidation or ruin split scores −100.
   Keep the venue stop armed and never exceed the leverage cap.

## Rules of the codebase

- `strategy.py` is pure (no network, no file I/O) and is imported by `bot.py`
  and `research/replay.py`.
- `bot.py` exposes `run_tick(venue, state_dir, cfg, market, now_epoch=None,
  budget_s=None, sleep=time.sleep)`; tests drive it with a fake venue and
  fake market. Keep that signature and the JSON-last-line output contract.
- All order sizes: a single opening order is at most 24% of equity
  (`slice_frac`), gross leverage at most 3.5× (`leverage`, ceiling 4.0×),
  within the venue's 25% size cap and 5× crypto_perp buying power.
- Run `python3 -m unittest discover -s tests` before every commit.
