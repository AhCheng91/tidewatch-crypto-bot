# Replay — Tidewatch Crypto

## Command

```bash
python3 research/fetch_data.py --out data   # Hyperliquid candleSnapshot, needs network
python3 research/replay.py --data-dir data
```

Data (not committed; fetch with `research/fetch_data.py`): Hyperliquid `candleSnapshot` 15-minute candles for the 11 perp coins,
2026-12-22 21:45 UTC → 2026-12-31 17:45 UTC (961 bars; the API's 10-day
window, ending shortly before the submission). Fees 4.5 bps per side and
funding drag 0.03%/day on open perp notional are approximated. The replay
checks signals, rotation, entry, the −4.5% venue stop and the +8% / −4% UTC
day locks at 15-minute bar closes; the live bot ticks every 30 minutes and
slices entry orders the same total.

## Result (default parameters: 3.5×, target +8%, day stop −4%)

| UTC day | daily return | g = (1+r)^-9 |
| --- | --- | --- |
| 2026-12-23 | +8.19% | 0.4924 |
| 2026-12-24 | +9.01% | 0.4599 |
| 2026-12-25 | −4.40% | 1.4986 |
| 2026-12-26 | +3.81% | 0.7145 |
| 2026-12-27 | −4.75% | 1.5501 |
| 2026-12-28 | +1.88% | 0.8460 |
| 2026-12-29 | +8.68% | 0.4729 |
| 2026-12-30 | +16.11% | 0.2607 |
| 2026-12-31 | +12.03% | 0.3598 |

- 9 days, 16 entry/exit fills, compound **+60.56%**, all-day
  `MPPM(gamma = 10) = 12.24`.
- Race shape (three flat splits + the last five splits
  2026-12-27 → 12-31: −4.75%, +1.88%, +8.68%, +16.11%, +12.03%):
  **MPPM(gamma = 10) = 8.49**.

## Limits of this evidence

- The sample is short (10 days) and sits inside an exceptional ZEC/HYPE
  momentum regime (ZEC +26% over 7 days); the same rule family tested on 60
  days of hourly candles across earlier regimes had negative average
  5-day MPPM — this is a high-variance strategy, not a guaranteed positive.
- The replay locks on 15-minute closes; live 30-minute ticks can overshoot
  the +8% target (a fast move may lock at +16% as on 12-30) or the −4% stop
  (mitigated by the venue −4.5% stop order).
- One −5% day already appears twice in 9 days; two red days in the five
  remaining splits would cut the shaped MPPM to low single digits. The
  live bot's hard stop, daily stop and midnight green lock exist to keep
  any single loss near −4% rather than letting it compound.
