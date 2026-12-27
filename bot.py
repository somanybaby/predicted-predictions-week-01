#!/usr/bin/env python3
"""predicted.gg prediction markets week-01 trading bot."""

import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP

API_BASE = "https://api.predicted.gg"
GAMMA_BASE = "https://gamma-api.polymarket.com"
ASSET_CLASS = "prediction"
ORDER_TYPE = "limit"
TIME_IN_FORCE = "gtc"

POLL_SECONDS = 60
PROFIT_LOCK_THRESHOLD = Decimal("0.008")
LOSS_BRAKE_THRESHOLD = Decimal("-0.004")

MIN_ENTRY_PRICE = Decimal("0.25")
MAX_ENTRY_PRICE = Decimal("0.75")
MIN_GAMMA_VOLUME = Decimal("5000")
MIN_HOURS_TO_END = 12.0
MAX_HOURS_TO_END = 60.0 * 24.0
EXIT_HOURS_BEFORE_END = 6.0

PRICE_WINDOW_SECONDS = 2 * 3600
MIN_OBSERVATIONS = 3
MOMENTUM_THRESHOLD = Decimal("0.03")

TAKE_PROFIT_DELTA = Decimal("0.10")
STOP_LOSS_DELTA = Decimal("0.08")
LIMIT_SLIPPAGE = Decimal("0.01")
MIN_LIMIT_PRICE = Decimal("0.01")
MAX_LIMIT_PRICE = Decimal("0.99")

TARGET_NOTIONAL = Decimal("1000")
MAX_OPEN_POSITIONS = 12
MAX_TOTAL_EXPOSURE = Decimal("15000")
MAX_ORDER_EQUITY_FRACTION = Decimal("0.25")

GAMMA_DISCOVERY_REFRESH_SECONDS = 1800
GAMMA_BATCH_SIZE = 25

API_KEY = os.environ.get("CT_API_KEY", "")
TAG_PREFIX = os.environ.get("TAG_PREFIX", "")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
LOG_FILE = os.environ.get("LOG_FILE", "bot.log")
DRY = os.environ.get("DRY", "") == "1"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def utc_now():
    return datetime.now(timezone.utc)


def log(msg):
    line = f"{utc_now().isoformat()} {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"STATE load failed: {e}")
    return {}


def save_state(state):
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log(f"STATE save failed: {e}")


STATE = load_state()
STATE.setdefault("seq", 0)
STATE.setdefault("segment_date", None)
STATE.setdefault("equity_start", None)
STATE.setdefault("profit_lock", False)
STATE.setdefault("loss_brake", False)
STATE.setdefault("positions_meta", {})
STATE.setdefault("price_history", {})
STATE.setdefault("gamma_map", {})
STATE.setdefault("gamma_discovery_ts", 0)


def next_client_order_id():
    if not TAG_PREFIX:
        log("ORDER blocked: TAG_PREFIX is not set, refusing to send untagged order")
        return None
    STATE["seq"] = int(STATE.get("seq", 0)) + 1
    save_state(STATE)
    return f"{TAG_PREFIX}.{STATE['seq']}"


def http_request(method, url, headers=None, body=None, timeout=20):
    headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except Exception:
                    return {"raw": raw}
        except urllib.error.HTTPError as e:
            last_err = e
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            if e.code == 429:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait = float(retry_after) if retry_after else 5.0
                except Exception:
                    wait = 5.0
                log(f"HTTP 429 {method} {url} retry_after={wait}")
                if attempt < 2:
                    time.sleep(wait)
                    continue
            else:
                log(f"HTTP {e.code} {method} {url}: {e} {err_body}")
                if attempt < 2 and e.code >= 500:
                    time.sleep(1 * (2 ** attempt))
                    continue
                break
        except Exception as e:
            last_err = e
            log(f"HTTP error {method} {url}: {e}")
            if attempt < 2:
                time.sleep(1 * (2 ** attempt))
                continue
    if last_err is not None:
        raise last_err
    raise RuntimeError(f"request failed: {method} {url}")


def api_headers():
    return {"Authorization": f"Bearer {API_KEY}", "User-Agent": BROWSER_UA}


def api_get(path):
    return http_request("GET", API_BASE + path, headers=api_headers())


def gamma_get(path):
    return http_request("GET", GAMMA_BASE + path, headers={"User-Agent": BROWSER_UA})


def to_decimal(value):
    try:
        if value is None or value == "":
            return None
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def decimal_to_str(d):
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def snap_to_increment(value, increment, rounding=ROUND_HALF_UP):
    if increment is None or increment <= 0:
        return value
    steps = (value / increment).to_integral_value(rounding=rounding)
    return steps * increment


def extract_list(data, key):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("items", key, "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def get_account():
    data = api_get("/v1/account")
    if not isinstance(data, dict):
        raise RuntimeError(f"unexpected account payload: {type(data)}")
    return data


def get_positions_raw():
    data = api_get("/v1/positions")
    return extract_list(data, "positions")


def get_orders_raw(status=None):
    path = "/v1/orders?limit=100"
    if status:
        path += "&" + urllib.parse.urlencode({"status": status})
    data = api_get(path)
    return extract_list(data, "orders")


def get_open_prediction_orders():
    """Return open (accepted / partially_filled) orders strictly for asset_class == 'prediction'."""
    orders = get_orders_raw(status="open")
    result = []
    for o in orders:
        if not isinstance(o, dict):
            continue
        if o.get("asset_class") != ASSET_CLASS:
            continue
        if o.get("status") not in ("accepted", "partially_filled"):
            continue
        result.append(o)
    return result


def fetch_prediction_instruments():
    """Paginate all open prediction instruments from predicted.gg."""
    all_items = []
    cursor = None
    for _ in range(50):
        params = {
            "asset_class": ASSET_CLASS,
            "resolution_status": "open",
            "limit": "100",
        }
        if cursor:
            params["cursor"] = cursor
        qs = urllib.parse.urlencode(params)
        data = api_get(f"/v1/instruments?{qs}")
        items = extract_list(data, "instruments")
        for it in items:
            if not isinstance(it, dict):
                continue
            if it.get("asset_class") != ASSET_CLASS:
                continue
            all_items.append(it)
        has_more = bool(data.get("has_more")) if isinstance(data, dict) else False
        next_cursor = data.get("next_cursor") if isinstance(data, dict) else None
        if not has_more or not next_cursor or not items:
            break
        cursor = next_cursor
    return all_items


def normalize_question(text):
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    s = s.lower().strip()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_iso_utc(ts_str):
    if not ts_str:
        return None
    try:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_gamma_market(m):
    """Extract live yes/no outcome prices, volume, endDate, and active/closed flags."""
    if not isinstance(m, dict):
        return None
    outcomes = m.get("outcomes")
    prices = m.get("outcomePrices")
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except Exception:
            outcomes = []
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except Exception:
            prices = []
    outcome_prices = {}
    if isinstance(outcomes, list) and isinstance(prices, list) and len(outcomes) == len(prices):
        for o, p in zip(outcomes, prices):
            side = str(o).strip().lower()
            pd = to_decimal(p)
            if side in ("yes", "no") and pd is not None:
                outcome_prices[side] = pd
    vol = to_decimal(m.get("volumeNum"))
    if vol is None:
        vol = to_decimal(m.get("volume")) or Decimal("0")
    return {
        "id": str(m.get("id") or ""),
        "question": m.get("question") or "",
        "outcome_prices": outcome_prices,
        "volume": vol,
        "end_date": parse_iso_utc(m.get("endDate")),
        "end_date_raw": m.get("endDate") or "",
        "active": bool(m.get("active", True)),
        "closed": bool(m.get("closed", False)),
    }


def discover_gamma_mapping(unique_names):
    """Map predicted.gg instrument names to Polymarket Gamma market IDs."""
    gamma_map = STATE.setdefault("gamma_map", {})
    now_ts = time.time()
    last_ts = float(STATE.get("gamma_discovery_ts") or 0)
    missing = [n for n in unique_names if n not in gamma_map]
    if not missing and (now_ts - last_ts) < GAMMA_DISCOVERY_REFRESH_SECONDS:
        return

    need_names = unique_names if (now_ts - last_ts) >= GAMMA_DISCOVERY_REFRESH_SECONDS else missing
    if not need_names:
        return

    by_exact = {}
    by_norm = {}
    # 1. Fast bulk fetch of top 500 active Gamma markets by volume
    for page in range(5):
        offset = page * 100
        try:
            batch = gamma_get(
                f"/markets?active=true&closed=false&limit=100&offset={offset}"
                f"&order=volumeNum&ascending=false"
            )
        except Exception as e:
            log(f"GAMMA bulk page={page} failed: {e}")
            break
        if not isinstance(batch, list) or not batch:
            break
        for m in batch:
            if not isinstance(m, dict):
                continue
            q = m.get("question") or ""
            mid = m.get("id")
            if not q or not mid:
                continue
            if q not in by_exact:
                by_exact[q] = str(mid)
            nq = normalize_question(q)
            if nq and nq not in by_norm:
                by_norm[nq] = str(mid)

    still_missing = []
    for name in need_names:
        if name in by_exact:
            gamma_map[name] = by_exact[name]
        else:
            still_missing.append(name)

    # 2. Targeted /public-search?q= fallback for remaining names (exact preferred, normalized fallback)
    for name in still_missing:
        try:
            qs = urllib.parse.urlencode({"q": name})
            res = gamma_get(f"/public-search?{qs}")
        except Exception as e:
            log(f"GAMMA search failed name={name!r}: {e}")
            continue
        cands = []
        if isinstance(res, dict):
            for ev in (res.get("events") or []):
                if isinstance(ev, dict):
                    cands.extend(ev.get("markets") or [])
            cands.extend(res.get("markets") or [])
        matched_id = None
        for m in cands:
            if isinstance(m, dict) and m.get("question") == name and m.get("id"):
                matched_id = str(m["id"])
                break
        if matched_id is None:
            nn = normalize_question(name)
            for m in cands:
                if isinstance(m, dict) and normalize_question(m.get("question")) == nn and m.get("id"):
                    matched_id = str(m["id"])
                    break
        if matched_id is None:
            nn = normalize_question(name)
            if nn in by_norm:
                matched_id = by_norm[nn]
        if matched_id is not None:
            gamma_map[name] = matched_id

    STATE["gamma_discovery_ts"] = now_ts
    save_state(STATE)
    matched_cnt = sum(1 for n in unique_names if n in gamma_map)
    log(f"GAMMA discovery mapped={matched_cnt}/{len(unique_names)} unique questions")


def fetch_gamma_markets_for_instruments(instruments):
    """Fetch live Gamma market data for all mapped instruments in fast ID batches."""
    unique_names = sorted({it.get("name") for it in instruments if it.get("name")})
    if not unique_names:
        return {}
    discover_gamma_mapping(unique_names)
    gamma_map = STATE.get("gamma_map", {})

    id_to_names = {}
    for name in unique_names:
        mid = gamma_map.get(name)
        if mid:
            id_to_names.setdefault(str(mid), []).append(name)

    all_ids = sorted(id_to_names.keys())
    if not all_ids:
        return {}

    markets_by_name = {}
    for i in range(0, len(all_ids), GAMMA_BATCH_SIZE):
        chunk = all_ids[i:i + GAMMA_BATCH_SIZE]
        qs = urllib.parse.urlencode([("id", mid) for mid in chunk])
        try:
            batch = gamma_get(f"/markets?{qs}&limit=100")
        except Exception as e:
            log(f"GAMMA batch fetch failed chunk={i}: {e}")
            return {}
        if not isinstance(batch, list):
            continue
        for m in batch:
            parsed = parse_gamma_market(m)
            if not parsed or not parsed["id"]:
                continue
            for name in id_to_names.get(parsed["id"], []):
                markets_by_name[name] = parsed
    return markets_by_name


def position_symbol(pos):
    return pos.get("symbol") or pos.get("ticker") or ""


def position_qty(pos):
    for k in ("qty", "quantity", "shares", "size"):
        if k in pos and pos[k] is not None:
            d = to_decimal(pos[k])
            if d is not None:
                return d
    return Decimal("0")


def position_avg_price(pos):
    for k in ("avg_cost", "avg_entry_price", "average_entry_price",
              "avg_price", "average_price", "entry_price"):
        if k in pos and pos[k] is not None:
            d = to_decimal(pos[k])
            if d is not None and d > 0:
                return d
    return None


def filtered_prediction_positions():
    """Fetch GET /v1/positions strictly filtered to asset_class == 'prediction'."""
    raw = get_positions_raw()
    result = {}
    for pos in raw:
        if not isinstance(pos, dict):
            continue
        if pos.get("asset_class") != ASSET_CLASS:
            continue
        sym = position_symbol(pos)
        if not sym:
            continue
        qty = position_qty(pos)
        if qty == 0:
            continue
        result[sym] = {
            "qty": qty,
            "avg_cost": position_avg_price(pos),
            "mark_price": to_decimal(pos.get("mark_price")),
            "outcome_side": (pos.get("outcome_side") or "").lower(),
            "raw": pos,
        }
    return result


def record_price_observation(symbol, price_d, now_ts):
    """Append (ts, price) to persisted price_history and prune old samples."""
    hist = STATE.setdefault("price_history", {})
    series = hist.setdefault(symbol, [])
    series.append([int(now_ts), decimal_to_str(price_d)])
    cutoff = now_ts - (PRICE_WINDOW_SECONDS + 900)
    series = [pt for pt in series if isinstance(pt, list) and len(pt) == 2 and pt[0] >= cutoff]
    if len(series) > 200:
        series = series[-200:]
    hist[symbol] = series
    return series


def momentum_signal(series, now_ts):
    """Return (triggered, delta, obs_count) over the last ~2h observed window."""
    cutoff = now_ts - PRICE_WINDOW_SECONDS
    window = []
    for pt in series:
        if not isinstance(pt, list) or len(pt) != 2:
            continue
        ts, p_str = pt
        if ts < cutoff:
            continue
        pd = to_decimal(p_str)
        if pd is not None:
            window.append((ts, pd))
    if len(window) < MIN_OBSERVATIONS:
        return False, Decimal("0"), len(window)
    first_price = window[0][1]
    last_price = window[-1][1]
    delta = last_price - first_price
    if last_price < MIN_ENTRY_PRICE or last_price > MAX_ENTRY_PRICE:
        return False, delta, len(window)
    return delta >= MOMENTUM_THRESHOLD, delta, len(window)


def compute_limit_price(gamma_price, side, price_increment):
    inc = price_increment if (price_increment and price_increment > 0) else Decimal("0.001")
    if side == "buy":
        raw = min(gamma_price + LIMIT_SLIPPAGE, MAX_LIMIT_PRICE)
        snapped = snap_to_increment(raw, inc, rounding=ROUND_HALF_UP)
        if snapped > MAX_LIMIT_PRICE:
            snapped = snap_to_increment(MAX_LIMIT_PRICE, inc, rounding=ROUND_DOWN)
        return max(snapped, MIN_LIMIT_PRICE)
    else:
        raw = max(gamma_price - LIMIT_SLIPPAGE, MIN_LIMIT_PRICE)
        snapped = snap_to_increment(raw, inc, rounding=ROUND_HALF_UP)
        if snapped < MIN_LIMIT_PRICE:
            snapped = MIN_LIMIT_PRICE
        return min(snapped, MAX_LIMIT_PRICE)


def place_limit_order(symbol, side, qty, limit_price, equity, position_effect=None):
    if equity is None or equity <= 0:
        log(f"ORDER blocked {symbol} {side}: current equity unavailable ({equity})")
        return False
    qty_d = qty if isinstance(qty, Decimal) else to_decimal(qty)
    price_d = limit_price if isinstance(limit_price, Decimal) else to_decimal(limit_price)
    if qty_d is None or qty_d <= 0 or price_d is None or price_d <= 0:
        log(f"ORDER blocked {symbol} {side}: invalid qty={qty_d} limit_price={price_d}")
        return False
    notional = qty_d * price_d
    max_order_notional = equity * MAX_ORDER_EQUITY_FRACTION
    if notional > max_order_notional:
        log(
            f"ORDER blocked {symbol} {side}: notional={decimal_to_str(notional)} "
            f"> 25% equity ({decimal_to_str(max_order_notional)})"
        )
        return False

    client_order_id = next_client_order_id()
    if client_order_id is None:
        return False

    order = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": ORDER_TYPE,
        "time_in_force": TIME_IN_FORCE,
        "qty": decimal_to_str(qty_d),
        "limit_price": decimal_to_str(price_d),
    }
    if position_effect:
        order["position_effect"] = position_effect

    if DRY:
        log(f"DRY order: {json.dumps(order)}")
        print(f"DRY order: {json.dumps(order)}", flush=True)
        return True
    if not API_KEY:
        log(f"ORDER blocked {symbol} {side}: CT_API_KEY not set")
        return False
    try:
        resp = http_request(
            "POST", API_BASE + "/v1/orders", headers=api_headers(), body=order
        )
        log(f"ORDER sent {client_order_id} {symbol} {side} qty={order['qty']} "
            f"limit={order['limit_price']} resp={resp}")
        return True
    except Exception as e:
        log(f"ORDER failed {client_order_id} {symbol} {side}: {e}")
        return False


def ensure_meta(symbol, pos_info, current_price, inst):
    meta = STATE.setdefault("positions_meta", {})
    avg_cost = pos_info.get("avg_cost")
    if symbol not in meta:
        entry_price = avg_cost if avg_cost is not None else current_price
        meta[symbol] = {
            "entry_price": decimal_to_str(entry_price) if entry_price is not None else None,
            "entry_time": time.time(),
            "event_id": inst.get("event_id") if inst else None,
        }
        save_state(STATE)
    else:
        changed = False
        if avg_cost is not None and meta[symbol].get("entry_price") != decimal_to_str(avg_cost):
            meta[symbol]["entry_price"] = decimal_to_str(avg_cost)
            changed = True
        if inst and inst.get("event_id") and not meta[symbol].get("event_id"):
            meta[symbol]["event_id"] = inst.get("event_id")
            changed = True
        if changed:
            save_state(STATE)
    return meta[symbol]


def sell_all(symbol, positions, price_map, inst_map, equity, reason, open_sell_symbols=None):
    info = positions.get(symbol)
    if not info:
        return False
    if open_sell_symbols and symbol in open_sell_symbols:
        log(f"EXIT skip {symbol} reason={reason}: open sell order already working")
        return False
    qty = abs(info["qty"])
    if qty <= 0:
        return False
    inst = inst_map.get(symbol)
    qty_inc = to_decimal(inst.get("qty_increment")) if inst else None
    price_inc = to_decimal(inst.get("price_increment")) if inst else Decimal("0.001")
    sell_qty = snap_to_increment(qty, qty_inc, rounding=ROUND_DOWN) if qty_inc else qty
    if sell_qty <= 0:
        sell_qty = qty

    cur_price = price_map.get(symbol)
    price_src = "gamma"
    if cur_price is None:
        cur_price = info.get("mark_price")
        price_src = "position_mark_price"
    if cur_price is None or cur_price <= 0:
        log(f"EXIT skip {symbol} reason={reason}: no live or mark price available")
        return False

    limit_px = compute_limit_price(cur_price, "sell", price_inc)
    ok = place_limit_order(
        symbol,
        "sell",
        qty=sell_qty,
        limit_price=limit_px,
        equity=equity,
    )
    if ok:
        if open_sell_symbols is not None:
            open_sell_symbols.add(symbol)
        STATE.get("positions_meta", {}).pop(symbol, None)
        save_state(STATE)
        log(
            f"EXIT sent {symbol} reason={reason} src={price_src} "
            f"qty={decimal_to_str(sell_qty)} limit={decimal_to_str(limit_px)}"
        )
    return ok


def flatten_all(positions, price_map, inst_map, equity, reason, open_sell_symbols=None):
    for sym in list(positions.keys()):
        log(f"FLATTEN {sym} reason={reason}")
        if sell_all(sym, positions, price_map, inst_map, equity, reason, open_sell_symbols):
            positions.pop(sym, None)


def reconcile(positions, price_map, inst_map):
    try:
        orders = get_orders_raw()
        pred_orders = [
            o for o in orders
            if isinstance(o, dict) and o.get("asset_class") == ASSET_CLASS
        ]
        log(
            f"RECONCILE prediction_positions={list(positions.keys())} "
            f"prediction_orders={len(pred_orders)} (non-prediction assets ignored)"
        )
    except Exception as e:
        log(f"RECONCILE orders fetch failed: {e}")
    for sym, info in positions.items():
        ensure_meta(sym, info, price_map.get(sym), inst_map.get(sym))


def is_universe_eligible(inst, market, price_d, now_dt):
    if inst.get("asset_class") != ASSET_CLASS:
        return False
    if inst.get("resolution_status") != "open":
        return False
    if inst.get("tradable") is not True:
        return False
    if inst.get("close_only") is True:
        return False
    if inst.get("status") not in (None, "active"):
        return False
    if not market or not market.get("active") or market.get("closed"):
        return False
    if price_d is None or price_d < MIN_ENTRY_PRICE or price_d > MAX_ENTRY_PRICE:
        return False
    if market.get("volume", Decimal("0")) < MIN_GAMMA_VOLUME:
        return False
    end_dt = market.get("end_date")
    if end_dt is None:
        return False
    hours_left = (end_dt - now_dt).total_seconds() / 3600.0
    if hours_left < MIN_HOURS_TO_END or hours_left > MAX_HOURS_TO_END:
        return False
    return True


def loop_once(reconciled_flag):
    now_dt = utc_now()
    now_ts = time.time()
    utc_date = now_dt.strftime("%Y-%m-%d")

    # --- Account & Positions (skip entire cycle on failure) ---
    try:
        account = get_account()
        equity = to_decimal(account.get("equity"))
        if equity is None or equity <= 0:
            log(f"ACCOUNT invalid equity={account.get('equity')}, skipping cycle")
            return
    except Exception as e:
        log(f"ACCOUNT fetch failed, skipping cycle: {e}")
        return

    try:
        positions = filtered_prediction_positions()
    except Exception as e:
        log(f"POSITIONS fetch failed, skipping cycle: {e}")
        return

    # --- Governor / UTC day segment handling ---
    if STATE.get("segment_date") != utc_date:
        STATE["segment_date"] = utc_date
        STATE["profit_lock"] = False
        STATE["loss_brake"] = False
        STATE["equity_start"] = decimal_to_str(equity)
        save_state(STATE)
        log(f"SEGMENT start {utc_date} UTC equity_start={STATE['equity_start']}")

    equity_start = to_decimal(STATE.get("equity_start"))
    if equity_start is None or equity_start <= 0:
        equity_start = equity
        STATE["equity_start"] = decimal_to_str(equity)
        save_state(STATE)

    day_return = equity / equity_start - Decimal("1")
    if day_return >= PROFIT_LOCK_THRESHOLD:
        if not STATE.get("profit_lock"):
            log(f"GOVERNOR profit lock triggered return={day_return}")
        STATE["profit_lock"] = True
    if day_return <= LOSS_BRAKE_THRESHOLD:
        if not STATE.get("loss_brake"):
            log(f"GOVERNOR loss brake triggered return={day_return}")
        STATE["loss_brake"] = True
    save_state(STATE)

    profit_lock = bool(STATE.get("profit_lock"))
    loss_brake = bool(STATE.get("loss_brake"))
    log(
        f"GOVERNOR segment={utc_date}#UTC equity={decimal_to_str(equity)} "
        f"return={format(day_return, 'f')} profit_lock={profit_lock} "
        f"loss_brake={loss_brake} open_positions={len(positions)}"
    )

    # --- Fetch open prediction instruments & live Gamma prices ---
    try:
        instruments = fetch_prediction_instruments()
    except Exception as e:
        log(f"INSTRUMENTS fetch failed, skipping cycle: {e}")
        return

    inst_map = {it["symbol"]: it for it in instruments if it.get("symbol")}
    markets_by_name = fetch_gamma_markets_for_instruments(instruments)
    gamma_ok = bool(markets_by_name)

    price_map = {}
    market_by_sym = {}
    for it in instruments:
        sym = it.get("symbol")
        name = it.get("name")
        side = (it.get("outcome_side") or "").lower()
        if not sym or not name or side not in ("yes", "no"):
            continue
        m = markets_by_name.get(name)
        if not m:
            continue
        px = m.get("outcome_prices", {}).get(side)
        if px is None:
            continue
        price_map[sym] = px
        market_by_sym[sym] = m
        record_price_observation(sym, px, now_ts)

    if gamma_ok:
        # Keep persisted price_history bounded to active instruments and held positions
        hist = STATE.get("price_history", {})
        if len(hist) > 500:
            keep = set(inst_map.keys()) | set(positions.keys())
            for stale_sym in list(hist.keys()):
                if stale_sym not in keep:
                    hist.pop(stale_sym, None)
        save_state(STATE)
    else:
        log("GAMMA prices unavailable this cycle; entries disabled")

    # Fetch open GTC prediction orders to avoid duplicate submissions
    open_buy_orders = []
    open_buy_symbols = set()
    open_sell_symbols = set()
    try:
        for o in get_open_prediction_orders():
            osym = o.get("symbol")
            oside = (o.get("side") or "").lower()
            if not osym:
                continue
            if oside == "buy":
                open_buy_orders.append(o)
                open_buy_symbols.add(osym)
            elif oside == "sell":
                open_sell_symbols.add(osym)
    except Exception as e:
        log(f"OPEN ORDERS fetch failed, skipping cycle: {e}")
        return

    # --- Reconcile ---
    if not reconciled_flag[0]:
        reconcile(positions, price_map, inst_map)
        reconciled_flag[0] = True
    else:
        for sym, info in positions.items():
            ensure_meta(sym, info, price_map.get(sym), inst_map.get(sym))

    # Prune stale positions_meta for closed positions
    meta = STATE.get("positions_meta", {})
    for sym in list(meta.keys()):
        if sym not in positions and sym not in open_buy_symbols:
            meta.pop(sym, None)
    save_state(STATE)

    # --- Loss brake: flatten all prediction positions immediately ---
    if loss_brake and positions:
        flatten_all(positions, price_map, inst_map, equity, "loss_brake", open_sell_symbols)
        return

    # --- Exits ---
    for sym in list(positions.keys()):
        info = positions[sym]
        cur_price = price_map.get(sym) or info.get("mark_price")
        market = market_by_sym.get(sym)
        if cur_price is None or cur_price <= 0:
            continue
        entry_price = info.get("avg_cost")
        if entry_price is None:
            m_info = STATE.get("positions_meta", {}).get(sym, {})
            entry_price = to_decimal(m_info.get("entry_price"))
        if entry_price is None or entry_price <= 0:
            continue

        reason = None
        if cur_price >= entry_price + TAKE_PROFIT_DELTA:
            reason = "take_profit"
        elif cur_price <= entry_price - STOP_LOSS_DELTA:
            reason = "stop_loss"
        elif market and market.get("end_date") is not None:
            hours_left = (market["end_date"] - now_dt).total_seconds() / 3600.0
            if hours_left < EXIT_HOURS_BEFORE_END:
                reason = f"near_resolution({hours_left:.1f}h)"

        if reason:
            log(
                f"EXIT {sym} reason={reason} price={decimal_to_str(cur_price)} "
                f"entry={decimal_to_str(entry_price)}"
            )
            if sell_all(sym, positions, price_map, inst_map, equity, reason, open_sell_symbols):
                positions.pop(sym, None)

    # --- Entries ---
    if profit_lock or loss_brake:
        return
    if not gamma_ok:
        return

    # Re-check governor equity right before entries
    try:
        acct_now = get_account()
        eq_now = to_decimal(acct_now.get("equity"))
        if eq_now is None or eq_now <= 0:
            log("ENTRY blocked: invalid equity on recalc")
            return
        equity = eq_now
        ret_now = equity / equity_start - Decimal("1")
        if ret_now >= PROFIT_LOCK_THRESHOLD:
            STATE["profit_lock"] = True
            save_state(STATE)
            log("ENTRY blocked: profit lock on recalculation")
            return
        if ret_now <= LOSS_BRAKE_THRESHOLD:
            STATE["loss_brake"] = True
            save_state(STATE)
            log("ENTRY blocked: loss brake on recalculation")
            if positions:
                flatten_all(positions, price_map, inst_map, equity, "loss_brake_recalc", open_sell_symbols)
            return
    except Exception as e:
        log(f"ACCOUNT recalc failed, skipping entries: {e}")
        return

    # Compute current prediction exposure, active slots, and held event_ids (positions + working buy orders)
    exposure = Decimal("0")
    held_events = set()
    active_symbols = set(positions.keys()) | open_buy_symbols
    for sym, info in positions.items():
        ref = price_map.get(sym) or info.get("mark_price") or info.get("avg_cost")
        if ref is not None:
            exposure += abs(info["qty"]) * ref
        inst = inst_map.get(sym)
        ev_id = inst.get("event_id") if inst else None
        if not ev_id:
            ev_id = STATE.get("positions_meta", {}).get(sym, {}).get("event_id")
        if ev_id:
            held_events.add(ev_id)

    for o in open_buy_orders:
        osym = o.get("symbol")
        oqty = to_decimal(o.get("qty")) or Decimal("0")
        ofilled = to_decimal(o.get("filled_qty")) or Decimal("0")
        rem_qty = max(oqty - ofilled, Decimal("0"))
        opx = to_decimal(o.get("limit_price")) or price_map.get(osym) or Decimal("0")
        exposure += rem_qty * opx
        inst = inst_map.get(osym)
        ev_id = inst.get("event_id") if inst else None
        if not ev_id:
            ev_id = STATE.get("positions_meta", {}).get(osym, {}).get("event_id")
        if ev_id:
            held_events.add(ev_id)

    # Evaluate eligible universe candidates, rank by strongest positive momentum
    candidates = []
    hist = STATE.get("price_history", {})
    for it in instruments:
        sym = it.get("symbol")
        if not sym or sym in active_symbols or sym in open_sell_symbols:
            continue
        ev_id = it.get("event_id")
        if ev_id and ev_id in held_events:
            continue
        px = price_map.get(sym)
        market = market_by_sym.get(sym)
        if not is_universe_eligible(it, market, px, now_dt):
            continue
        series = hist.get(sym, [])
        triggered, delta, obs_count = momentum_signal(series, now_ts)
        if triggered:
            candidates.append((delta, sym, it, px, obs_count))

    candidates.sort(key=lambda x: x[0], reverse=True)

    for delta, sym, inst, px, obs_count in candidates:
        if len(active_symbols) >= MAX_OPEN_POSITIONS:
            log(f"ENTRY stop: max open positions ({MAX_OPEN_POSITIONS}) reached")
            break
        ev_id = inst.get("event_id")
        if ev_id and ev_id in held_events:
            continue

        qty_inc = to_decimal(inst.get("qty_increment")) or Decimal("0.01")
        min_qty = to_decimal(inst.get("min_qty")) or Decimal("1")
        price_inc = to_decimal(inst.get("price_increment")) or Decimal("0.001")

        raw_qty = TARGET_NOTIONAL / px
        qty = snap_to_increment(raw_qty, qty_inc, rounding=ROUND_DOWN)
        if qty < min_qty:
            log(f"ENTRY skip {sym}: qty={qty} < min_qty={min_qty}")
            continue

        limit_px = compute_limit_price(px, "buy", price_inc)
        est_notional = qty * limit_px
        if exposure + est_notional > MAX_TOTAL_EXPOSURE:
            log(
                f"ENTRY skip {sym}: exposure {decimal_to_str(exposure)} + "
                f"{decimal_to_str(est_notional)} > {MAX_TOTAL_EXPOSURE}"
            )
            continue

        log(
            f"ENTRY signal {sym} price={decimal_to_str(px)} delta=+{decimal_to_str(delta)} "
            f"obs={obs_count} qty={decimal_to_str(qty)} limit={decimal_to_str(limit_px)}"
        )
        if place_limit_order(sym, "buy", qty=qty, limit_price=limit_px, equity=equity):
            STATE.setdefault("positions_meta", {})[sym] = {
                "entry_price": decimal_to_str(px),
                "entry_time": time.time(),
                "event_id": ev_id,
            }
            save_state(STATE)
            exposure += est_notional
            active_symbols.add(sym)
            positions[sym] = {
                "qty": qty,
                "avg_cost": px,
                "mark_price": px,
                "outcome_side": (inst.get("outcome_side") or "").lower(),
                "raw": {},
            }
            if ev_id:
                held_events.add(ev_id)


def main():
    log(
        f"START dry={DRY} tag_prefix={TAG_PREFIX} asset_class={ASSET_CLASS} "
        f"poll={POLL_SECONDS}s"
    )
    reconciled_flag = [False]
    while True:
        started = time.time()
        try:
            loop_once(reconciled_flag)
        except Exception as e:
            log(f"LOOP error: {e}")
        elapsed = time.time() - started
        wait = max(0.0, POLL_SECONDS - elapsed)
        time.sleep(wait)


if __name__ == "__main__":
    main()
