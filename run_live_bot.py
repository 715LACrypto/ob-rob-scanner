"""
OB -> ROB SHORT live trading bot for BingX perpetual futures.

Run it on Render as a Cron Job every 15 minutes:   */15 * * * *
Command:   python run_live_bot.py
Read-only connection test:   python run_live_bot.py check

It is stateless. Every run it:
  1. pulls the latest closed 4h candles for each approved coin,
  2. re-runs the strategy to find live setups (ROBs),
  3. places 3 limit SELL orders (top / mid / bottom of the OB candle) with the stop loss
     and take profit attached, for new setups, within the risk limits,
  4. cancels orders for setups that have expired or finished,
  5. checks every open short has a stop loss (adds one if missing).

Settings come from Render Environment variables (all optional except the two keys):
  BINGX_API_KEY, BINGX_API_SECRET   your BingX API key (trading permission, NO withdrawals)
  DRY_RUN            "1" (default) = log only, place nothing.  Set to "0" for REAL orders.
  RISK_PCT           % of account equity risked per setup in total (default 1.0). Split over 3 entries.
  MAX_OPEN_SETUPS    max setups open at once (default 4)
  LEVERAGE           leverage set on each coin, isolated margin (default 5)
  INCLUDE_TIER_B     "1" = also trade the Tier B watch list (default 0)
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   optional, sends a message for every action
"""

import os
import sys
import json
import time
import hmac
import hashlib
import math
import traceback
import requests
import pandas as pd

# ------------------------------------------------------------------ settings
BASE = "https://open-api.bingx.com"
API_KEY = os.environ.get("BINGX_API_KEY", "").strip()
API_SECRET = os.environ.get("BINGX_API_SECRET", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "1") != "0"
RISK_PCT = float(os.environ.get("RISK_PCT", "1.0")) / 100.0
MAX_OPEN_SETUPS = int(os.environ.get("MAX_OPEN_SETUPS", "4"))
MAX_TOTAL_SETUPS = int(os.environ.get("MAX_TOTAL_SETUPS", "8"))   # safety: positions + waiting orders
LEVERAGE = int(os.environ.get("LEVERAGE", "5"))          # only used if AUTO_LEVERAGE=0
AUTO_LEVERAGE = os.environ.get("AUTO_LEVERAGE", "1") == "1"
MAX_LEVERAGE = int(os.environ.get("MAX_LEVERAGE", "20"))  # hard cap for auto leverage
INCLUDE_TIER_B = os.environ.get("INCLUDE_TIER_B", "1") == "1"
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# strategy rules (same as the backtest)
MIN_BARS, MAX_BARS, MIN_RISK = 10, 60, 0.02
CANDLE_MS = 4 * 3600 * 1000
ENTRY_LABELS = ("top", "mid", "bottom")

# Approved list, best to worst (sorted by backtest avg R per trade minus a penalty for few trades).
# Tier A first, then Tier B. The bot places setups in this order.
TIER_A = ["ZK-USDT", "ILV-USDT", "AEVO-USDT", "LUNC-USDT", "QNT-USDT", "NEO-USDT",
          "XLM-USDT", "YFI-USDT", "RVN-USDT"]
TIER_B = ["WLFI-USDT", "0G-USDT", "CGPT-USDT", "AVNT-USDT", "PI-USDT", "DEEP-USDT",
          "F-USDT", "XPIN-USDT", "STRK-USDT", "ATH-USDT", "1000SHIB-USDT", "NEAR-USDT",
          "XAI-USDT", "POLYX-USDT", "ONDO-USDT", "1000PEPE-USDT", "TURBO-USDT", "TAO-USDT",
          "ZIL-USDT", "IMX-USDT", "MANA-USDT", "MINA-USDT", "CAKE-USDT", "ROSE-USDT",
          "BTC-USDT", "DOT-USDT"]


def approved_list():
    return TIER_A + (TIER_B if INCLUDE_TIER_B else [])


# ------------------------------------------------------------------ helpers
def now_ms():
    return int(time.time() * 1000)


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC] {msg}", flush=True)


def notify(msg):
    log("NOTIFY: " + msg)
    if TG_TOKEN and TG_CHAT:
        try:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": msg}, timeout=10)
        except Exception as e:
            log(f"telegram failed: {e}")


class ApiError(Exception):
    pass


def api(method, path, params=None, auth=True):
    """Signed BingX request. Returns the 'data' part of the response."""
    params = dict(params or {})
    if auth:
        params["timestamp"] = now_ms()
    qs = "&".join(f"{k}={params[k]}" for k in sorted(params))
    if auth:
        sig = hmac.new(API_SECRET.encode(), qs.encode(), hashlib.sha256).hexdigest()
        qs += f"&signature={sig}"
    headers = {"X-BX-APIKEY": API_KEY} if auth else {}
    resp = requests.request(method, f"{BASE}{path}?{qs}", headers=headers, timeout=15)
    try:
        body = resp.json()
    except Exception:
        raise ApiError(f"{path}: non-JSON response (HTTP {resp.status_code}): {resp.text[:200]}")
    code = body.get("code", 0)
    if code != 0:
        raise ApiError(f"{path}: code {code}: {body.get('msg')}")
    return body.get("data")


# ------------------------------------------------------------------ market data
def fetch_closed_candles(symbol, limit=500):
    data = None
    for attempt in range(4):             # BingX sometimes says "try again later" (code 100410)
        try:
            data = api("GET", "/openApi/swap/v3/quote/klines",
                       {"symbol": symbol, "interval": "4h", "limit": limit}, auth=False)
            break
        except ApiError as e:
            if attempt == 3 or "100410" not in str(e):
                raise
            time.sleep(1.5 * (attempt + 1))
    if not data:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close"])
    df = pd.DataFrame(data)
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    df["time"] = df["time"].astype("int64")
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    # the candle that is still forming: we do not scan it, but we must know how high it has traded
    forming = df[df["time"] + CANDLE_MS > now_ms()]
    live_high = float(forming["high"].max()) if len(forming) else 0.0
    df = df[df["time"] + CANDLE_MS <= now_ms()].reset_index(drop=True)
    out = df[["time", "open", "high", "low", "close"]].copy()
    out.attrs["live_high"] = live_high
    return out


# ------------------------------------------------------------------ strategy state machine
def scan_series(df, skip_activation_fill=True):
    """
    Same logic as ob_rob_strategy.run_ob_rob_backtest, but returns the ROBs that are
    still live at the last candle. With skip_activation_fill=True (live mode) an entry
    cannot fill on the candle that confirms the setup, because a real order can only be
    placed after that candle closes. With False it reproduces the backtest exactly.
    """
    o, h, l, c, t = (df[k].values for k in ("open", "high", "low", "close", "time"))
    growing, pending, active, trades = [], [], [], []
    n = len(df)
    for i in range(n):
        for gr in growing[:]:
            if c[i] > o[i]:
                gr["len"] += 1
                gr["ext"] = max(gr["ext"], h[i])
                gr["last"] = i
            else:
                if gr["len"] >= 2 and gr["ext"] - gr["ob_high"] >= gr["size"]:
                    pending.append(dict(ob_high=gr["ob_high"], ob_low=gr["ob_low"], size=gr["size"],
                                        c2_high=gr["ext"], ob_idx=gr["ob_idx"], ob_time=gr["ob_time"],
                                        c2_idx=gr["last"], dist=False, streak=0))
                growing.remove(gr)
        if i >= 1:
            ob_open, ob_close, ob_high, ob_low = o[i - 1], c[i - 1], h[i - 1], l[i - 1]
            size = ob_high - ob_low
            if ob_close < ob_open and c[i] > o[i] and size > 0:
                growing.append(dict(ob_high=ob_high, ob_low=ob_low, size=size, ob_idx=i - 1,
                                    ob_time=int(t[i - 1]), len=1, ext=h[i], last=i))
        for ps in pending[:]:
            if i > ps["c2_idx"]:
                if not ps["dist"] and (ps["ob_low"] - l[i]) >= ps["size"]:
                    ps["dist"] = True
                ps["streak"] = ps["streak"] + 1 if c[i] < ps["ob_low"] else 0
                if ps["dist"] and ps["streak"] >= 2:
                    sl = ps["c2_high"]
                    tp = ps["ob_low"] - (ps["c2_high"] - ps["ob_low"])
                    prices = {"top": ps["ob_high"], "bottom": ps["ob_low"],
                              "mid": (ps["ob_high"] + ps["ob_low"]) / 2.0}
                    active.append(dict(ob_idx=ps["ob_idx"], ob_time=ps["ob_time"], sl=sl, tp=tp,
                                       prices=prices,
                                       pct={k: abs(p - sl) / p for k, p in prices.items()},
                                       touched={k: False for k in ENTRY_LABELS},
                                       open=[], resolved=False, first_fill=None, act_idx=i))
                    pending.remove(ps)
        for rob in active[:]:
            if rob["resolved"]:
                continue
            bars = i - rob["ob_idx"]
            if not (skip_activation_fill and rob["act_idx"] == i):
                for label in ("top", "mid", "bottom"):
                    price = rob["prices"][label]
                    if not rob["touched"][label] and l[i] <= price <= h[i] and i > rob["ob_idx"]:
                        rob["touched"][label] = True
                        if MIN_BARS < bars <= MAX_BARS and rob["pct"][label] > MIN_RISK:
                            if rob["first_fill"] is None:
                                rob["first_fill"] = i
                            trades.append(dict(ob_idx=rob["ob_idx"], label=label, entry=price,
                                               sl=rob["sl"], tp=rob["tp"], fill_idx=i, outcome=None))
                            rob["open"].append(label)
            if rob["open"] and not rob["resolved"]:
                hit_tp = l[i] <= rob["tp"] <= h[i]
                hit_sl = l[i] <= rob["sl"] <= h[i]
                if hit_tp or hit_sl:
                    outcome = "SL" if hit_sl else "TP"
                    for tr in trades:
                        if tr["ob_idx"] == rob["ob_idx"] and tr["label"] in rob["open"] and tr["outcome"] is None:
                            tr["outcome"] = outcome
                    rob["resolved"] = True
            if not rob["resolved"]:
                if rob["first_fill"] is None:
                    if bars > MAX_BARS + 5:
                        rob["resolved"] = True
                elif i - rob["first_fill"] > MAX_BARS + 5:
                    rob["resolved"] = True
        active = [r for r in active if not r["resolved"]]
    return trades, active, n


def desired_entries(rob, last_idx):
    """Entries that should have a resting limit order right now."""
    bars_next = (last_idx + 1) - rob["ob_idx"]
    out = []
    if not (MIN_BARS < bars_next <= MAX_BARS):
        return out
    for label in ENTRY_LABELS:
        if not rob["touched"][label] and rob["pct"][label] > MIN_RISK:
            out.append(label)
    return out


def make_cid(symbol, ob_time, label):
    base = "".join(ch for ch in symbol.split("-")[0] if ch.isalnum())
    return f"OR{base}{ob_time}{label[0]}"


# ------------------------------------------------------------------ account / exchange
def get_contracts():
    data = api("GET", "/openApi/swap/v2/quote/contracts", auth=False)
    return {d["symbol"]: d for d in data}


def get_equity():
    data = api("GET", "/openApi/swap/v2/user/balance")
    bal = data["balance"] if isinstance(data, dict) and "balance" in data else data
    if isinstance(bal, list):
        bal = [b for b in bal if b.get("asset") == "USDT"][0]
    return float(bal.get("equity") or bal.get("balance"))


def get_available_margin():
    data = api("GET", "/openApi/swap/v2/user/balance")
    bal = data["balance"] if isinstance(data, dict) and "balance" in data else data
    if isinstance(bal, list):
        bal = [b for b in bal if b.get("asset") == "USDT"][0]
    return float(bal.get("availableMargin") or 0)


def is_hedge_mode():
    data = api("GET", "/openApi/swap/v1/positionSide/dual")
    return str(data.get("dualSidePosition")).lower() == "true"


def get_open_orders():
    data = api("GET", "/openApi/swap/v2/trade/openOrders")
    return (data or {}).get("orders", []) if isinstance(data, dict) else (data or [])


def get_positions():
    data = api("GET", "/openApi/swap/v2/user/positions")
    return data or []


def report_activity(minutes=6):
    """Telegram ping for fills and closed trades in the last few minutes.
    Never lets a failure here stop the bot."""
    if DRY_RUN:
        return
    end = now_ms()
    start = end - minutes * 60 * 1000
    try:
        data = api("GET", "/openApi/swap/v2/user/income",
                   {"incomeType": "REALIZED_PNL", "startTime": start, "endTime": end, "limit": 100})
        rows = data if isinstance(data, list) else (data or {}).get("data", []) or []
        try:
            eq = float(get_equity())
        except Exception:
            eq = 0.0
        one_r = eq * RISK_PCT / 100.0
        for r in rows:
            pnl = float(r.get('income') or 0)
            icon = "🟢" if pnl > 0 else "🔴"
            outcome = "WIN" if pnl > 0 else "LOSS"
            lines = [f"{icon} TRADE CLOSED: {outcome}", f"Coin: {r.get('symbol')}",
                     f"Result: {pnl:+.2f} USDT"]
            if one_r > 0:
                lines.append(f"R: {pnl / one_r:+.2f}R (1R = about {one_r:.2f} USDT)")
            notify("\n".join(lines))
    except Exception as e:
        log(f"income check failed: {e}")
    try:
        data = api("GET", "/openApi/swap/v2/trade/allFillOrders",
                   {"startTs": start, "endTs": end, "tradingUnit": "COIN"})
        rows = (data or {}).get("fill_orders", []) if isinstance(data, dict) else (data or [])
        names = {"t": "TOP entry", "m": "MID entry", "b": "BOTTOM entry"}
        for f in rows:
            sym = f.get("symbol")
            side = str(f.get("side") or "")
            lines = [f"✅ ENTRY FILLED: {sym}"]
            try:
                oid = str(f.get("orderId") or "")
                od = api("GET", "/openApi/swap/v2/trade/order", {"symbol": sym, "orderId": oid})
                od = od.get("order", od) if isinstance(od, dict) else {}
                cid = str(od.get("clientOrderID") or od.get("clientOrderId") or "")
                if cid.startswith("OR") and cid[-1] in names:
                    lines.append(f"Entry: {names[cid[-1]]}")
                lines.append(f"{side} {f.get('qty')} @ {f.get('price')}")
                if od.get("stopLoss"):
                    lines.append(f"🛑 SL: {od.get('stopLoss')}")
                if od.get("takeProfit"):
                    lines.append(f"🎯 TP: {od.get('takeProfit')}")
            except Exception as e:
                log(f"fill detail failed: {e}")
                lines.append(f"{side} {f.get('qty')} @ {f.get('price')}")
            notify("\n".join(lines))
    except Exception as e:
        log(f"fills check failed: {e}")


def get_recent_cids(symbol, days=12, pprec=6):
    """Every client order id we have ever placed on this symbol recently (any status)."""
    out = set()
    end = now_ms()
    left = days
    while left > 0:                      # BingX allows max 7 days per query
        span = min(left, 6)
        start = end - span * 86400 * 1000
        data = api("GET", "/openApi/swap/v2/trade/allOrders",
                   {"symbol": symbol, "startTime": start, "endTime": end, "limit": 500})
        orders = (data or {}).get("orders", []) if isinstance(data, dict) else (data or [])
        out |= {str(o.get("clientOrderID") or o.get("clientOrderId") or "") for o in orders}
        out |= price_keys(symbol, orders, pprec)
        end = start
        left -= span
    return out - {""}


def price_keys(symbol, orders, pprec):
    """Backup duplicate check that does NOT depend on client order ids:
    one key per SELL order we have (any status) at a given price on this symbol."""
    keys = set()
    for o in orders:
        try:
            if str(o.get("side", "")).upper() == "SELL" and float(o.get("price") or 0) > 0:
                keys.add(f"{symbol}@{float(o['price']):.{pprec}f}")
        except Exception:
            pass
    return keys


def entry_key(symbol, price, pprec):
    return f"{symbol}@{round(price, pprec):.{pprec}f}"


def order_cid(o):
    return str(o.get("clientOrderID") or o.get("clientOrderId") or "")


def fmt(x, prec):
    return f"{x:.{prec}f}"


def floor_qty(q, prec):
    f = 10 ** prec
    return math.floor(q * f + 1e-9) / f


def place_entry(symbol, rob, label, equity, spec, hedge):
    pprec = int(spec.get("pricePrecision", 4))
    qprec = int(spec.get("quantityPrecision", 0))
    entry = round(rob["prices"][label], pprec)
    sl = round(rob["sl"], pprec)
    tp = round(rob["tp"], pprec)
    risk_per_unit = abs(entry - sl)
    if risk_per_unit <= 0:
        return False, "zero stop distance"
    qty = floor_qty((equity * RISK_PCT / 3.0) / risk_per_unit, qprec)
    min_qty = float(spec.get("tradeMinQuantity", 0) or 0)
    min_usdt = float(spec.get("tradeMinUSDT", 0) or 0)
    if qty <= 0 or qty < min_qty or qty * entry < min_usdt:
        return False, f"size too small (qty {qty}, min {min_qty}, min usdt {min_usdt})"
    cid = make_cid(symbol, rob["ob_time"], label)
    params = {
        "symbol": symbol, "side": "SELL", "positionSide": "SHORT" if hedge else "BOTH",
        "type": "LIMIT", "quantity": fmt(qty, qprec), "price": fmt(entry, pprec),
        "timeInForce": "GTC", "clientOrderID": cid,
        "stopLoss": json.dumps({"type": "STOP_MARKET", "stopPrice": sl, "price": sl,
                                "workingType": "MARK_PRICE"}, separators=(",", ":")),
        "takeProfit": json.dumps({"type": "TAKE_PROFIT_MARKET", "stopPrice": tp, "price": tp,
                                  "workingType": "MARK_PRICE"}, separators=(",", ":")),
    }
    desc = f"{symbol} SELL LIMIT {label} qty {fmt(qty, qprec)} @ {fmt(entry, pprec)}  SL {sl}  TP {tp}  [{cid}]"
    if DRY_RUN:
        log("DRY RUN, would place: " + desc)
        return True, desc
    api("POST", "/openApi/swap/v2/trade/order", params)
    return True, desc


def pick_leverage(rob, labels, equity):
    """Leverage for one setup. Enough to afford the positions, never so high that
    liquidation (about 0.8/leverage away) would come before the stop loss."""
    sl = rob["sl"]
    total_notional = 0.0
    worst_stop_frac = 0.0
    for lb in labels:
        entry = rob["prices"][lb]
        dist = abs(entry - sl)
        if dist <= 0:
            continue
        total_notional += (equity * RISK_PCT / 3.0) * entry / dist
        worst_stop_frac = max(worst_stop_frac, dist / entry)
    if total_notional <= 0:
        return None, "no valid entries"
    margin_budget = equity * 0.8 / max(MAX_OPEN_SETUPS, 1)   # keep 20% of the account free
    needed = max(1, math.ceil(total_notional / margin_budget))
    safe_max = max(1, min(MAX_LEVERAGE, int(0.8 / worst_stop_frac)))
    if needed > safe_max:
        return None, (f"needs {needed}x to afford (position ${total_notional:.0f}) but only "
                      f"{safe_max}x is safe for a {worst_stop_frac*100:.1f}% stop")
    return needed, f"{needed}x (position ${total_notional:.0f}, widest stop {worst_stop_frac*100:.1f}%, safe max {safe_max}x)"


def ensure_margin_and_leverage(symbol, hedge, leverage=None):
    leverage = leverage or LEVERAGE
    for path, p in (("/openApi/swap/v2/trade/marginType", {"symbol": symbol, "marginType": "ISOLATED"}),
                    ("/openApi/swap/v2/trade/leverage",
                     {"symbol": symbol, "side": "SHORT" if hedge else "BOTH", "leverage": leverage})):
        try:
            api("POST", path, p)
        except Exception as e:
            log(f"  note: {path} for {symbol}: {e}")



# ------------------------------------------------------------------ order book selection
BOOK_BUCKET = float(os.environ.get("BOOK_BUCKET_PCT", "1")) / 100.0   # setups within the same 1% distance band tie, then list order decides


def select_book(cands, slots, budget):
    """Decide which setups (one per coin) get limit orders on BingX.
    cands: list of dicts with keys: key, rank (list position, 0 = best), dist (fraction price must move up
    to reach the setup's nearest entry), need (margin needed).
    Closest setup wins; setups in the same distance band are ordered by list rank.
    Returns the set of keys that go on the book."""
    order = sorted(cands, key=lambda c: (int(c["dist"] / BOOK_BUCKET), c["rank"], c["dist"]))
    chosen, used = set(), 0.0
    for c in order:
        if len(chosen) >= slots:
            break
        if budget is not None and used + c["need"] > budget:
            continue                       # does not fit, a later (farther / lower) one might
        chosen.add(c["key"])
        used += c["need"]
    return chosen

# ------------------------------------------------------------------ main run
def run():
    log(f"=== run start | DRY_RUN={DRY_RUN} RISK_PCT={RISK_PCT*100:.2f}% MAX_OPEN={MAX_OPEN_SETUPS} "
        f"coins={len(approved_list())} ===")
    contracts = get_contracts()
    equity = get_equity()
    hedge = is_hedge_mode()
    open_orders = get_open_orders()
    positions = get_positions()
    log(f"equity {equity:.2f} USDT | hedge mode: {hedge} | open orders: {len(open_orders)} | positions: {len(positions)}")
    report_activity()

    # 1. scan every approved coin
    setups = []          # (priority, symbol, rob, last_idx)
    desired_cids = set()
    cid_info = {}
    failed_symbols = set()
    last_close_by = {}
    for rank, symbol in enumerate(approved_list()):
        if symbol not in contracts:
            log(f"  {symbol}: not listed on BingX perpetuals, skipped")
            continue
        try:
            df = fetch_closed_candles(symbol)
            if len(df) < 120:
                log(f"  {symbol}: only {len(df)} candles, skipped")
                continue
            _, robs, n = scan_series(df, skip_activation_fill=True)
            last_idx = n - 1
            last_close = float(df["close"].iloc[-1])
            last_close_by[symbol] = last_close
            live_high = float(df.attrs.get("live_high", 0.0))
            for rob in robs:
                want = desired_entries(rob, last_idx)
                # an entry the current (still forming) candle has already traded up to counts as tested: leave it
                tested_now = [lb for lb in want if rob["prices"][lb] <= max(live_high, last_close)]
                if tested_now:
                    log(f"  {symbol}: entries {tested_now} already tested by the current candle, left alone")
                    want = [lb for lb in want if lb not in tested_now]
                if want and last_close <= rob["tp"]:
                    log(f"  {symbol}: setup {rob['ob_time']} skipped, price already below its take profit")
                    want = []
                elif want and last_close >= rob["sl"]:
                    log(f"  {symbol}: setup {rob['ob_time']} skipped, price already above its stop loss")
                    want = []
                for label in want:
                    cid = make_cid(symbol, rob["ob_time"], label)
                    desired_cids.add(cid)
                    cid_info[cid] = (symbol, rob["ob_time"], label)
                setups.append((rank, symbol, rob, last_idx, want))
            if robs:
                log(f"  {symbol}: {len(robs)} live setup(s)")
        except Exception as e:
            log(f"  {symbol}: scan failed: {e}")
            failed_symbols.add(symbol)
        time.sleep(0.15)

    # 1b. choose which setups are on the book: closest setup wins, list order breaks ties
    ours_open0 = [o for o in open_orders if order_cid(o).startswith("OR")
                  and o.get("symbol") in approved_list()]
    open_cids0 = {order_cid(o) for o in ours_open0}
    real_syms0 = set()
    for p in positions:
        try:
            if abs(float(p.get("positionAmt") or 0)) > 0:
                real_syms0.add(p.get("symbol"))
        except Exception:
            pass
    try:
        free_now = get_available_margin()
    except Exception as e:
        log(f"could not read available margin: {e}")
        free_now = None
    pos_setup_count = 0
    cands = []          # one candidate per coin: its closest valid setup
    best_per_coin = {}
    for idx, (rank, symbol, rob, last_idx, want) in enumerate(setups):
        pp0 = int(contracts[symbol].get("pricePrecision", 6))
        has_pos0 = bool(rob["open"]) and symbol in real_syms0
        if has_pos0:
            pos_setup_count += 1              # an open trade keeps its setup untouched
            continue
        if not want or symbol in real_syms0:
            if symbol in real_syms0:
                setups[idx] = (rank, symbol, rob, last_idx, [])     # coin already in a trade, no second setup
            continue
        lc = last_close_by.get(symbol)
        if not lc:
            continue
        dist = max(0.0, (min(rob["prices"][lb] for lb in want) - lc) / lc)
        if symbol not in best_per_coin or dist < best_per_coin[symbol][0]:
            best_per_coin[symbol] = (dist, idx)
    resting_margin = 0.0
    for symbol, (dist, idx) in best_per_coin.items():
        rank, _, rob, last_idx, want = setups[idx]
        lev = LEVERAGE
        if AUTO_LEVERAGE:
            full_set0 = [lb for lb in ENTRY_LABELS if rob["pct"][lb] > MIN_RISK]
            lev, _why = pick_leverage(rob, full_set0, equity)
            if lev is None:
                continue
        need = 0.0
        for lb in want:
            d = abs(rob["prices"][lb] - rob["sl"])
            if d > 0:
                need += (equity * RISK_PCT / 3.0) * rob["prices"][lb] / d / max(lev, 1)
        pp0 = int(contracts[symbol].get("pricePrecision", 6))
        okeys = price_keys(symbol, open_orders, pp0)
        resting = any(make_cid(symbol, rob["ob_time"], lb) in open_cids0
                      or entry_key(symbol, rob["prices"][lb], pp0) in okeys for lb in ENTRY_LABELS)
        if resting:
            resting_margin += need
        cands.append(dict(key=idx, rank=rank, dist=dist, need=need, symbol=symbol))
    pos_setup_count = max(pos_setup_count, len(real_syms0))      # every real open trade counts, even if its setup has expired
    slots = max(MAX_OPEN_SETUPS - pos_setup_count, 0)
    budget = None if free_now is None else free_now + resting_margin
    chosen = select_book(cands, slots, budget)
    for c in sorted(cands, key=lambda c: (int(c["dist"] / BOOK_BUCKET), c["rank"])):
        log(f"  book: {c['symbol']} {'ON ' if c['key'] in chosen else 'off'} "
            f"(price {c['dist']*100:.1f}% below its nearest entry, list #{c['rank']+1}, needs ~{c['need']:.2f} margin)")
    for c in cands:
        if c["key"] not in chosen:
            rank, symbol, rob, last_idx, want = setups[c["key"]]
            setups[c["key"]] = (rank, symbol, rob, last_idx, [])
    # setups that are not the coin's closest are off the book too
    keep_idx = {idx for (_d, idx) in best_per_coin.values()}
    for idx, (rank, symbol, rob, last_idx, want) in enumerate(setups):
        if want and idx not in keep_idx and not (bool(rob["open"]) and symbol in real_syms0):
            setups[idx] = (rank, symbol, rob, last_idx, [])
    desired_cids = set()
    for rank, symbol, rob, last_idx, want in setups:
        for lb in want:
            desired_cids.add(make_cid(symbol, rob["ob_time"], lb))

    # 2. cancel our stale orders
    ours_open = [o for o in open_orders if order_cid(o).startswith("OR")
                 and o.get("symbol") in approved_list()]
    for o in ours_open:
        if o.get("symbol") in failed_symbols:
            continue                      # scan failed this run, do not touch its orders
        if order_cid(o) not in desired_cids:
            msg = f"cancel stale order {o.get('symbol')} {order_cid(o)} @ {o.get('price')}"
            if DRY_RUN:
                log("DRY RUN, would " + msg)
            else:
                try:
                    api("DELETE", "/openApi/swap/v2/trade/order",
                        {"symbol": o["symbol"], "orderId": o["orderId"]})
                    notify("Cancelled: " + msg)
                except Exception as e:
                    log(f"  cancel failed: {e}")

    # 3. which setups already occupy a slot
    open_cids = {order_cid(o) for o in ours_open}
    real_short_symbols = set()
    for p in positions:
        try:
            if abs(float(p.get("positionAmt") or 0)) > 0:
                real_short_symbols.add(p.get("symbol"))
        except Exception:
            pass
    occupied = 0
    pos_setups = 0
    for rank, symbol, rob, last_idx, want in setups:
        # only REAL positions / orders on BingX count, not simulated fills from the chart scan
        has_pos = bool(rob["open"]) and symbol in real_short_symbols
        pp = int(contracts[symbol].get("pricePrecision", 6))
        open_price_keys = price_keys(symbol, open_orders, pp)
        has_ord = any(make_cid(symbol, rob["ob_time"], lb) in open_cids
                      or entry_key(symbol, rob["prices"][lb], pp) in open_price_keys
                      for lb in ENTRY_LABELS)
        if has_pos:
            pos_setups += 1
        if has_pos or has_ord:
            occupied += 1
    pos_setups = max(pos_setups, len(real_short_symbols))
    log(f"setups with a real position: {pos_setups} / {MAX_OPEN_SETUPS} | "
        f"with position or resting orders: {occupied} / {MAX_TOTAL_SETUPS}")

    try:
        free_margin = get_available_margin()
    except Exception as e:
        log(f"could not read available margin: {e}")
        free_margin = None
    # 4. place orders for new setups (best-ranked coins first)
    for rank, symbol, rob, last_idx, want in sorted(setups, key=lambda s: s[0]):
        if not want:
            continue
        cids = {lb: make_cid(symbol, rob["ob_time"], lb) for lb in want}
        try:
            pprec = int(contracts[symbol].get("pricePrecision", 6))
            placed_before = get_recent_cids(symbol, pprec=pprec)
            placed_before |= price_keys(symbol, open_orders, pprec)    # currently open orders too
        except Exception as e:
            log(f"Could not check order history for {symbol}, NOT placing (safety): {e}")
            continue
        todo = [lb for lb in want if cids[lb] not in placed_before
                and entry_key(symbol, rob["prices"][lb], pprec) not in placed_before]
        if not todo:
            continue
        already_in = (bool(rob["open"]) and symbol in real_short_symbols) or any(
            make_cid(symbol, rob["ob_time"], lb) in placed_before
            or entry_key(symbol, rob["prices"][lb], pprec) in placed_before for lb in ENTRY_LABELS)
        if not already_in:
            if pos_setups >= MAX_OPEN_SETUPS:
                log(f"  {symbol}: new setup skipped, already {pos_setups} open positions (max {MAX_OPEN_SETUPS})")
                continue
            if occupied >= MAX_TOTAL_SETUPS:
                log(f"  {symbol}: new setup skipped, already {occupied} setups with orders (max {MAX_TOTAL_SETUPS})")
                continue
            occupied += 1
        lev = LEVERAGE
        if AUTO_LEVERAGE:
            full_set = [lb for lb in ENTRY_LABELS if rob["pct"][lb] > MIN_RISK]   # whole setup, so leverage stays stable
            lev, why = pick_leverage(rob, full_set, equity)
            if lev is None:
                log(f"{symbol}: setup skipped, {why}")
                if not already_in:
                    occupied -= 1
                continue
            log(f"  {symbol}: leverage {why}")
        # skip quietly if there is not enough free margin for the orders we are about to place
        need_margin = 0.0
        for lb in todo:
            d = abs(rob["prices"][lb] - rob["sl"])
            if d > 0:
                need_margin += (equity * RISK_PCT / 3.0) * rob["prices"][lb] / d / max(lev, 1)
        if not DRY_RUN and free_margin is not None and free_margin < need_margin * 1.05:
            log(f"  {symbol}: not enough free margin (need ~{need_margin:.2f}, free {free_margin:.2f}), skipped")
            if not already_in:
                occupied -= 1
            continue
        if free_margin is not None:
            free_margin -= need_margin
        busy_symbols = real_short_symbols | {o.get("symbol") for o in open_orders}
        if not DRY_RUN and symbol not in busy_symbols:      # never change leverage under an open trade or order
            ensure_margin_and_leverage(symbol, hedge, lev)
        for lb in todo:
            try:
                ok, desc = place_entry(symbol, rob, lb, equity, contracts[symbol], hedge)
                if ok:
                    notify(("[DRY RUN] " if DRY_RUN else "") + "New order: " + desc)
                else:
                    log(f"  {symbol} {lb}: not placed: {desc}")
            except Exception as e:
                log(f"ORDER FAILED {symbol} {lb}: {e}")

    # 5. make sure every open short has a stop loss
    protect_positions(setups, positions, hedge, contracts)
    log("=== run end ===")


def protect_positions(setups, positions, hedge, contracts):
    shorts = {}
    for p in positions:
        amt = float(p.get("positionAmt") or 0)
        side = str(p.get("positionSide", "")).upper()
        if amt != 0 and (side == "SHORT" or (side == "BOTH" and amt < 0)):
            shorts[p["symbol"]] = abs(amt)
    if not shorts:
        return
    try:
        orders = get_open_orders()
    except Exception as e:
        log(f"  protect: could not read orders: {e}")
        return
    for symbol, amt in shorts.items():
        if symbol not in approved_list():
            continue
        stops = [o for o in orders if o.get("symbol") == symbol and "STOP" in str(o.get("type", "")).upper()]
        if stops:
            continue
        rob = next((s[2] for s in setups if s[1] == symbol and s[2]["open"]), None)
        if rob is None:
            notify(f"WARNING: open short on {symbol} has NO stop order and no live setup found. Check it by hand.")
            continue
        pprec = int(contracts[symbol].get("pricePrecision", 4))
        sl = round(rob["sl"], pprec)
        tp = round(rob["tp"], pprec)
        for typ, price in (("STOP_MARKET", sl), ("TAKE_PROFIT_MARKET", tp)):
            params = {"symbol": symbol, "side": "BUY", "positionSide": "SHORT" if hedge else "BOTH",
                      "type": typ, "stopPrice": fmt(price, pprec), "quantity": amt,
                      "workingType": "MARK_PRICE"}
            if not hedge:
                params["reduceOnly"] = "true"
            if DRY_RUN:
                log(f"DRY RUN, would add missing {typ} on {symbol} @ {price}")
            else:
                try:
                    api("POST", "/openApi/swap/v2/trade/order", params)
                    notify(f"Added missing {typ} on {symbol} @ {price}")
                except Exception as e:
                    notify(f"COULD NOT add {typ} on {symbol}: {e}")


# ------------------------------------------------------------------ read-only connection test
def check():
    log("=== CONNECTION CHECK (read-only, places nothing) ===")
    log(f"API key set: {bool(API_KEY)} | secret set: {bool(API_SECRET)} | DRY_RUN={DRY_RUN}")
    tests = [
        ("contracts (public)", lambda: len(get_contracts())),
        ("balance / equity", get_equity),
        ("position mode (hedge?)", is_hedge_mode),
        ("open orders", lambda: len(get_open_orders())),
        ("positions", lambda: len(get_positions())),
        ("order history (allOrders)", lambda: len(get_recent_cids("BTC-USDT"))),
        ("4h candles ILV-USDT", lambda: len(fetch_closed_candles("ILV-USDT"))),
    ]
    for name, fn in tests:
        try:
            log(f"OK    {name}: {fn()}")
        except Exception as e:
            log(f"FAIL  {name}: {e}")
    contracts = {}
    try:
        contracts = get_contracts()
    except Exception:
        pass
    for s in approved_list():
        spec = contracts.get(s)
        log(f"  {s}: {'listed' if spec else 'NOT LISTED'}" +
            (f" | price decimals {spec.get('pricePrecision')} qty decimals {spec.get('quantityPrecision')} "
             f"min qty {spec.get('tradeMinQuantity')}" if spec else ""))
    log("=== check done ===")


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "check":
            check()
        else:
            if not API_KEY or not API_SECRET:
                raise SystemExit("BINGX_API_KEY and BINGX_API_SECRET are not set in Render Environment.")
            run()
    except SystemExit:
        raise
    except Exception as e:
        traceback.print_exc()
        notify(f"BOT ERROR: {e}")
        raise
