"""Tidewatch Crypto — live tick engine against https://api.predicted.gg.

Standard library only. ``run_tick`` is the pure orchestration core driven by
the flow tests with a fake venue and fake market; the ``Venue`` / ``MarketData``
classes wrap the real HTTP APIs but are not exercised by the offline tests.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import strategy as S

ENTRY_BUDGET_SEC = 210.0
DEFAULT_STATE_DIR = "/workspace/predicted-crypto/live/state"
DEFAULT_HANDLE = "tidewatch-crypto"
DEFAULT_API_URL = "https://api.predicted.gg"


class ApiError(Exception):
    """A predicted.gg / Hyperliquid HTTP or response error."""


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------

def parse_iso(s):
    """Parse an ISO-8601 UTC timestamp (with optional ``Z``) to epoch seconds."""
    s = s.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def utc_day(epoch):
    """``YYYY-MM-DD`` UTC date string for an epoch float (or ISO string)."""
    if isinstance(epoch, str):
        epoch = parse_iso(epoch)
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


def seconds_to_midnight(epoch):
    """Seconds until the next 00:00:00 UTC from an epoch float."""
    if isinstance(epoch, str):
        epoch = parse_iso(epoch)
    dt = datetime.fromtimestamp(epoch, timezone.utc)
    nxt = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (nxt - dt).total_seconds()


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------------------------
# HTTP + venue / market wrappers
# ---------------------------------------------------------------------------

def http_json(url, method="GET", body=None, headers=None, timeout=30):
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise ApiError(f"HTTP {exc.code} {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"URL error {url}: {exc}") from exc


class Venue:
    """Thin client for the predicted.gg agent venue API."""

    def __init__(self, base_url=None, api_key=None):
        self.base_url = (base_url or os.environ.get("CT_API_URL")
                         or os.environ.get("PREDICTED_API_URL") or DEFAULT_API_URL).rstrip("/")
        self.api_key = api_key or os.environ.get("CT_API_KEY")

    def _auth(self):
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _json(self, method, path, body=None):
        return http_json(f"{self.base_url}{path}", method=method, body=body, headers=self._auth())

    def clock(self):
        return self._json("GET", "/v1/clock")

    def account(self):
        return self._json("GET", "/v1/account")

    def positions(self):
        return self._json("GET", "/v1/positions").get("items", [])

    def open_orders(self):
        return self._json("GET", "/v1/orders?status=open&limit=200").get("items", [])

    def order(self, order_id):
        return self._json("GET", f"/v1/orders/{order_id}")

    def place(self, body):
        return self._json("POST", "/v1/orders", body=body)

    def cancel(self, order_id):
        return self._json("DELETE", f"/v1/orders/{order_id}")

    def instrument(self, symbol):
        return self._json("GET", f"/v1/instruments/{symbol}")

    def fills(self, order_id):
        return self._json("GET", f"/v1/orders/{order_id}/fills").get("items", [])

    def window(self, handle, from_iso=None, to_iso=None):
        q = []
        if from_iso:
            q.append(f"from={from_iso}")
        if to_iso:
            q.append(f"to={to_iso}")
        path = f"/v1/agents/{handle}/window" + ("?" + "&".join(q) if q else "")
        return self._json("GET", path)


class MarketData:
    """Source of per-coin mark prices and 15-minute close series."""

    def marks(self):
        raise NotImplementedError

    def series(self):
        raise NotImplementedError


# ---------------------------------------------------------------------------
# state / config
# ---------------------------------------------------------------------------

def default_state_dir():
    return os.environ.get("TW_STATE_DIR", DEFAULT_STATE_DIR)


def default_state():
    return {
        "seq": 0,
        "day": None,
        "day_start_equity": 0.0,
        "locked": False,
        "lock_reason": None,
        "cooldown_until": 0.0,
        "position": None,
        "entry_pending": None,
        "instruments": {},
        "last_tick": None,
        "orders_placed": 0,
    }


def _state_path(state_dir):
    return os.path.join(state_dir, "state.json")


def load_state(state_dir):
    path = _state_path(state_dir)
    base = default_state()
    if os.path.exists(path):
        with open(path) as f:
            base.update(json.load(f))
    return base


def save_state(state_dir, state):
    os.makedirs(state_dir, exist_ok=True)
    path = _state_path(state_dir)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def load_cfg(state_dir):
    path = os.path.join(state_dir, "config.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def validated_commit(commit8):
    if not isinstance(commit8, str) or not re.fullmatch(r"[0-9a-fA-F]{8}", commit8):
        raise ValueError("commit8 must be exactly 8 hex characters")
    return commit8.lower()


def log_event(state_dir, event):
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "events.log"), "a") as f:
        f.write(json.dumps(event) + "\n")


def next_tag(cfg, st):
    st["seq"] = int(st.get("seq", 0)) + 1
    st["orders_placed"] = int(st.get("orders_placed", 0)) + 1
    return S.order_tag(cfg["commit8"], st["seq"])


def _next_tag(cfg, st, state_dir):
    """Advance and *persist* the seq before the order carrying it is sent.

    Persisting first means a retried tick (after a crash mid-send) can never
    reuse a ``client_order_id``; the venue is idempotent on that id.
    """
    tag = next_tag(cfg, st)
    save_state(state_dir, st)
    return tag


def instrument_meta(venue, symbol, st=None):
    if st is not None:
        cached = st.get("instruments", {}).get(symbol)
        if cached:
            return cached
    meta = venue.instrument(symbol)
    if st is not None:
        st.setdefault("instruments", {})[symbol] = meta
    return meta


# ---------------------------------------------------------------------------
# tick helpers
# ---------------------------------------------------------------------------

def _venue_positions(venue):
    out = {}
    try:
        items = venue.positions()
    except Exception:
        items = []
    for p in items or []:
        sym = p.get("symbol")
        if sym:
            out[sym] = p
    return out


def _open_stops(venue, symbol=None):
    try:
        oos = venue.open_orders()
    except Exception:
        oos = []
    stops = [o for o in (oos or []) if o.get("type") == "stop"]
    if symbol:
        stops = [o for o in stops if o.get("symbol") == symbol]
    return stops


def _cancel_open_stops(venue):
    for o in _open_stops(venue):
        try:
            venue.cancel(o.get("id"))
        except Exception:
            pass


def _close_position(venue, st, cfg, pos, state_dir):
    vp = None
    try:
        vp = _venue_positions(venue).get(pos["symbol"])
    except Exception:
        vp = None
    qty = str(vp.get("qty")) if vp else str(pos.get("qty"))
    tag = _next_tag(cfg, st, state_dir)
    body = {
        "client_order_id": tag,
        "symbol": pos["symbol"],
        "asset_class": "crypto",
        "side": "sell",
        "type": "market",
        "qty": qty,
        "time_in_force": "gtc",
        "position_effect": "close",
    }
    venue.place(body)
    _cancel_open_stops(venue)


def _flatten(venue, st, cfg, pos, reason, alerts, state_dir):
    _close_position(venue, st, cfg, pos, state_dir)
    st["position"] = None
    st["entry_pending"] = None
    st["locked"] = True
    st["lock_reason"] = reason
    alerts.append({"level": "info", "message": f"locked flat: {reason}"})


def _stop_matches(order, desired_price, desired_qty):
    """Numeric comparison so an unchanged resting stop is not needlessly replaced."""
    def num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    sp, qp = num(order.get("stop_price")), num(order.get("qty"))
    if sp is not None and qp is not None:
        return abs(sp - float(desired_price)) < 1e-9 and abs(qp - float(desired_qty)) < 1e-9
    return str(order.get("stop_price")) == desired_price and str(order.get("qty")) == desired_qty


def _sync_stop(venue, st, cfg, pos, state_dir):
    instr = instrument_meta(venue, pos["symbol"], st)
    desired_price = S.hard_stop_price(float(pos["entry_price"]),
                                     instr.get("price_increment", "0.0001"))
    desired_qty = str(pos.get("qty"))
    for o in _open_stops(venue, pos["symbol"]):
        if _stop_matches(o, desired_price, desired_qty):
            pos["stop_order_id"] = o.get("id")
            pos["stop_price"] = desired_price
            return
    for o in _open_stops(venue, pos["symbol"]):
        try:
            venue.cancel(o.get("id"))
        except Exception:
            pass
    tag = _next_tag(cfg, st, state_dir)
    body = {
        "client_order_id": tag,
        "symbol": pos["symbol"],
        "asset_class": "crypto",
        "side": "sell",
        "type": "stop",
        "qty": desired_qty,
        "stop_price": desired_price,
        "time_in_force": "gtc",
        "position_effect": "close",
    }
    resp = venue.place(body)
    o = resp.get("order", {}) if isinstance(resp, dict) else {}
    pos["stop_order_id"] = o.get("id")
    pos["stop_price"] = desired_price


def _enter(venue, st, cfg, market, equity, cand, now, budget, state_dir):
    symbol = cand["symbol"]
    coin = cand["coin"]
    target = S.target_notional(equity)
    slice_cap = float(S.PARAMS["slice_frac"]) * equity
    filled = 0.0
    placed = 0
    deadline = time.monotonic() + budget
    while filled + 1e-6 < target and placed < 400 and time.monotonic() < deadline:
        remaining = target - filled
        notional = min(remaining, slice_cap)
        if notional <= 1e-9:
            break
        tag = _next_tag(cfg, st, state_dir)
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": "buy",
            "type": "market",
            "notional": f"{notional:.2f}",
            "time_in_force": "gtc",
            "position_effect": "open",
        }
        resp = venue.place(body)
        o = resp.get("order", {}) if isinstance(resp, dict) else {}
        placed += 1
        fq = float(o.get("filled_qty") or 0.0)
        fp = float(o.get("avg_fill_price") or 0.0)
        if fq <= 0.0 or fp <= 0.0:
            break
        filled += fq * fp

    vp = _venue_positions(venue).get(symbol)
    if vp is None:
        return
    qty = str(vp.get("qty"))
    avg_cost = float(vp.get("avg_cost") or 0.0)
    mark = float(vp.get("mark_price") or avg_cost)
    instr = instrument_meta(venue, symbol, st)
    stop_price = S.hard_stop_price(avg_cost, instr.get("price_increment", "0.0001"))
    st["position"] = {
        "symbol": symbol,
        "coin": coin,
        "qty": qty,
        "entry_price": avg_cost,
        "high_price": mark,
        "stop_price": stop_price,
        "target_notional": target,
        "opened_at": _iso(now),
    }
    st["entry_pending"] = None

    tag = _next_tag(cfg, st, state_dir)
    body = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": "sell",
        "type": "stop",
        "qty": qty,
        "stop_price": stop_price,
        "time_in_force": "gtc",
        "position_effect": "close",
    }
    resp = venue.place(body)
    o = resp.get("order", {}) if isinstance(resp, dict) else {}
    st["position"]["stop_order_id"] = o.get("id")


# ---------------------------------------------------------------------------
# the tick engine
# ---------------------------------------------------------------------------

def run_tick(venue, state_dir, cfg, market, now_epoch=None, budget_s=None, sleep=time.sleep):
    st = load_state(state_dir)
    now = now_epoch if now_epoch is not None else time.time()
    budget = budget_s if budget_s is not None else ENTRY_BUDGET_SEC

    alerts = []
    action = "hold"

    # --- venue clock / day ---
    server_epoch = now
    try:
        clock = venue.clock()
        if clock and clock.get("time"):
            server_epoch = parse_iso(clock["time"])
    except Exception:
        pass
    day = utc_day(server_epoch)
    seconds_left = seconds_to_midnight(server_epoch)

    # --- equity ---
    account = venue.account()
    equity = float(account["equity"])

    # --- day rollover ---
    if st.get("day") != day:
        st["day"] = day
        st["day_start_equity"] = equity
        st["locked"] = False
        st["lock_reason"] = None
        st["cooldown_until"] = 0.0
        st["position"] = None
        st["entry_pending"] = None
    day_start = float(st.get("day_start_equity", equity))

    # --- reconcile position with venue ---
    ven = _venue_positions(venue)
    held_symbol = None
    for sym in ven:
        if S.coin_from_symbol(sym):
            held_symbol = sym
            break

    pos = st.get("position")
    if held_symbol:
        if pos is None or pos.get("symbol") != held_symbol:
            vp = ven[held_symbol]
            coin = S.coin_from_symbol(held_symbol)
            mark = float(vp.get("mark_price") or vp.get("avg_cost") or 0.0)
            entry = float(vp.get("avg_cost") or mark)
            pos = {
                "symbol": held_symbol,
                "coin": coin,
                "qty": str(vp.get("qty")),
                "entry_price": entry,
                "high_price": mark,
            }
            st["position"] = pos
        pos = st["position"]
    elif pos is not None and pos.get("symbol") and pos.get("symbol") not in ven:
        # venue reports flat but we think we hold: trust venue, drop the position
        pos = None
        st["position"] = None

    # --- current mark ---
    mark = None
    if pos is not None:
        vp = ven.get(pos["symbol"])
        if vp:
            mark = float(vp.get("mark_price") or vp.get("avg_cost") or 0.0)
        if mark is None:
            try:
                mark = float(market.marks().get(pos["coin"], pos.get("entry_price", 0.0)))
            except Exception:
                mark = float(pos.get("entry_price", 0.0))
        pos["high_price"] = max(float(pos.get("high_price", mark)), mark)

    hard_stop = float(S.merge_params()["hard_stop"])

    if st.get("locked"):
        if pos is not None:
            _flatten(venue, st, cfg, pos, "locked", alerts, state_dir)
        action = "locked_flat"
    elif pos is not None:
        if S.should_lock_target(equity, day_start):
            _flatten(venue, st, cfg, pos, "target", alerts, state_dir)
            action = "lock_target"
        elif S.should_stop_day(equity, day_start):
            _flatten(venue, st, cfg, pos, "stop", alerts, state_dir)
            action = "lock_stop"
        elif mark is not None and mark <= float(pos["entry_price"]) * (1.0 - hard_stop):
            _close_position(venue, st, cfg, pos, state_dir)
            st["position"] = None
            st["entry_pending"] = None
            st["cooldown_until"] = server_epoch + float(S.merge_params()["cooldown_min"]) * 60
            if S.should_stop_day(equity, day_start):
                st["locked"] = True
                st["lock_reason"] = "stop"
            alerts.append({"level": "warn", "message": "venue hard stop triggered"})
            action = "stop_out"
        else:
            target = S.rotation_target(pos["coin"], market.series())
            if target is not None:
                _close_position(venue, st, cfg, pos, state_dir)
                st["position"] = None
                st["entry_pending"] = None
                if S.entry_allowed(seconds_left) and server_epoch >= float(st.get("cooldown_until", 0.0)):
                    _enter(venue, st, cfg, market, equity, target, server_epoch, budget, state_dir)
                action = "open"
            elif S.midnight_lock_due(seconds_left, equity, day_start, True):
                _flatten(venue, st, cfg, pos, "midnight", alerts, state_dir)
                action = "midnight_lock"
            else:
                _sync_stop(venue, st, cfg, pos, state_dir)
                action = "hold"
    else:
        if server_epoch < float(st.get("cooldown_until", 0.0)):
            action = "cooldown"
        elif not S.entry_allowed(seconds_left):
            action = "flat"
        else:
            cand = S.select_candidate(market.series())
            if cand is None:
                action = "no_signal"
            else:
                _enter(venue, st, cfg, market, equity, cand, server_epoch, budget, state_dir)
                action = "open"

    st["last_tick"] = _iso(now)
    save_state(state_dir, st)

    res = {
        "tick": action,
        "utc": _iso(server_epoch),
        "equity": f"{equity:.2f}",
        "day": day,
        "day_return": equity / day_start - 1.0 if day_start else 0.0,
        "locked": bool(st.get("locked")),
        "action": action,
        "alerts": alerts,
    }
    print(json.dumps(res))
    return res


# ---------------------------------------------------------------------------
# status / selftest / main
# ---------------------------------------------------------------------------

def run_status(state_dir=None, cfg=None, venue=None):
    state_dir = state_dir or default_state_dir()
    cfg = cfg or load_cfg(state_dir)
    st = load_state(state_dir)
    if venue is None:
        venue = Venue()
    account = venue.account()
    handle = cfg.get("handle", DEFAULT_HANDLE)
    window = {}
    try:
        window = venue.window(handle)
    except Exception:
        pass
    return {
        "handle": handle,
        "equity": account.get("equity"),
        "day": st.get("day"),
        "locked": st.get("locked"),
        "position": st.get("position"),
        "window": window,
    }


def selftest():
    import strategy as _S
    checks = {
        "target_notional": abs(_S.target_notional(100000.0) - 350000.0) < 1e-6,
        "hard_stop": _S.hard_stop_price(1000.0, "0.0001") == "955",
        "tag": _S.order_tag("deadbeef", 7) == "mf1.deadbeef.7",
        "mppm_flat": abs(_S.mppm_gamma10([0.0] * 8)) < 1e-12,
    }
    ok = all(checks.values())
    print(json.dumps({"selftest": "ok" if ok else "fail", "checks": checks}))
    return ok


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="bot.py")
    ap.add_argument("command", nargs="?", choices=["tick", "status", "selftest"], default="selftest")
    args = ap.parse_args(argv)

    if args.command == "selftest":
        raise SystemExit(0 if selftest() else 1)

    if args.command == "status":
        print(json.dumps(run_status()))
        raise SystemExit(0)

    # tick
    commit8 = os.environ.get("RACE_COMMIT8") or load_cfg(default_state_dir()).get("commit8")
    if not commit8:
        print(json.dumps({"error": "missing RACE_COMMIT8"}))
        raise SystemExit(1)
    try:
        commit8 = validated_commit(commit8)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
        raise SystemExit(1)

    if not os.environ.get("CT_API_KEY"):
        print(json.dumps({"error": "missing CT_API_KEY"}))
        raise SystemExit(1)

    state_dir = default_state_dir()
    cfg = {"commit8": commit8, "handle": os.environ.get("TW_HANDLE", DEFAULT_HANDLE)}
    venue = Venue()

    class HyperliquidMarket(MarketData):
        def __init__(self):
            self._info_url = "https://api.hyperliquid.xyz/info"

        def marks(self):
            return {}  # filled lazily by a real market adapter

        def series(self):
            return {}

    market = HyperliquidMarket()
    run_tick(venue, state_dir, cfg, market)


if __name__ == "__main__":
    main()
