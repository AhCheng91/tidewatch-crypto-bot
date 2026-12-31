#!/usr/bin/env python3
"""Replay the Tidewatch rules on stored 15-minute Hyperliquid candles.

Usage:
    python3 research/replay.py --data-dir data [--lev 3.5] [--target 0.08]

Input: one CSV per coin ``hl_<COIN>_15m.csv`` with columns
``t,o,h,l,c,v,n`` (Hyperliquid candleSnapshot format, t in milliseconds).
The replay applies the same signal, slicing, stop and daily-lock rules as
bot.py at 15-minute bar closes, charging 4.5 bps per side on traded notional
and applying funding drag of 3 bps/day on open perp notional.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as S  # noqa: E402

FEE = 0.00045
FUNDING_PER_DAY = 0.0003


def load(data_dir, coin, freq="15m"):
    path = os.path.join(data_dir, f"hl_{coin}_{freq}.csv")
    rows = list(csv.DictReader(open(path)))
    t = [int(r["t"]) // 1000 for r in rows]
    close = [float(r["c"]) for r in rows]
    low = [float(r["l"]) for r in rows]
    return t, close, low


def build(data_dir, freq="15m"):
    data = {c: load(data_dir, c, freq) for c in S.COINS}
    t = data[S.COINS[0]][0]
    idx = {coin: {tt: i for i, tt in enumerate(data[coin][0])} for coin in S.COINS}
    closes = {c: [] for c in S.COINS}
    lows = {c: [] for c in S.COINS}
    for i, tt in enumerate(t):
        for c in S.COINS:
            j = idx[c].get(tt)
            if j is None:
                closes[c].append(closes[c][-1] if closes[c] else float("nan"))
                lows[c].append(lows[c][-1] if lows[c] else float("nan"))
            else:
                closes[c].append(data[c][1][j])
                lows[c].append(data[c][2][j])
    return t, closes, lows


def replay(t, closes, lows, params=None, start=0, fee=FEE):
    p = S.merge_params(params)
    n = len(t)
    days = [datetime.fromtimestamp(x, timezone.utc).strftime("%Y-%m-%d") for x in t]
    equity = 1.0
    cash = 1.0
    pos = None  # dict coin, qty, entry, high
    day = None
    day_start = 1.0
    locked = False
    cooldown_until = 0
    daily = []
    fills = 0
    prev_close = 1.0
    for i in range(max(start, int(p["trend_bars"]) + 5), n):
        tt = t[i]
        new_day = days[i] != day
        # mark to close
        value = cash + (pos["qty"] * closes[pos["coin"]][i] if pos else 0.0)
        if new_day:
            day = days[i]
            day_start = prev_close
            locked = False
        eq = value
        # hard stop on low
        if pos and not locked:
            stop_px = pos["entry"] * (1.0 - float(p["hard_stop"]))
            lo = lows[pos["coin"]][i]
            if lo <= stop_px:
                px = closes[pos["coin"]][i] if closes[pos["coin"]][i] < stop_px else stop_px
                value = cash + pos["qty"] * px
                cash = value - pos["qty"] * px * fee
                eq = cash
                pos = None
                fills += 1
                cooldown_until = tt + float(p["cooldown_min"]) * 60
        # locks
        if not locked and (S.should_lock_target(eq, day_start, p) or S.should_stop_day(eq, day_start, p)):
            if pos:
                c = pos["coin"]
                value = cash + pos["qty"] * closes[c][i]
                cash = value - pos["qty"] * closes[c][i] * fee
                eq = cash
                pos = None
                fills += 1
            locked = True
        if not locked:
            series = {c: closes[c][: i + 1] for c in S.COINS}
            if pos:
                target = S.rotation_target(pos["coin"], series, p)
                if target is not None:
                    c = pos["coin"]
                    value = cash + pos["qty"] * closes[c][i]
                    cash = value - pos["qty"] * closes[c][i] * fee
                    eq = cash
                    pos = None
                    fills += 1
                else:
                    # funding drag
                    cash -= pos["qty"] * closes[pos["coin"]][i] * (FUNDING_PER_DAY / 96.0)
            if pos is None:
                cand = S.select_candidate(series, p)
                if cand is not None and tt >= cooldown_until:
                    px = closes[cand["coin"]][i]
                    target = S.target_notional(eq, p)
                    notional = min(target, float(p["slice_frac"]) * eq * 1.0)
                    # the replay opens the full target in one bar (the bot slices
                    # the same total over several orders within the tick)
                    qty = target / px
                    cash = eq - qty * px - target * fee
                    pos = {"coin": cand["coin"], "qty": qty, "entry": px, "high": px}
                    fills += 1
        prev_close = eq
        if i == n - 1 or days[i + 1] != day:
            daily.append((day, eq / day_start - 1.0))
    return daily, fills


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--lev", type=float, default=S.PARAMS["leverage"])
    ap.add_argument("--target", type=float, default=S.PARAMS["daily_target"])
    ap.add_argument("--stop", type=float, default=S.PARAMS["daily_stop"])
    ap.add_argument("--freq", default="15m")
    args = ap.parse_args()
    t, closes, lows = build(args.data_dir, args.freq)
    p = S.merge_params({"leverage": args.lev, "daily_target": args.target, "daily_stop": args.stop})
    daily, fills = replay(t, closes, lows, p)
    rs = [r for _, r in daily]
    print(f"bars={len(t)} days={len(daily)} fills={fills}")
    print("daily returns:")
    for d, r in daily:
        g = (1 + r) ** -9 if 1 + r > 0 else float("inf")
        print(f"  {d}: {r*100:+6.2f}%   g={g:.4f}")
    print(f"compound={S.compound_return(rs)*100:+.2f}%  mppm_gamma10(all days)={S.mppm_gamma10(rs):.3f}")
    # the race shape: 3 flat splits + the last 5 splits
    if len(rs) >= 5:
        last5 = rs[-5:]
        shaped = [0.0, 0.0, 0.0] + last5
        print("last 5 splits:", " ".join(f"{x*100:+.2f}%" for x in last5))
        print(f"flat-3 + last-5 MPPM(gamma10) = {S.mppm_gamma10(shaped):.3f}")


if __name__ == "__main__":
    main()
