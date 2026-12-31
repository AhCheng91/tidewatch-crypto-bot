"""Tidewatch Crypto — pure rule engine for the predicted-crypto-week-02 live race.

The strategy is a single-asset, long-only, 24/7 crypto momentum rider on liquid
Hyperliquid perpetuals listed on predicted.gg.  Every UTC day it ranks the
eleven perps by their rolling 24-hour price momentum, keeps only a coin that
is above its 48-hour simple moving average and has at least +2% momentum, and
puts on a volatility-sized long (default 3.5x equity) built from 24%-of-equity
slices so each order stays inside the venue's 25% size cap.  A venue-side stop
sits 4.5% below entry.  The day is *locked* the moment equity reaches +8% over
the UTC day open (or falls 4% and the day is stopped): everything is flattened
and the bot stays in cash until the next UTC midnight, so the daily split that
MPPM(gamma=10) scores is fixed once locked.  Every order carries
``mf1.<commit8>.<n>``.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
import math
import re

SLUG = "predicted-crypto-week-02"
ASSET_CLASS = "crypto"
PERP_SUFFIX = "-PERP.HYPERLIQUID"

# Ordered universe: the eleven crypto perpetuals listed on predicted.gg that
# are tradable 24/7 (asset_class "crypto", venue HYPERLIQUID).
COINS = ("ZEC", "HYPE", "NEAR", "BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AAVE", "UNI")
PERP_SYMBOLS = tuple(c + PERP_SUFFIX for c in COINS)

# Signal timeframe: 15-minute candles.  96 bars = 24 hours, 192 bars = 48 hours.
BAR_MINUTES = 15

PARAMS = {
    "lookback_bars": 96,        # 24h momentum window
    "trend_bars": 192,          # 48h SMA trend filter
    "min_momentum": 0.02,       # require +2% 24h momentum to enter
    "leverage": 3.5,            # target gross notional / equity
    "max_leverage": 4.0,        # hard ceiling under the venue's 5x buying power
    "slice_frac": 0.24,         # max fraction of equity per opening order (< 25% cap)
    "max_slices": 16,           # cap on the number of opening orders per entry
    "daily_target": 0.08,       # lock the day at +8% over the UTC day open
    "daily_stop": 0.04,         # stop the day at -4% under the UTC day open
    "hard_stop": 0.045,         # venue stop 4.5% below weighted average entry
    "rotate_margin": 0.01,      # challenger must beat held momentum by 1pp
    "cooldown_min": 30,         # minutes to stand aside after a venue stop-out
    "midnight_window_min": 30,  # flatten a green day in the last 30 minutes
    "midnight_guard_min": 10,   # never open a fresh position this close to midnight
    "midnight_lock_min": 0.01,  # ...when the day is at least +1% in the green
    "window_fills_min": 10,
    "tagged_share_min": 0.80,
}

_COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def merge_params(params=None):
    """Return a fresh PARAMS dict with any overrides from ``params`` applied."""
    out = dict(PARAMS)
    if params:
        for k, v in params.items():
            if k in out and v is not None:
                out[k] = v
    return out


def symbol_for(coin):
    """'ZEC' -> 'ZEC-PERP.HYPERLIQUID'."""
    return f"{coin}{PERP_SUFFIX}"


def coin_from_symbol(symbol):
    """'ZEC-PERP.HYPERLIQUID' -> 'ZEC'; returns None for a non-universe symbol."""
    s = str(symbol or "")
    if s.endswith(PERP_SUFFIX):
        coin = s[: -len(PERP_SUFFIX)]
        if coin in COINS:
            return coin
    return None


def momentum(closes, lookback_bars=96):
    """Simple pct change over the last ``lookback_bars`` bars, or None if too short."""
    if not closes or len(closes) <= lookback_bars:
        return None
    base = closes[-1 - lookback_bars]
    if base is None or not math.isfinite(base) or base <= 0:
        return None
    last = closes[-1]
    if not math.isfinite(last) or last <= 0:
        return None
    return last / base - 1.0


def sma(closes, n):
    """Mean of the last ``n`` closes, or None if there are fewer than n."""
    if not closes or len(closes) < n or n <= 0:
        return None
    window = closes[-n:]
    return sum(window) / float(n)


def trend_ok(closes, trend_bars=192):
    """True when the last close is above the 48-hour simple moving average."""
    avg = sma(closes, trend_bars)
    if avg is None or avg <= 0:
        return False
    return closes[-1] > avg


def evaluate_coin(coin, closes, params=None):
    """Return a signal dict for one coin, or None when its history is too short."""
    p = merge_params(params)
    if coin not in COINS or not closes:
        return None
    mom = momentum(closes, int(p["lookback_bars"]))
    if mom is None:
        return None
    return {
        "coin": coin,
        "symbol": symbol_for(coin),
        "price": float(closes[-1]),
        "momentum": float(mom),
        "trend_ok": bool(trend_ok(closes, int(p["trend_bars"]))),
    }


def rank_coins(series, params=None):
    """Rank coins with a computable momentum, strongest first (ties by name)."""
    p = merge_params(params)
    rows = []
    for coin in COINS:
        closes = series.get(coin)
        sig = evaluate_coin(coin, closes, p)
        if sig is not None:
            rows.append(sig)
    rows.sort(key=lambda r: (-r["momentum"], r["coin"]))
    return rows


def select_candidate(series, params=None):
    """Strongest coin that passes the momentum floor and the 48h trend filter."""
    p = merge_params(params)
    for sig in rank_coins(series, p):
        if sig["momentum"] >= float(p["min_momentum"]) and sig["trend_ok"]:
            return sig
    return None


def rotation_target(held_coin, series, params=None):
    """Return the candidate a held position should rotate into, or None.

    Rotate only when another coin is the best passing candidate, its momentum
    beats the held coin's momentum by at least ``rotate_margin``, or the held
    coin has lost its momentum floor / trend.  Holding the same coin returns
    None.  A held coin with no usable signal is abandoned for any candidate.
    """
    p = merge_params(params)
    cand = select_candidate(series, p)
    if cand is None or cand["coin"] == held_coin:
        return None
    held_sig = evaluate_coin(held_coin, series.get(held_coin), p) if held_coin in COINS else None
    if held_sig is None:
        return cand
    held_mom = held_sig["momentum"]
    if held_mom < float(p["min_momentum"]) or not held_sig["trend_ok"]:
        return cand
    if cand["momentum"] - held_mom >= float(p["rotate_margin"]):
        return cand
    return None


def target_notional(equity, params=None):
    """Desired gross long notional for a fresh entry."""
    p = merge_params(params)
    if equity is None or not math.isfinite(equity) or equity <= 0:
        return 0.0
    lev = min(float(p["leverage"]), float(p["max_leverage"]))
    if lev <= 0:
        return 0.0
    return float(equity) * lev


def plan_slices(target, equity, params=None):
    """Split ``target`` notional into alternating opening orders.

    Each slice is at most ``slice_frac * equity`` (default 24%, inside the
    venue's 25% per-order cap); at most ``max_slices`` orders are planned.
    Returns a list of positive float notionals summing (up to rounding) to
    min(target, max_slices * slice_frac * equity).
    """
    p = merge_params(params)
    if target is None or equity is None or not math.isfinite(target) or not math.isfinite(equity):
        return []
    if target <= 0 or equity <= 0:
        return []
    cap = float(p["slice_frac"]) * float(equity)
    if cap <= 0:
        return []
    out = []
    remaining = float(target)
    for _ in range(int(p["max_slices"])):
        if remaining <= 1e-6:
            break
        piece = min(cap, remaining)
        out.append(piece)
        remaining -= piece
    return out


def _dec(x):
    return Decimal(str(x))


def floor_qty(notional, price, qty_increment, min_qty):
    """Convert a dollar notional to a venue quantity string, rounded down.

    Returns "0" when the result is below ``min_qty`` or inputs are not positive.
    """
    try:
        n = _dec(notional)
        px = _dec(price)
        inc = _dec(qty_increment)
        mn = _dec(min_qty)
    except Exception:
        return "0"
    if n <= 0 or px <= 0 or inc <= 0:
        return "0"
    units = n / px
    steps = (units / inc).to_integral_value(rounding=ROUND_DOWN)
    qty = steps * inc
    if qty <= 0 or qty < mn:
        return "0"
    decimals = max(0, -inc.as_tuple().exponent)
    return f"{qty:.{decimals}f}"


def _sig_step(value):
    """Largest power-of-ten step that keeps ``value`` to at most 5 significant digits."""
    v = abs(float(value))
    if v <= 0 or not math.isfinite(v):
        return Decimal("1")
    if v >= 1.0:
        digits = len(str(int(v)))
        if float(int(v)) == v and digits > 5:
            return Decimal(1).scaleb(digits - 5)
        allowed = max(0, 5 - digits)
        return Decimal(1).scaleb(-allowed)
    # v < 1: find the first significant decimal place
    exp = math.floor(math.log10(v))  # e.g. -1 for 0.7, -3 for 0.004
    allowed = -exp + 4
    return Decimal(1).scaleb(-allowed)


def hl_price(price, increment="0.0001", sig=5):
    """Floor ``price`` to a predicted.gg/Hyperliquid-valid price as a string.

    The price respects the instrument's ``price_increment`` and the Hyperliquid
    rule of at most five significant figures (or a whole number).  Rounding is
    always downward so a long's stop is never looser than requested in ticks.
    """
    try:
        inc = _dec(increment)
        p = _dec(price)
    except Exception:
        return "0"
    if p <= 0 or inc <= 0:
        return "0"
    p = (p / inc).to_integral_value(rounding=ROUND_DOWN) * inc
    if sig and sig > 0:
        if p >= 1 and p == int(p):
            pass  # whole numbers always pass
        else:
            step = _sig_step(float(p))
            if sig != 5:
                step = Decimal(1).scaleb(math.floor(math.log10(float(p))) - (sig - 1)) if p >= 1 else step
            if step > inc:
                p = (p / step).to_integral_value(rounding=ROUND_DOWN) * step
    decimals = max(0, -inc.as_tuple().exponent)
    text = f"{p:.{max(decimals, 12)}f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def hard_stop_price(entry_price, increment="0.0001", params=None):
    """Venue stop price for a long entered at ``entry_price`` (rounded down)."""
    p = merge_params(params)
    raw = float(entry_price) * (1.0 - float(p["hard_stop"]))
    return hl_price(raw, increment)


def day_return(equity, day_start_equity):
    """Fractional equity change since the UTC day open (0.0 on bad inputs)."""
    if equity is None or day_start_equity is None:
        return 0.0
    try:
        a = float(equity)
        b = float(day_start_equity)
    except Exception:
        return 0.0
    if b <= 0 or not math.isfinite(a) or not math.isfinite(b):
        return 0.0
    return a / b - 1.0


def daily_target_equity(day_start_equity, params=None):
    p = merge_params(params)
    return float(day_start_equity) * (1.0 + float(p["daily_target"]))


def daily_stop_equity(day_start_equity, params=None):
    p = merge_params(params)
    return float(day_start_equity) * (1.0 - float(p["daily_stop"]))


def should_lock_target(equity, day_start_equity, params=None):
    """True once the UTC day is up at least ``daily_target``."""
    p = merge_params(params)
    return day_return(equity, day_start_equity) >= float(p["daily_target"]) - 1e-12


def should_stop_day(equity, day_start_equity, params=None):
    """True once the UTC day is down at least ``daily_stop``."""
    p = merge_params(params)
    return day_return(equity, day_start_equity) <= -float(p["daily_stop"]) + 1e-12


def midnight_lock_due(seconds_left, equity, day_start_equity, in_position, params=None):
    """Flatten a green day inside the last ``midnight_window_min`` before UTC midnight."""
    p = merge_params(params)
    if not in_position or seconds_left is None:
        return False
    if seconds_left <= 0 or seconds_left > float(p["midnight_window_min"]) * 60.0:
        return False
    return day_return(equity, day_start_equity) >= float(p["midnight_lock_min"])


def entry_allowed(seconds_left, params=None):
    """No fresh entries inside the last ``midnight_guard_min`` before UTC midnight."""
    p = merge_params(params)
    if seconds_left is None:
        return False
    return float(seconds_left) > float(p["midnight_guard_min"]) * 60.0


def order_tag(commit8, seq):
    """Build the repo-to-tape client_order_id ``mf1.<commit8>.<n>``."""
    c = str(commit8 or "").lower()
    if not _COMMIT8_RE.fullmatch(c):
        raise ValueError("commit8 must be exactly 8 lowercase hex characters")
    n = int(seq)
    if n < 1:
        raise ValueError("seq must be >= 1")
    return f"mf1.{c}.{n}"


def is_valid_tag(commit8, tag):
    """True when ``tag`` is ``mf1.<commit8>.<positive integer>``."""
    c = str(commit8 or "").lower()
    if not _COMMIT8_RE.fullmatch(c):
        return False
    return re.fullmatch(r"mf1\." + c + r"\.[1-9][0-9]*", str(tag or "")) is not None


def mppm_gamma10(daily_returns, gamma=10.0, periods_per_year=365.0):
    """Annualized MPPM(gamma) over a list of daily fractional returns (rf = 0).

    MPPM = (periods / (1 - gamma)) * ln( (1/T) * sum_t (1 + r_t)^(1 - gamma) )
    A ruin split (1 + r <= 0) returns -100.0, the competition floor.
    """
    rs = list(daily_returns)
    if not rs:
        return 0.0
    total = 0.0
    for r in rs:
        if 1.0 + float(r) <= 0:
            return -100.0
        total += (1.0 + float(r)) ** (1.0 - float(gamma))
    avg = total / len(rs)
    if avg <= 0:
        return -100.0
    return (periods_per_year / (1.0 - float(gamma))) * math.log(avg)


def compound_return(daily_returns):
    """Cumulative product of (1 + r_t) minus one."""
    out = 1.0
    for r in daily_returns:
        out *= 1.0 + float(r)
    return out - 1.0
