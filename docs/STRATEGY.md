# Tidewatch Crypto — strategy specification

Competition: **`predicted-crypto-week-02`** on make.fun
("Race a live crypto bot, spot or perps, on predicted.gg for a week").
Scored by annualized **MPPM(gamma = 10)** over the UTC calendar-day splits of
the 7-day race window (eight splits: 2026-12-28 partial … 2027-01-04 partial).
Live venue: `https://api.predicted.gg`, agent `tidewatch-crypto`
(`agt_ryxi3onglyrp7h3cshqba2gcwq`), bound to the make.fun entry by the signed
receipt in `PREDICTED.json`.

## 1. Why this shape

- The pool is a `$250 / top 50` race with ~2,200 entries. Most of the live
  leaders are concentrated long ZEC perpetuals at 4–5× leverage. The race
  opened 2026-12-28 21:54 UTC, so an agent entering on 2026-12-31 carries
  three flat splits (g = 1 each) inside the eight-split average. A steady
  ~+4%/day needs to be matched with real upside, while a single −20% day
  destroys MPPM(gamma=10) because `g_t = (1 + r_t)^-9` explodes for r < 0.
- Therefore the bot is a **single-asset long-only momentum rider with a hard
  daily lock**: it only holds the strongest 24-hour momentum perp, only while
  that coin is above its 48-hour SMA and up at least +2% over 24 hours,
  scales to 3.5× equity notional (inside the venue's 5× buying power), and
  **stops trading for the UTC day** the moment equity is +8% over the day
  open or −4% under it. Once locked, the day's split return is fixed.
- Intraday marks do not enter MPPM directly — only equity at each UTC midnight
  does. So the daily lock is the core of the strategy: a green day is banked
  the moment it reaches +8%, and a red day is cut at −4%.
- One venue-side stop order at −4.5% from weighted-average entry protects
  against a flash move between ticks; a liquidation (5× max leverage) is
  scored −100 and is prevented by keeping gross leverage ≤ 3.5× and the stop
  well above the liquidation price.

## 2. Universe

Eleven crypto perpetuals listed on predicted.gg (`asset_class: "crypto"`,
venue `HYPERLIQUID`), in this order:

`ZEC, HYPE, NEAR, BTC, ETH, SOL, XRP, DOGE, ADA, AAVE, UNI`

Symbols are `<COIN>-PERP.HYPERLIQUID`. Spot coins are in the same asset class
but are not traded (perps give short/long leverage and the venue max 5×
buying power lives in the `crypto_perp` risk domain).

Instrument metadata (`price_increment`, `qty_increment`, `min_qty`) is read
from `GET /v1/instruments/<symbol>` and cached in state.

## 3. Signals (15-minute Hyperliquid candles)

- Data: Hyperliquid public info API `POST https://api.hyperliquid.xyz/info`
  with `{"type":"candleSnapshot","req":{"coin":C,"interval":"15m","startTime":ms,"endTime":ms}}`,
  plus `{"type":"metaAndAssetCtxs"}` for the current mark price of every coin.
- `momentum(C) = close[-1] / close[-1 - 96] - 1` (24 hours of 15m bars).
- `trend_ok(C) = close[-1] > mean(close[-192:])` (48-hour SMA).
- `select_candidate`: strongest `momentum` among coins with
  `momentum >= 0.02` and `trend_ok == True`; ties go to the alphabetically
  earlier coin. `None` when nothing passes.
- `rotation_target(held_coin)`: the candidate is returned only when
  (a) it is not the held coin, and (b) the held coin has lost its momentum
  floor (−2%) or its trend filter, or the candidate's momentum exceeds the
  held coin's momentum by at least `rotate_margin` (0.01). Otherwise keep the
  holding.

## 4. Entry (flattened and unlocked only)

- Guard: never open inside the last `midnight_guard_min` (10) minutes before
  UTC midnight, and not during `cooldown_min` (30) minutes after a venue stop-out.
- Target notional: `min(leverage, max_leverage) * equity` = 3.5 × equity.
- Slices: `plan_slices` splits the target into orders of at most
  `slice_frac * equity` = 24% of equity (venue cap: 25% of equity per opening
  order), up to `max_slices` = 16 orders.
- Each slice is a **market buy**:
  ```json
  {"client_order_id": "mf1.<commit8>.<seq>", "symbol": "<COIN>-PERP.HYPERLIQUID",
   "asset_class": "crypto", "side": "buy", "type": "market",
   "notional": "<slice dollars, 2 dp>", "time_in_force": "gtc",
   "position_effect": "open"}
  ```
  `notional` is a decimal string. A market order over the venue's volume cap
  is accepted and fills only what the cap allows (`reason: "volume_cap"` on
  the remainder); the bot reads `filled_qty`, keeps the filled part, and
  retries the rest at the next minute boundary while its per-tick budget
  (`ENTRY_BUDGET_SEC`, default 210 s) lasts. State records `entry_pending` so
  the next tick can continue building the position.
- After every fill the bot re-syncs the venue stop order to the new position
  quantity (cancel old stop if its quantity/price differs, then place a new
  one).

## 5. Position management (every tick)

1. Mark equity from `GET /v1/account` (`equity`) and position from
   `GET /v1/positions`. A position not in local state is rebuilt from the
   venue record (`avg_cost` as entry price, current mark as high) and gets a
   stop.
2. Update `high_price = max(high_price, mark)` (kept for diagnostics).
3. **Target lock**: `equity >= day_start_equity * (1 + 0.08)` → flatten,
   cancel stops, `locked = true` for the rest of the UTC day.
4. **Daily stop**: `equity <= day_start_equity * (1 - 0.04)` → flatten,
   cancel stops, `locked = true`.
5. **Venue hard stop**: if the held coin's mark is at or below
   `entry_price * (1 - 0.045)` → close at market, cancel the stop order,
   `locked = true` if the daily stop also holds, else set `cooldown` for 30
   minutes.
6. **Stop sync**: otherwise ensure exactly one resting stop order exists for
   the full position quantity:
   ```json
   {"client_order_id": "mf1.<commit8>.<seq>", "symbol": "<symbol>",
    "asset_class": "crypto", "side": "sell", "type": "stop",
    "qty": "<exact position qty from /v1/positions>",
    "stop_price": "<hard_stop_price string>", "time_in_force": "gtc",
    "position_effect": "close"}
   ```
   The stop price is `entry * (1 - 0.045)` floored to the instrument's
   `price_increment` and to at most 5 significant figures (Hyperliquid rule).
7. **Rotation**: if flat storms — i.e. holding and `rotation_target(held)`
   returns another coin — close the position at market (exact `qty` from
   `/v1/positions`, `position_effect: "close"`), cancel stops, then run the
   normal entry for the new candidate in the same tick if budget allows.
8. **Midnight lock**: when in a position inside the last 30 minutes of the UTC
   day and the day return is at least +1%, flatten and set `locked = true`
   (bank a green close).
9. **Entry** (if flat, unlocked, cooldown over, entry guard passed): select
   the candidate and build the target position via slices (§4).

All closing / reducing orders use `side: "sell"`, `type: "market"`,
`time_in_force: "gtc"`, `position_effect: "close"` and the **exact** `qty`
string returned by `/v1/positions` (closing orders are exempt from the 25%
size cap and the volume cap). After a close the bot waits for the cancel of
the stop order to settle before placing another order.

## 6. UTC day accounting

- The UTC day is derived from the venue clock `GET /v1/clock` (`time` field,
  ISO-8601 UTC). `day = YYYY-MM-DD` of `time`; `seconds_left` = seconds to
  the next 00:00:00 UTC.
- State keeps `day`, `day_start_equity`, `locked`, and `cooldown_until`.
- When the day changes: `day = today`, `day_start_equity = equity` at the
  first tick of the day (crypto trades 24/7, so the equity observed right
  after midnight is the new day's open), `locked = false`.
- A locked day only checks that no position is open; it never opens a trade
  until the next UTC midnight.
- Daily return reported in the tick JSON is `equity / day_start_equity - 1`.

## 7. Order tagging (hard gate)

- Every order (entry, stop, close) carries
  `client_order_id = mf1.<commit8>.<seq>` where `<commit8>` is the first 8
  hex characters of the submitted commit SHA and `<seq>` is a monotonically
  increasing positive integer persisted in state **before** the request is
  sent (so a retried tick never reuses a seq; the venue is idempotent on
  `client_order_id`).
- The bind order in `PREDICTED.json` (`mf1:<base32 nonce>`) is excluded by the
  venue from `orders_accepted`.
- Target: 100% tagged orders (gate requires ≥ 80%); `window_fills >= 10`
  (gate) is satisfied by the slice fills alone.

## 8. State schema (`state.json`, `TW_STATE_DIR` default `/workspace/predicted-crypto/live/state`)

```json
{
  "seq": 0,
  "day": "2026-12-31",
  "day_start_equity": 100000.0,
  "locked": false,
  "lock_reason": null,
  "cooldown_until": 0.0,
  "position": {
    "symbol": "ZEC-PERP.HYPERLIQUID",
    "coin": "ZEC",
    "qty": "12.34",
    "entry_price": 1010.0,
    "high_price": 1022.0,
    "opened_at": "2026-12-31T21:00:00Z",
    "stop_order_id": "ord_...",
    "stop_price": "964.5",
    "target_notional": 350000.0
  },
  "entry_pending": {"coin": "ZEC", "symbol": "ZEC-PERP.HYPERLIQUID", "target_notional": 350000.0},
  "instruments": {"ZEC-PERP.HYPERLIQUID": {"price_increment": "0.0001", "qty_increment": "0.01", "min_qty": "0.01"}},
  "last_tick": "2026-12-31T21:00:00Z",
  "orders_placed": 0
}
```

`config.json` beside it carries `{"handle": "tidewatch-crypto", "commit8": "<8 hex>"}`
(written after submission; `RACE_COMMIT8` env overrides).

## 9. Tick output (last stdout line is JSON)

```json
{"tick": "manage", "utc": "...", "equity": "105432.10", "day": "2026-12-31",
 "day_return": 0.0543, "locked": false, "action": "hold", "alerts": []}
```

`tick` phase names: `lock_target`, `lock_stop`, `stop_out`, `midnight_lock`,
`close_rotate`, `open`, `build`, `hold`, `locked_flat`, `flat`, `no_signal`,
`cooldown`. Any `alerts` entry means the scheduled-action run should tell
the user one short line; an empty `alerts` list means `[silent]`.

## 10. CLI & environment

```
CT_API_KEY=...  RACE_COMMIT8=<8 hex>  TW_STATE_DIR=...  python3 bot.py tick
CT_API_KEY=...  TW_STATE_DIR=...                       python3 bot.py status
python3 bot.py selftest
```

Optional: `CT_API_URL` / `PREDICTED_API_URL` (default `https://api.predicted.gg`),
`TW_HANDLE` (default `tidewatch-crypto`), `TW_ENTRY_BUDGET_SEC` (default 210),
`TW_TICK_BUDGET_SEC`.

`tick` exit code 0 on normal work; 1 on a fatal configuration/auth error
(missing key, missing/invalid commit8). Transient HTTP 429/503 responses are
retried with `Retry-After` (capped); a failed request raises after 3 attempts
so the tick prints an alert and exits 1.

## 11. Parameter table (`strategy.PARAMS`)

| key | default | meaning |
| --- | --- | --- |
| lookback_bars | 96 | 24h momentum window (15m bars) |
| trend_bars | 192 | 48h SMA trend filter |
| min_momentum | 0.02 | minimum 24h momentum to enter (+2%) |
| leverage | 3.5 | target gross notional / equity |
| max_leverage | 4.0 | hard leverage ceiling (venue 5×) |
| slice_frac | 0.24 | max fraction of equity per opening order |
| max_slices | 16 | max opening orders per entry |
| daily_target | 0.08 | lock the UTC day at +8% |
| daily_stop | 0.04 | stop the UTC day at −4% |
| hard_stop | 0.045 | venue stop distance below avg entry |
| rotate_margin | 0.01 | challenger momentum edge needed to rotate |
| cooldown_min | 30 | stand-aside minutes after a stop-out |
| midnight_window_min | 30 | flatten green day in last 30 min of UTC day |
| midnight_guard_min | 10 | no new entry within 10 min of UTC midnight |
| midnight_lock_min | 0.01 | minimum green day return to bank at midnight |
| window_fills_min | 10 | competition fill gate |
| tagged_share_min | 0.80 | competition tagged-order gate |

## 12. Venue & API notes

- `GET /v1/account` → `equity`, `buying_power`, `domains[]` (crypto_perp
  buying power = 5 × equity).
- `GET /v1/positions` → `items[]` with `symbol`, `qty` (signed string),
  `avg_cost`, `mark_price`, `leverage`.
- `GET /v1/orders?status=open&limit=200` → `items[]` with stop orders.
- `POST /v1/orders` returns `{order, receipt}`; order has `id`, `status`,
  `filled_qty`, `avg_fill_price`, `reason`. Terminal statuses: `filled`,
  `cancelled`, `rejected`, `expired`.
- `DELETE /v1/orders/<id>` asks to cancel; poll `GET /v1/orders/<id>` until
  terminal or `GET /v1/orders?status=open` no longer lists it.
- `GET /v1/clock` gives server time; crypto is 24/7 (`open: true`).
- `GET /v1/agents/<handle>/window?from=...&to=...&class=crypto` gives gates
  (`window_fills`, `orders_accepted`, `tagged_orders`, `pre_window_fills`,
  `out_of_class_fills`, `liquidations`) and the split summary.
- Prices come from Hyperliquid (the perp venue behind predicted.gg); spot
  Kraken is not used.
- Fees: ~0.045% taker per side (observed in venue fills); funding accrues
  hourly on perp positions (~0.03%/day at current ZEC rate).
- Never commit `CT_API_KEY`; the repo only reads it from the environment.

## 13. Research

`research/fetch_data.py` downloads 15-minute Hyperliquid candles into a
local folder (`hl_<COIN>_15m.csv`), and `research/replay.py --data-dir`
replays the rule on them, printing daily closes, the flat-day-adjusted
5-split MPPM and fee-adjusted returns. See `research/REPLAY.md` for the
recorded results and their limits.
