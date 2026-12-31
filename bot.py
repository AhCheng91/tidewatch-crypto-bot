#!/usr/bin/env python3
"""Tidewatch Crypto — live tick engine for predicted-crypto-week-02.

Run one tick at a time from a scheduled job:

    CT_API_KEY=...  RACE_COMMIT8=<8 hex>  python3 bot.py tick

The engine reads the venue clock and account, syncs local state with the
venue, locks the UTC day at +8% / -4%, manages the venue stop and rotation,
and builds a new 3.5x momentum position in 24%-of-equity slices when flat.
The last stdout line is a JSON object whose ``alerts`` list says whether the
scheduler should report anything to the user.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import strategy as S

API = "https://api.predicted.gg"
HL_API = "https://api.hyperliquid.xyz/info"
USER_AGENT = "tidewatch-crypto/1.0"
DEFAULT_HANDLE = "tidewatch-crypto"
WINDOW_FROM = "2026-12-28T21:54:00Z"
WINDOW_TO = "2027-01-04T21:54:00Z"
TERMINAL = ("filled", "cancelled", "rejected", "expired")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, payload):
        super().__init__(f"API {status}: {payload}")
        self.status = status
        if isinstance(payload, dict):
            self.code = payload.get("code")
            self.message = payload.get("message")
            self.details = payload.get("details")
        else:
            self.code = None
            self.message = str(payload)
            self.details = None


def http_json(method, url, headers=None, body=None, timeout=30):
    """(status, json, response_headers); status 0 on a network error."""
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            rheaders = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status = e.code
        rheaders = {k.lower(): v for k, v in (e.headers or {}).items()}
        try:
            raw = e.read().decode("utf-8")
        except Exception:
            raw = ""
    except Exception:
        return 0, None, {}
    try:
        js = json.loads(raw) if raw else None
    except Exception:
        js = None
    return status, js, rheaders


class Venue:
    """Bearer-auth client for https://api.predicted.gg with bounded retry."""

    def __init__(self, api_key, base=API):
        self.base = (base or API).rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    def _json(self, method, path, body=None):
        last = None
        for attempt in range(3):
            status, js, rheaders = http_json(method, self.base + path, self.headers, body)
            if status == 0:
                last = ApiError(0, {"code": "network_error", "message": "no response"})
                time.sleep(1.0 + attempt)
                continue
            if status < 400:
                return js
            payload = js if isinstance(js, dict) else {"code": str(status), "message": str(js)}
            last = ApiError(status, payload)
            if status in (429, 503) and attempt < 2:
                try:
                    wait = float(rheaders.get("retry-after") or 1.0)
                except (TypeError, ValueError):
                    wait = 1.0
                time.sleep(max(0.0, min(wait, 8.0)))
                continue
            raise last
        raise last

    def account(self):
        return self._json("GET", "/v1/account")

    def _items(self, path):
        js = self._json("GET", path)
        if isinstance(js, list):
            return js
        if isinstance(js, dict) and isinstance(js.get("items"), list):
            return js["items"]
        raise ApiError(200, {"code": "invalid_book", "message": path})

    def positions(self):
        return self._items("/v1/positions")

    def open_orders(self):
        return self._items("/v1/orders?status=open&limit=200")

    def order(self, oid):
        return self._json("GET", f"/v1/orders/{oid}")

    def place(self, body):
        return self._json("POST", "/v1/orders", body)

    def cancel(self, oid):
        return self._json("DELETE", f"/v1/orders/{oid}")

    def instrument(self, symbol):
        return self._json("GET", f"/v1/instruments/{urllib.parse.quote(symbol)}")

    def fills(self, order_id):
        return self._items(f"/v1/fills?order_id={urllib.parse.quote(str(order_id))}")

    def window(self, handle, from_iso=WINDOW_FROM, to_iso=WINDOW_TO):
        q = urllib.parse.urlencode({"from": from_iso, "to": to_iso, "class": "crypto"})
        return self._json("GET", f"/v1/agents/{urllib.parse.quote(handle)}/window?{q}")

    def clock(self):
        return self._json("GET", "/v1/clock")


class MarketData:
    """Hyperliquid public candles and mark prices for the perp universe."""

    def __init__(self, hl_url=HL_API):
        self.hl_url = hl_url
        self.headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}

    def _post(self, payload):
        status, js, _ = http_json("POST", self.hl_url, self.headers, payload, timeout=20)
        if status != 200 or js is None:
            raise ApiError(status, {"code": "hl_error", "message": "hyperliquid request failed"})
        return js

    def marks(self):
        """dict coin -> current mark price (float)."""
        data = self._post({"type": "metaAndAssetCtxs"})
        if not isinstance(data, list) or len(data) < 2:
            return {}
        uni, ctxs = data[0], data[1]
        out = {}
        names = [u.get("name") for u in uni.get("universe", [])] if isinstance(uni, dict) else []
        for i, name in enumerate(names):
            if name in S.COINS and i < len(ctxs):
                try:
                    out[name] = float(ctxs[i]["markPx"])
                except Exception:
                    pass
        return out

    def candles(self, coin, interval="15m", hours=80):
        """List of close prices, oldest first, for the last ``hours`` hours."""
        now_ms = int(time.time() * 1000)
        payload = {
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": interval,
                    "startTime": now_ms - int(hours * 3600 * 1000), "endTime": now_ms},
        }
        rows = self._post(payload)
        closes = []
        for r in rows or []:
            try:
                closes.append(float(r["c"]))
            except Exception:
                continue
        return closes

    def series(self):
        """dict coin -> list of 15m closes (oldest first)."""
        out = {}
        for coin in S.COINS:
            try:
                out[coin] = self.candles(coin, "15m", 80)
            except Exception:
                out[coin] = []
        return out


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------

def parse_iso(ts):
    s = str(ts or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def utc_day(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


def seconds_to_midnight(epoch):
    return 86400.0 - (float(epoch) % 86400.0)


def iso_utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# state & config
# ---------------------------------------------------------------------------

def default_state_dir():
    return os.environ.get("TW_STATE_DIR") or "/workspace/predicted-crypto/live/state"


def state_paths(state_dir):
    d = Path(state_dir)
    return d / "state.json", d / "config.json", d / "logs"


def load_cfg(state_dir):
    _, cfg_path, _ = state_paths(state_dir)
    cfg = {}
    try:
        if cfg_path.exists():
            cfg = json.loads(cfg_path.read_text())
    except Exception:
        cfg = {}
    if os.environ.get("RACE_COMMIT8"):
        cfg["commit8"] = os.environ["RACE_COMMIT8"].strip().lower()
    if os.environ.get("TW_HANDLE"):
        cfg["handle"] = os.environ["TW_HANDLE"].strip()
    cfg.setdefault("handle", DEFAULT_HANDLE)
    cfg["_state_dir"] = str(state_dir)
    return cfg


def validated_commit(cfg):
    c = str((cfg or {}).get("commit8") or "").lower()
    if not COMMIT8_RE.fullmatch(c):
        raise ValueError("commit8 must contain exactly eight hex digits (RACE_COMMIT8 or config.json)")
    return c


def default_state():
    return {
        "seq": 0,
        "day": None,
        "day_start_equity": None,
        "locked": False,
        "lock_reason": None,
        "cooldown_until": 0.0,
        "position": None,
        "entry_pending": None,
        "instruments": {},
        "last_tick": None,
        "orders_placed": 0,
    }


def load_state(state_dir):
    sp, _, _ = state_paths(state_dir)
    st = default_state()
    try:
        if sp.exists():
            raw = json.loads(sp.read_text())
            if isinstance(raw, dict):
                for k, v in raw.items():
                    st[k] = v
    except Exception:
        pass
    return st


def save_state(state_dir, st):
    sp, _, logs = state_paths(state_dir)
    sp.parent.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    tmp = sp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True))
    tmp.replace(sp)
    return sp


def log_event(state_dir, day, obj):
    _, _, logs = state_paths(state_dir)
    logs.mkdir(parents=True, exist_ok=True)
    p = logs / f"bot-{day or utc_day(time.time())}.jsonl"
    with p.open("a") as f:
        f.write(json.dumps(obj, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# low-level order helpers
# ---------------------------------------------------------------------------

def next_tag(st, commit8, state_dir):
    """Reserve the next mf1.<commit8>.<n> tag and persist it before use."""
    st["seq"] = int(st.get("seq") or 0) + 1
    tag = S.order_tag(commit8, st["seq"])
    save_state(state_dir, st)
    return tag


def wait_final(venue, order_id, timeout=15.0, sleep=time.sleep):
    t0 = time.monotonic()
    while True:
        try:
            o = venue.order(order_id)
        except Exception:
            o = None
        if isinstance(o, dict) and o.get("status") in TERMINAL:
            return o
        if time.monotonic() - t0 > timeout:
            return o if isinstance(o, dict) else {"status": "unknown", "id": order_id}
        sleep(0.2)


def instrument_meta(state, venue, symbol):
    cache = state.setdefault("instruments", {})
    if symbol not in cache:
        d = venue.instrument(symbol)
        cache[symbol] = {
            "price_increment": str(d.get("price_increment") or "0.0001"),
            "qty_increment": str(d.get("qty_increment") or "0.01"),
            "min_qty": str(d.get("min_qty") or "0.01"),
        }
    return cache[symbol]


def crypto_positions(venue):
    out = []
    for p in venue.positions():
        if isinstance(p, dict) and S.coin_from_symbol(p.get("symbol")) is not None:
            out.append(p)
    return out


def find_position(positions, symbol):
    for p in positions:
        if p.get("symbol") == symbol:
            return p
    return None


def stop_orders_on(open_orders, symbol):
    out = []
    for o in open_orders or []:
        if not isinstance(o, dict):
            continue
        if o.get("symbol") == symbol and o.get("type") == "stop" and o.get("side") == "sell" \
                and o.get("status") in ("accepted", "partially_filled"):
            out.append(o)
    return out


def cancel_order(venue, order_id, sleep=time.sleep, timeout=6.0):
    try:
        venue.cancel(order_id)
    except Exception:
        pass
    t0 = time.monotonic()
    while True:
        try:
            o = venue.order(order_id)
        except Exception:
            o = None
        if isinstance(o, dict) and o.get("status") in TERMINAL:
            return True
        if time.monotonic() - t0 > timeout:
            return False
        sleep(0.2)


def cancel_stops(venue, symbol, sleep=time.sleep, alerts=None):
    try:
        orders = venue.open_orders()
    except Exception:
        orders = []
    for o in stop_orders_on(orders, symbol):
        ok = cancel_order(venue, o.get("id"), sleep=sleep)
        if not ok and alerts is not None:
            alerts.append(f"stop cancel unconfirmed {o.get('id')}")


def place_stop(venue, st, commit8, state_dir, symbol, qty, stop_price, alerts):
    tag = next_tag(st, commit8, state_dir)
    body = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": S.ASSET_CLASS,
        "side": "sell",
        "type": "stop",
        "qty": str(qty),
        "stop_price": str(stop_price),
        "time_in_force": "gtc",
        "position_effect": "close",
    }
    try:
        resp = venue.place(body)
    except ApiError as e:
        alerts.append(f"stop refused {symbol}: {e.code} {e.message}")
        return None
    order = resp.get("order") if isinstance(resp, dict) else None
    if not isinstance(order, dict) or not order.get("id"):
        alerts.append(f"stop unconfirmed {symbol}")
        return None
    if order.get("status") not in ("accepted", "partially_filled"):
        alerts.append(f"stop not resting {symbol}: {order.get('status')}")
        return None
    return order


def ensure_stop(venue, st, commit8, state_dir, pos, alerts, sleep=time.sleep, params=None):
    """Make sure exactly one resting stop covers the whole position.

    ``params`` is passed through to the stop-price computation so that the stop
    distance honours the same parameter overrides used everywhere else in the
    tick (defaulting to PARAMS when None).
    """
    symbol = pos["symbol"]
    meta = instrument_meta(st, venue, symbol)
    stop_px = S.hard_stop_price(pos["entry_price"], meta["price_increment"], params)
    qty = str(pos["qty"])
    try:
        orders = venue.open_orders()
    except Exception:
        orders = []
    stops = stop_orders_on(orders, symbol)
    if len(stops) == 1:
        o = stops[0]
        try:
            same_price = abs(float(o.get("stop_price")) - float(stop_px)) < 1e-9
            same_qty = abs(float(o.get("qty")) - float(qty)) < 1e-6
        except (TypeError, ValueError):
            same_price = str(o.get("stop_price")) == str(stop_px)
            same_qty = str(o.get("qty")) == str(qty)
        if same_price and same_qty:
            pos["stop_order_id"] = o.get("id")
            pos["stop_price"] = str(stop_px)
            return True
    for o in stops:
        cancel_order(venue, o.get("id"), sleep=sleep)
    order = place_stop(venue, st, commit8, state_dir, symbol, qty, stop_px, alerts)
    if order is None:
        pos["stop_order_id"] = None
        return False
    pos["stop_order_id"] = order.get("id")
    pos["stop_price"] = str(stop_px)
    return True


def refresh_position_state(st, venue, now_epoch, mark=None):
    """Pull the authoritative position from the venue into state."""
    try:
        positions = crypto_positions(venue)
    except Exception:
        return st.get("position")
    old = st.get("position") or {}
    sym = old.get("symbol")
    p = find_position(positions, sym) if sym else (positions[0] if positions else None)
    if p is None:
        st["position"] = None
        return None
    symbol = p.get("symbol")
    coin = S.coin_from_symbol(symbol)
    avg = float(p.get("avg_cost") or 0.0)
    high = float(old.get("high_price") or avg)
    try:
        if p.get("mark_price") is not None:
            high = max(high, float(p["mark_price"]))
    except Exception:
        pass
    if mark is not None:
        high = max(high, float(mark))
    st["position"] = {
        "symbol": symbol,
        "coin": coin,
        "qty": str(p.get("qty")),
        "entry_price": avg,
        "high_price": high,
        "opened_at": old.get("opened_at") or iso_utc(now_epoch),
        "stop_order_id": old.get("stop_order_id") if old.get("symbol") == symbol else None,
        "stop_price": old.get("stop_price") if old.get("symbol") == symbol else None,
        "target_notional": old.get("target_notional") or S.target_notional(float(p.get("qty") or 0) * avg),
    }
    return st["position"]


def close_position(venue, st, commit8, state_dir, alerts, sleep=time.sleep):
    """Market-close the tracked position (exact venue qty) and cancel its stops."""
    pos = st.get("position")
    if not pos:
        return True
    symbol = pos["symbol"]
    try:
        positions = crypto_positions(venue)
    except Exception as e:
        alerts.append(f"positions read failed before close: {e}")
        return False
    p = find_position(positions, symbol)
    if p is None:
        cancel_stops(venue, symbol, sleep=sleep, alerts=alerts)
        st["position"] = None
        st["entry_pending"] = None
        return True
    qty = str(p.get("qty"))
    tag = next_tag(st, commit8, state_dir)
    body = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": S.ASSET_CLASS,
        "side": "sell",
        "type": "market",
        "qty": qty,
        "time_in_force": "gtc",
        "position_effect": "close",
    }
    try:
        resp = venue.place(body)
    except ApiError as e:
        alerts.append(f"close refused {symbol}: {e.code} {e.message}")
        return False
    order = resp.get("order") if isinstance(resp, dict) else None
    if not isinstance(order, dict) or not order.get("id"):
        alerts.append(f"close unconfirmed {symbol}")
        return False
    final = wait_final(venue, order["id"], sleep=sleep)
    try:
        filled = float(final.get("filled_qty") or 0.0)
    except Exception:
        filled = 0.0
    if final.get("status") != "filled" and filled <= 0.0:
        alerts.append(f"close not filled {symbol}: {final.get('status')}")
        return False
    cancel_stops(venue, symbol, sleep=sleep, alerts=alerts)
    # confirm flat
    try:
        left = find_position(crypto_positions(venue), symbol)
    except Exception:
        left = p
    if left is not None and float(left.get("qty") or 0.0) > 0.0:
        alerts.append(f"position remains after close {symbol}")
        return False
    st["position"] = None
    st["entry_pending"] = None
    return True


def build_position(venue, st, commit8, state_dir, cand, mark, equity, budget_s, sleep, alerts):
    """Open/reach the target notional for ``cand`` in <=24%-equity slices."""
    p = S.merge_params()
    symbol = cand["symbol"]
    positions = crypto_positions(venue)
    p_now = find_position(positions, symbol)
    cur_qty = float(p_now.get("qty") or 0.0) if p_now else 0.0
    cur_notional = cur_qty * float(mark)
    target = S.target_notional(float(equity), p)
    remaining = target - cur_notional
    if remaining <= 0.005 * max(target, 1.0):
        st["entry_pending"] = None
        return False
    st["entry_pending"] = {"coin": cand["coin"], "symbol": symbol, "target_notional": target}
    t0 = time.monotonic()
    placed_any = False
    orders = 0
    max_orders = int(p["max_slices"]) * 4
    piece_cap = float(p["slice_frac"]) * float(equity)
    while remaining > 0.005 * max(target, 1.0) and orders < max_orders:
        if placed_any and budget_s is not None and (time.monotonic() - t0) >= float(budget_s):
            break
        piece = min(piece_cap, remaining)
        if piece <= 0:
            break
        tag = next_tag(st, commit8, state_dir)
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": S.ASSET_CLASS,
            "side": "buy",
            "type": "market",
            "notional": f"{float(piece):.2f}",
            "time_in_force": "gtc",
            "position_effect": "open",
        }
        orders += 1
        try:
            resp = venue.place(body)
        except ApiError as e:
            code = (e.code or "").lower()
            details = e.details if isinstance(e.details, dict) else {}
            if code == "order_refused" and details.get("reason") == "volume_cap":
                if budget_s is not None and (time.monotonic() - t0) >= float(budget_s):
                    break
                sleep(60.0)
                orders -= 1
                continue
            alerts.append(f"entry refused {symbol}: {e.code} {e.message}")
            break
        order = resp.get("order") if isinstance(resp, dict) else None
        if not isinstance(order, dict) or not order.get("id"):
            alerts.append(f"entry unconfirmed {symbol}")
            break
        final = wait_final(venue, order["id"], sleep=sleep)
        try:
            filled_qty = float(final.get("filled_qty") or 0.0)
        except Exception:
            filled_qty = 0.0
        if filled_qty <= 0.0:
            if final.get("reason") == "volume_cap" or final.get("status") in ("cancelled", "expired"):
                if budget_s is not None and (time.monotonic() - t0) >= float(budget_s):
                    break
                sleep(60.0)
                continue
            alerts.append(f"entry not filled {symbol}: {final.get('status')} {final.get('reason') or ''}".strip())
            break
        placed_any = True
        try:
            fill_px = float(final.get("avg_fill_price") or mark)
        except Exception:
            fill_px = float(mark)
        filled_notional = filled_qty * fill_px if fill_px > 0 else float(piece)
        remaining -= filled_notional
        pos = refresh_position_state(st, venue, time.time(), mark=mark)
        if pos is not None:
            pos["target_notional"] = target
        if final.get("status") == "filled":
            continue
        # partial fill (volume cap/timeout): wait for the next minute window
        if budget_s is not None and (time.monotonic() - t0) >= float(budget_s):
            break
        sleep(60.0)
    pos = refresh_position_state(st, venue, time.time(), mark=mark)
    if pos is not None:
        pos["target_notional"] = target
        ensure_stop(venue, st, commit8, state_dir, pos, alerts, sleep=sleep, params=p)
    cur_notional = float(pos["qty"]) * float(mark) if pos else 0.0
    if pos is not None and cur_notional >= 0.95 * target:
        st["entry_pending"] = None
    return placed_any


# ---------------------------------------------------------------------------
# the tick
# ---------------------------------------------------------------------------

def run_tick(venue, state_dir, cfg, market, now_epoch=None, budget_s=None, sleep=time.sleep):
    """Run one management tick; returns the result dict (also logged)."""
    st = load_state(state_dir)
    commit8 = validated_commit(cfg)
    alerts = []
    p = S.merge_params()
    if now_epoch is None:
        clk = venue.clock()
        now = parse_iso(clk.get("time"))
    else:
        now = float(now_epoch)
    if budget_s is None:
        try:
            budget_s = float(os.environ.get("TW_ENTRY_BUDGET_SEC") or 210.0)
        except ValueError:
            budget_s = 210.0
    day = utc_day(now)
    secs_left = seconds_to_midnight(now)
    result = {"tick": "tick", "utc": iso_utc(now), "day": day, "action": "noop", "alerts": alerts}

    acct = venue.account()
    equity = float(acct.get("equity"))
    result["equity"] = str(acct.get("equity"))

    # day rollover ----------------------------------------------------------
    if st.get("day") != day:
        st["day"] = day
        st["day_start_equity"] = equity
        st["locked"] = False
        st["lock_reason"] = None
        st["entry_pending"] = None
    if st.get("day_start_equity") is None:
        st["day_start_equity"] = equity
    day_start = float(st["day_start_equity"])
    result["day_return"] = round(S.day_return(equity, day_start), 6)

    # sync state with venue positions --------------------------------------
    positions = crypto_positions(venue)
    held = st.get("position")
    if held and find_position(positions, held.get("symbol")) is None:
        st["position"] = None
        held = None
    if not held and positions:
        p0 = positions[0]
        coin = S.coin_from_symbol(p0.get("symbol"))
        if coin is not None:
            st["position"] = {
                "symbol": p0.get("symbol"),
                "coin": coin,
                "qty": str(p0.get("qty")),
                "entry_price": float(p0.get("avg_cost") or 0.0),
                "high_price": float(p0.get("mark_price") or p0.get("avg_cost") or 0.0),
                "opened_at": iso_utc(now),
                "stop_order_id": None,
                "stop_price": None,
                "target_notional": S.target_notional(equity, p),
            }
            held = st["position"]
            alerts.append(f"adopted venue position {p0.get('symbol')} qty={p0.get('qty')}")

    # locked day: stay in cash ---------------------------------------------
    if st.get("locked"):
        if held is not None:
            if close_position(venue, st, commit8, state_dir, alerts, sleep=sleep):
                result["action"] = "locked_flat"
        result["action"] = "locked_flat"
        result["locked"] = True
        return finish(state_dir, st, day, now, result)

    # daily target / stop ---------------------------------------------------
    if S.should_lock_target(equity, day_start, p):
        if held is not None:
            close_position(venue, st, commit8, state_dir, alerts, sleep=sleep)
            alerts.append(f"daily target locked {S.day_return(equity, day_start)*100:+.1f}%")
        st["locked"] = True
        st["lock_reason"] = "target"
        result["action"] = "lock_target"
        result["locked"] = True
        return finish(state_dir, st, day, now, result)

    if S.should_stop_day(equity, day_start, p):
        if held is not None:
            close_position(venue, st, commit8, state_dir, alerts, sleep=sleep)
            alerts.append(f"daily stop locked {S.day_return(equity, day_start)*100:+.1f}%")
        st["locked"] = True
        st["lock_reason"] = "stop"
        result["action"] = "lock_stop"
        result["locked"] = True
        return finish(state_dir, st, day, now, result)

    # market data ----------------------------------------------------------
    series = market.series()
    marks = market.marks()

    # manage held position --------------------------------------------------
    if held is not None:
        symbol = held["symbol"]
        coin = held["coin"]
        mark = marks.get(coin)
        if mark is None:
            try:
                positions = crypto_positions(venue)
                p0 = find_position(positions, symbol)
                mark = float(p0.get("mark_price")) if p0 and p0.get("mark_price") else held["entry_price"]
            except Exception:
                mark = held["entry_price"]
        held["high_price"] = max(float(held.get("high_price") or mark), float(mark))
        meta = instrument_meta(st, venue, symbol)
        stop_px = S.hard_stop_price(held["entry_price"], meta["price_increment"], p)
        result["mark"] = float(mark)
        result["stop_price"] = str(stop_px)

        # venue hard stop hit (or price already below it) -> close at market
        if float(mark) <= float(stop_px):
            if close_position(venue, st, commit8, state_dir, alerts, sleep=sleep):
                alerts.append(f"stop-out {symbol} mark={mark} stop={stop_px}")
                if S.should_stop_day(equity, day_start, p):
                    st["locked"] = True
                    st["lock_reason"] = "stop"
                    result["action"] = "stop_out"
                else:
                    st["cooldown_until"] = now + float(p["cooldown_min"]) * 60.0
                    result["action"] = "stop_out"
                result["locked"] = bool(st.get("locked"))
                return finish(state_dir, st, day, now, result)
            result["action"] = "error"
            return finish(state_dir, st, day, now, result)

        ensure_stop(venue, st, commit8, state_dir, held, alerts, sleep=sleep, params=p)

        # rotation into a stronger coin?
        target = S.rotation_target(coin, series, p)
        if target is None:
            if S.midnight_lock_due(secs_left, equity, day_start, True, p):
                if close_position(venue, st, commit8, state_dir, alerts, sleep=sleep):
                    st["locked"] = True
                    st["lock_reason"] = "midnight"
                    alerts.append(f"midnight green lock {S.day_return(equity, day_start)*100:+.1f}%")
                    result["action"] = "midnight_lock"
                    result["locked"] = True
                    return finish(state_dir, st, day, now, result)
            result["action"] = "hold"
            return finish(state_dir, st, day, now, result)

        # rotate: close held then fall through to entry
        if not close_position(venue, st, commit8, state_dir, alerts, sleep=sleep):
            result["action"] = "error"
            return finish(state_dir, st, day, now, result)
        held = None
        cand = target
    else:
        cand = S.select_candidate(series, p)

    # entry -------------------------------------------------------------------
    if not S.entry_allowed(secs_left, p):
        result["action"] = "flat"
        return finish(state_dir, st, day, now, result)
    if now < float(st.get("cooldown_until") or 0.0):
        result["action"] = "cooldown"
        return finish(state_dir, st, day, now, result)
    if cand is None:
        result["action"] = "no_signal"
        return finish(state_dir, st, day, now, result)

    symbol = cand["symbol"]
    ms = market.marks()
    marks.update(ms if isinstance(ms, dict) else {})
    mark = marks.get(cand["coin"]) or cand.get("price")
    if not mark or float(mark) <= 0:
        result["action"] = "no_signal"
        return finish(state_dir, st, day, now, result)
    result["candidate"] = cand["coin"]
    result["momentum"] = round(float(cand["momentum"]), 4)
    placed = build_position(venue, st, commit8, state_dir, cand, float(mark), equity,
                            budget_s, sleep, alerts)
    result["action"] = "open" if placed else ("build" if st.get("entry_pending") else "no_signal")
    result["locked"] = bool(st.get("locked"))
    return finish(state_dir, st, day, now, result)


def finish(state_dir, st, day, now, result):
    st["last_tick"] = iso_utc(now)
    save_state(state_dir, st)
    try:
        log_event(state_dir, day, result)
    except Exception:
        pass
    print(json.dumps(result, sort_keys=True))
    return result


# ---------------------------------------------------------------------------
# status & selftest
# ---------------------------------------------------------------------------

def run_status(venue, state_dir, cfg, market=None):
    st = load_state(state_dir)
    out = {"state": st, "handle": cfg.get("handle")}
    try:
        acct = venue.account()
        out["equity"] = acct.get("equity")
        out["buying_power"] = acct.get("buying_power")
        out["cash"] = acct.get("cash")
        out["domains"] = {d.get("domain"): d.get("buying_power") for d in acct.get("domains", [])}
    except Exception as e:
        out["account_error"] = str(e)
    try:
        out["positions"] = crypto_positions(venue)
    except Exception as e:
        out["positions_error"] = str(e)
    try:
        out["open_orders"] = venue.open_orders()
    except Exception as e:
        out["open_orders_error"] = str(e)
    try:
        w = venue.window(cfg.get("handle") or DEFAULT_HANDLE)
        out["window"] = {"gates": w.get("gates"), "summary": w.get("summary"),
                         "complete": w.get("complete"), "splits": w.get("splits")}
    except Exception as e:
        out["window_error"] = str(e)
    if market is not None:
        try:
            marks = market.marks()
            series = market.series()
            cand = S.select_candidate(series)
            ranked = S.rank_coins(series)
            out["marks"] = marks
            out["candidate"] = cand
            out["top_momentum"] = [{"coin": r["coin"], "momentum": round(r["momentum"], 4),
                                    "trend_ok": r["trend_ok"]} for r in ranked[:5]]
        except Exception as e:
            out["market_error"] = str(e)
    print(json.dumps(out, indent=1, sort_keys=True, default=str))
    return out


def selftest():
    assert S.order_tag("deadbeef", 7) == "mf1.deadbeef.7"
    assert S.select_candidate({}) is None
    assert S.mppm_gamma10([0.0] * 8) == 0.0
    print("selftest ok")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: bot.py tick | status | selftest")
        return 0
    cmd = argv[0]
    if cmd == "selftest":
        return selftest()
    state_dir = argv[1] if len(argv) > 1 else default_state_dir()
    cfg = load_cfg(state_dir)
    api_key = (os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY") or "").strip()
    if not api_key and cmd == "tick":
        print("missing CT_API_KEY", file=sys.stderr)
        return 1
    base = os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL") or API
    venue = Venue(api_key, base=base)
    if cmd == "tick":
        try:
            validated_commit(cfg)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 1
        try:
            run_tick(venue, state_dir, cfg, MarketData())
        except Exception as e:
            err = {"tick": "error", "utc": iso_utc(time.time()), "action": "error",
                   "error": f"{type(e).__name__}: {e}", "alerts": [f"tick error: {e}"]}
            try:
                log_event(state_dir, utc_day(time.time()), err)
            except Exception:
                pass
            print(json.dumps(err, sort_keys=True))
            return 1
        return 0
    if cmd == "status":
        run_status(venue, state_dir, cfg, market=MarketData() if api_key else None)
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
