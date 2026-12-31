"""Tidewatch Crypto — pure signal, sizing, stop, lock and order-tag maths.

Standard library only; no network and no file I/O. Imported by ``bot.py`` and
``research/replay.py`` and exercised directly by ``tests/test_strategy.py``.
"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_FLOOR

COINS = ["ZEC", "HYPE", "NEAR", "BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AAVE", "UNI"]

PERP_SYMBOLS = [f"{c}-PERP.HYPERLIQUID" for c in COINS]

# A held coin is abandoned once its 24h momentum slips below this floor.
MOMENTUM_FLOOR = -0.02

PARAMS = {
    "lookback_bars": 96,
    "trend_bars": 192,
    "min_momentum": 0.02,
    "leverage": 3.5,
    "max_leverage": 4.0,
    "slice_frac": 0.24,
    "max_slices": 16,
    "daily_target": 0.08,
    "daily_stop": 0.04,
    "hard_stop": 0.045,
    "rotate_margin": 0.01,
    "cooldown_min": 30,
    "midnight_window_min": 30,
    "midnight_guard_min": 10,
    "midnight_lock_min": 0.01,
    "window_fills_min": 10,
    "tagged_share_min": 0.80,
}


def merge_params(params=None):
    """Return a full parameter dict with ``params`` overlaid on ``PARAMS``."""
    out = dict(PARAMS)
    if params:
        out.update(params)
    return out


def symbol_for(coin):
    return f"{coin}-PERP.HYPERLIQUID"


def coin_from_symbol(symbol):
    if not isinstance(symbol, str) or not symbol.endswith("-PERP.HYPERLIQUID"):
        return None
    coin = symbol[: -len("-PERP.HYPERLIQUID")]
    return coin if coin in COINS else None


def momentum(closes, lookback=96):
    """24h (``lookback`` bars) rolling momentum of ``closes``, or None if short."""
    if len(closes) < lookback + 1:
        return None
    base = closes[-1 - lookback]
    if base == 0:
        return None
    return closes[-1] / base - 1.0


def trend_ok(closes, trend_bars=192):
    """True when the last close is above the ``trend_bars`` simple moving average."""
    if len(closes) < trend_bars:
        return False
    window = closes[-trend_bars:]
    return closes[-1] > (sum(window) / len(window))


def select_candidate(series, params=None):
    """Strongest momentum coin with momentum >= min_momentum and trend_ok."""
    p = merge_params(params)
    best = None
    for coin in COINS:
        closes = series.get(coin)
        if not closes:
            continue
        mom = momentum(closes, int(p["lookback_bars"]))
        if mom is None or mom < float(p["min_momentum"]):
            continue
        if not trend_ok(closes, int(p["trend_bars"])):
            continue
        if best is None or mom > best["momentum"] or (mom == best["momentum"] and coin < best["coin"]):
            best = {"coin": coin, "symbol": symbol_for(coin), "momentum": mom, "trend_ok": True}
    return best


def rank_coins(series, params=None):
    """Every coin with a computable momentum, sorted by momentum descending."""
    p = merge_params(params)
    ranked = []
    for coin, closes in series.items():
        mom = momentum(closes, int(p["lookback_bars"]))
        if mom is None:
            continue
        ranked.append({
            "coin": coin,
            "symbol": symbol_for(coin),
            "momentum": mom,
            "trend_ok": trend_ok(closes, int(p["trend_bars"])),
        })
    ranked.sort(key=lambda r: (-r["momentum"], r["coin"]))
    return ranked


def rotation_target(held_coin, series, params=None):
    """Return the challenger to rotate into, or None to keep the holding."""
    p = merge_params(params)
    cand = select_candidate(series, p)
    if cand is None or cand["coin"] == held_coin:
        return None
    held_closes = series.get(held_coin)
    if not held_closes:
        return cand
    held_mom = momentum(held_closes, int(p["lookback_bars"]))
    held_trend = trend_ok(held_closes, int(p["trend_bars"]))
    lost = (held_mom is None or held_mom < MOMENTUM_FLOOR) or (not held_trend)
    edge = held_mom is not None and (cand["momentum"] - held_mom) >= float(p["rotate_margin"])
    if lost or edge:
        return cand
    return None


def target_notional(equity, params=None):
    p = merge_params(params)
    lev = min(float(p["leverage"]), float(p["max_leverage"]))
    return max(0.0, equity) * lev


def plan_slices(target, equity, params=None):
    """Split ``target`` notional into at-most-``slice_frac``-of-equity slices."""
    p = merge_params(params)
    if target <= 0 or equity <= 0:
        return []
    cap = float(p["slice_frac"]) * equity
    max_slices = int(p["max_slices"])
    slices = []
    remaining = target
    for _ in range(max_slices):
        if remaining <= 1e-9:
            break
        s = min(remaining, cap)
        slices.append(s)
        remaining -= s
    return slices


def _increment_decimals(inc_str):
    if "." in inc_str:
        return len(inc_str.split(".")[-1])
    return 0


def floor_qty(notional, price, qty_increment, min_qty):
    """Quantity from ``notional``/``price``, floored to the increment, or "0" below min_qty."""
    if notional <= 0 or price <= 0:
        return "0"
    inc = Decimal(qty_increment)
    mn = Decimal(min_qty)
    raw = Decimal(str(notional)) / Decimal(str(price))
    qty = (raw / inc).to_integral_value(rounding=ROUND_FLOOR) * inc
    if qty < mn:
        return "0"
    return format(qty, f".{_increment_decimals(qty_increment)}f")


def _floor_sig(v, sig):
    """Floor a positive Decimal to ``sig`` significant figures."""
    if v == 0:
        return v
    quantum = Decimal(1).scaleb(v.adjusted() - sig + 1)
    return (v / quantum).to_integral_value(rounding=ROUND_FLOOR) * quantum


def _fmt_price(v):
    s = format(v, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def hl_price(price, price_increment):
    """Hyperliquid price string: floor to increment, then to 5 significant figures."""
    inc = Decimal(price_increment)
    v = (Decimal(str(price)) / inc).to_integral_value(rounding=ROUND_FLOOR) * inc
    v = _floor_sig(v, 5)
    return _fmt_price(v)


def hard_stop_price(entry, price_increment, params=None):
    p = merge_params(params)
    stop = entry * (1.0 - float(p["hard_stop"]))
    return hl_price(stop, price_increment)


def day_return(equity, day_start):
    if day_start == 0:
        return 0.0
    return equity / day_start - 1.0


def daily_target_equity(equity, params=None):
    p = merge_params(params)
    return equity * (1.0 + float(p["daily_target"]))


def daily_stop_equity(equity, params=None):
    p = merge_params(params)
    return equity * (1.0 - float(p["daily_stop"]))


def should_lock_target(equity, day_start, params=None):
    p = merge_params(params)
    return equity >= day_start * (1.0 + float(p["daily_target"]))


def should_stop_day(equity, day_start, params=None):
    p = merge_params(params)
    return equity <= day_start * (1.0 - float(p["daily_stop"]))


def midnight_lock_due(seconds_left, equity, day_start, has_position, params=None):
    p = merge_params(params)
    if not has_position:
        return False
    if seconds_left is None or seconds_left > float(p["midnight_window_min"]) * 60:
        return False
    return day_return(equity, day_start) >= float(p["midnight_lock_min"])


def entry_allowed(seconds_left, params=None):
    p = merge_params(params)
    if seconds_left is None:
        return False
    return seconds_left > float(p["midnight_guard_min"]) * 60


def order_tag(commit8, seq):
    if not isinstance(commit8, str) or not re.fullmatch(r"[0-9a-fA-F]{8}", commit8):
        raise ValueError("commit8 must be exactly 8 hex characters")
    if not isinstance(seq, int) or seq < 1:
        raise ValueError("seq must be a positive integer")
    return f"mf1.{commit8.lower()}.{seq}"


def is_valid_tag(commit8, tag):
    if not isinstance(tag, str):
        return False
    parts = tag.split(".")
    if len(parts) != 3 or parts[0] != "mf1":
        return False
    if parts[1].lower() != commit8.lower():
        return False
    if not parts[2].isdigit() or int(parts[2]) < 1:
        return False
    return True


def mppm_gamma10(returns):
    """Modified performance measure, gamma = 10; a ruin (r <= -1) scores -100."""
    if not returns:
        return 0.0
    for r in returns:
        if 1.0 + r <= 0.0:
            return -100.0
    avg = sum((1.0 + r) ** -9.0 for r in returns) / len(returns)
    return avg ** (-1.0 / 9.0) - 1.0


def compound_return(returns):
    prod = 1.0
    for r in returns:
        prod *= (1.0 + r)
    return prod - 1.0
