"""
backtester.py
─────────────
Historical backtesting module for signals logged in signals_history.csv.

For each A+ signal logged:
  1. Fetches 1-minute OHLC candles from Angel One getCandleData() REST API
     (available free, up to 60 days of history)
  2. Simulates forward from entry candle — checks if T1, T2, or SL is hit first
  3. Computes per-signal result: WIN_T1 / WIN_T2 / LOSS / OPEN
  4. Prints a summary table with win rate, avg R:R, max drawdown, best/worst setup
  5. Appends 'result' and 'actual_rr' columns to signals_history.csv

Usage:
    python backtester.py                      # backtest all signals in CSV
    python backtester.py --last 20            # only last 20 signals
    python backtester.py --show-trades        # verbose per-signal output
"""

import argparse
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
import csv

logger = logging.getLogger("Backtester")

SIGNALS_CSV = Path(__file__).parent / "signals_history.csv"
CANDLE_SLEEP_SECONDS = 0.3   # Throttle API calls (Angel One rate limit ~10/sec)
FORWARD_CANDLES      = 60    # Look ahead max 60 candles (60 minutes) after entry


# ─── Angel One candle fetch ────────────────────────────────────────────────────

def _fetch_candles(smart_api, token: str, exchange: str, from_dt: datetime, to_dt: datetime) -> list:
    """
    Calls Angel One getCandleData for 1-minute OHLCV bars.
    Returns list of dicts: {time, open, high, low, close, volume}
    """
    try:
        params = {
            "exchange":    exchange,
            "symboltoken": token,
            "interval":    "ONE_MINUTE",
            "fromdate":    from_dt.strftime("%Y-%m-%d %H:%M"),
            "todate":      to_dt.strftime("%Y-%m-%d %H:%M"),
        }
        resp = smart_api.getCandleData(params)
        if resp and resp.get("status") is True:
            candles = []
            for row in resp.get("data", []):
                # row = [datetime_str, open, high, low, close, volume]
                if len(row) < 6:
                    continue
                candles.append({
                    "time":   row[0],
                    "open":   float(row[1]),
                    "high":   float(row[2]),
                    "low":    float(row[3]),
                    "close":  float(row[4]),
                    "volume": int(row[5]),
                })
            return candles
        else:
            logger.debug(f"getCandleData returned: {resp}")
            return []
    except Exception as e:
        logger.warning(f"getCandleData error: {e}")
        return []


# ─── Signal simulation ─────────────────────────────────────────────────────────

def _simulate_trade(candles: list, entry: float, sl: float, t1: float, t2: float,
                    direction: str) -> dict:
    """
    Walks candles forward from entry and returns the first target/SL hit.
    direction: 'LONG' or 'SHORT'
    """
    result = "OPEN"
    exit_price = None
    exit_candle_idx = None

    for i, c in enumerate(candles):
        high = c["high"]
        low  = c["low"]

        if direction == "LONG":
            if low <= sl:
                result = "LOSS"
                exit_price = sl
                exit_candle_idx = i
                break
            if high >= t2:
                result = "WIN_T2"
                exit_price = t2
                exit_candle_idx = i
                break
            if high >= t1:
                result = "WIN_T1"
                exit_price = t1
                exit_candle_idx = i
                break
        else:  # SHORT
            if high >= sl:
                result = "LOSS"
                exit_price = sl
                exit_candle_idx = i
                break
            if low <= t2:
                result = "WIN_T2"
                exit_price = t2
                exit_candle_idx = i
                break
            if low <= t1:
                result = "WIN_T1"
                exit_price = t1
                exit_candle_idx = i
                break

    if exit_price is None:
        exit_price = candles[-1]["close"] if candles else entry

    # Actual R:R achieved
    risk   = abs(entry - sl)
    reward = abs(exit_price - entry)
    actual_rr = round(reward / risk, 2) if risk > 0 else 0.0

    return {
        "result":       result,
        "exit_price":   round(exit_price, 2),
        "actual_rr":    actual_rr,
        "candles_held": exit_candle_idx if exit_candle_idx is not None else len(candles),
    }


# ─── Main backtest runner ──────────────────────────────────────────────────────

def run_backtest(limit: Optional[int] = None, verbose: bool = False):
    """
    Main entrypoint. Authenticates Angel One, reads signals CSV, backtests each signal.
    """
    # ── Auth ──────────────────────────────────────────────────────────────────
    import config
    from SmartApi.smartConnect import SmartConnect
    import pyotp

    try:
        smart = SmartConnect(api_key=config.ANGEL_API_KEY)
        totp  = pyotp.TOTP(config.ANGEL_TOTP_SECRET).now()
        session = smart.generateSession(config.ANGEL_CLIENT_CODE, config.ANGEL_PIN, totp)
        if session.get("status") is not True:
            logger.error(f"Authentication failed: {session.get('message')}")
            print("❌ Could not authenticate with Angel One. Check .env credentials.")
            return
    except Exception as e:
        logger.error(f"SmartAPI session connection error: {e}")
        print("❌ Could not connect to Angel One SmartAPI (network offline or sandboxed).")
        return

    logger.info(f"Authenticated as {session['data'].get('name')}.")

    # ── Read signals ──────────────────────────────────────────────────────────
    if not SIGNALS_CSV.exists():
        print(f"❌ {SIGNALS_CSV} not found. Run the main engine first to log signals.")
        return

    rows = []
    with open(SIGNALS_CSV, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        for row in reader:
            rows.append(row)

    if not rows:
        print("No signals found in signals_history.csv.")
        return

    if limit:
        rows = rows[-limit:]

    print(f"\n{'='*65}")
    print(f"  BACKTESTER  |  Signals to test: {len(rows)}")
    print(f"{'='*65}\n")

    results = []
    updated_rows = []

    for idx, row in enumerate(rows):
        signal_id = idx + 1
        symbol    = row.get("symbol", "NIFTY")
        direction = row.get("direction", "LONG").upper()
        timestamp_str = row.get("timestamp", "")
        entry_str = row.get("entry", "")
        sl_str    = row.get("sl", "")
        t1_str    = row.get("t1", "")
        t2_str    = row.get("t2", "")

        try:
            entry = float(entry_str)
            sl    = float(sl_str)
            t1    = float(t1_str)
            t2    = float(t2_str)
        except (ValueError, TypeError):
            if verbose:
                print(f"  [{signal_id}] SKIP — could not parse prices. Row: {row}")
            updated_rows.append({**row, "result": "SKIP", "actual_rr": "0"})
            continue

        # Parse entry timestamp
        try:
            entry_dt = datetime.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            try:
                entry_dt = datetime.fromisoformat(timestamp_str)
            except Exception:
                if verbose:
                    print(f"  [{signal_id}] SKIP — unparseable timestamp '{timestamp_str}'")
                updated_rows.append({**row, "result": "SKIP", "actual_rr": "0"})
                continue

        from_dt = entry_dt
        to_dt   = entry_dt + timedelta(minutes=FORWARD_CANDLES + 5)

        # Map symbol → token (use Nifty futures token for index signals)
        token    = config.ANGEL_TOKENS["NIFTY_FUT"]["token"]
        exchange = "NFO"

        if verbose:
            print(f"  [{signal_id}] {symbol} {direction} @ {entry} | SL={sl} T1={t1} T2={t2} | Entry: {entry_dt}")

        # Fetch historical candles
        candles = _fetch_candles(smart, token, exchange, from_dt, to_dt)
        time.sleep(CANDLE_SLEEP_SECONDS)   # throttle

        if not candles:
            if verbose:
                print(f"           → No candle data (market closed or old data). Marking OPEN.")
            trade_result = {"result": "NO_DATA", "exit_price": entry, "actual_rr": 0.0, "candles_held": 0}
        else:
            trade_result = _simulate_trade(candles, entry, sl, t1, t2, direction)

        result = trade_result["result"]
        actual_rr = trade_result["actual_rr"]

        if verbose:
            print(f"           → Result: {result} | Actual R:R: {actual_rr} | Held: {trade_result['candles_held']} candles")

        results.append({
            "id":        signal_id,
            "symbol":    symbol,
            "direction": direction,
            "entry":     entry,
            "sl":        sl,
            "t1":        t1,
            "t2":        t2,
            "result":    result,
            "actual_rr": actual_rr,
        })
        updated_rows.append({**row, "result": result, "actual_rr": str(actual_rr)})

    # ── Write results back to CSV ─────────────────────────────────────────────
    new_fieldnames = list(fieldnames)
    if "result" not in new_fieldnames:
        new_fieldnames.append("result")
    if "actual_rr" not in new_fieldnames:
        new_fieldnames.append("actual_rr")

    with open(SIGNALS_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=new_fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(updated_rows)

    # ── Summary statistics ────────────────────────────────────────────────────
    _print_summary(results)


def _print_summary(results: list):
    if not results:
        print("No results to summarize.")
        return

    tradeable = [r for r in results if r["result"] not in ("SKIP", "NO_DATA", "OPEN")]
    wins_t1   = [r for r in tradeable if r["result"] == "WIN_T1"]
    wins_t2   = [r for r in tradeable if r["result"] == "WIN_T2"]
    losses    = [r for r in tradeable if r["result"] == "LOSS"]
    total     = len(tradeable)

    win_rate  = round((len(wins_t1) + len(wins_t2)) / total * 100, 1) if total else 0
    avg_rr    = round(sum(r["actual_rr"] for r in tradeable) / total, 2) if total else 0
    best_rr   = max((r["actual_rr"] for r in tradeable), default=0)
    worst_rr  = min((r["actual_rr"] for r in tradeable), default=0)

    # Max drawdown: consecutive losses
    max_dd   = 0
    cur_dd   = 0
    for r in tradeable:
        if r["result"] == "LOSS":
            cur_dd += 1
            max_dd = max(max_dd, cur_dd)
        else:
            cur_dd = 0

    # Setup breakdown
    setup_counts: dict = {}
    for r in results:
        sym = r.get("symbol", "?")
        dir_ = r.get("direction", "?")
        key = f"{sym} {dir_}"
        if key not in setup_counts:
            setup_counts[key] = {"total": 0, "wins": 0}
        setup_counts[key]["total"] += 1
        if r["result"] in ("WIN_T1", "WIN_T2"):
            setup_counts[key]["wins"] += 1

    print(f"\n{'='*55}")
    print(f"  BACKTEST SUMMARY")
    print(f"{'='*55}")
    print(f"  Total signals tested : {len(results)}")
    print(f"  Tradeable (closed)   : {total}")
    print(f"  WIN (T1)             : {len(wins_t1)}")
    print(f"  WIN (T2)             : {len(wins_t2)}")
    print(f"  LOSS                 : {len(losses)}")
    print(f"  OPEN / No data       : {len(results) - total}")
    print(f"  ─────────────────────────────────────────────")
    print(f"  Win Rate             : {win_rate}%")
    print(f"  Avg Actual R:R       : {avg_rr}")
    print(f"  Best R:R             : {best_rr}")
    print(f"  Worst R:R            : {worst_rr}")
    print(f"  Max Consecutive Loss : {max_dd}")
    print(f"  ─────────────────────────────────────────────")
    print(f"  Setup Breakdown:")
    for setup, data in setup_counts.items():
        wr = round(data["wins"] / data["total"] * 100, 1) if data["total"] else 0
        print(f"    {setup:30s}  {data['wins']}/{data['total']}  ({wr}% win)")
    print(f"{'='*55}\n")
    print("  ✅ Results written back to signals_history.csv")


# ─── Comprehensive FRVP & LVN Historical Backtest ────────────────────────────

def _calc_ema(values: list, period: int) -> float:
    if len(values) < period:
        return values[-1] if values else 0.0
    m = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = (v - ema) * m + ema
    return ema


def _fetch_smartapi_candles_chunked(
    smart,
    exchange: str,
    token: str,
    from_dt: datetime,
    to_dt: datetime,
    chunk_days: int = 18,
) -> list:
    """Fetches SmartAPI 3-min candles across multi-month windows in 18-day chunks with rate-limit retry."""
    if smart is None:
        return []
    all_rows = []
    cur_start = from_dt
    while cur_start <= to_dt:
        cur_end = min(to_dt, cur_start + timedelta(days=chunk_days))
        params = {
            "exchange": exchange,
            "symboltoken": token,
            "interval": "THREE_MINUTE",
            "fromdate": cur_start.strftime("%Y-%m-%d 09:00"),
            "todate": cur_end.strftime("%Y-%m-%d 23:30"),
        }
        batch = []
        succeeded = False
        last_err = None
        for attempt in range(6):
            time.sleep(0.55 if attempt == 0 else min(8.0, 1.4 * attempt))
            try:
                resp = smart.getCandleData(params)
                if isinstance(resp, dict) and resp.get("status") is True:
                    batch = resp.get("data", []) or []
                    succeeded = True
                    break
                last_err = (resp or {}).get("message", "Unknown API error")
            except Exception as e:
                last_err = str(e)
                logger.debug(f"SmartAPI chunk fetch attempt {attempt+1}/6 error for {token}: {e}")
                continue
        if not succeeded:
            logger.warning(
                f"SmartAPI chunk failed for {exchange}:{token} [{cur_start.date()}..{cur_end.date()}]: {last_err}"
            )
        all_rows.extend(batch)
        cur_start = cur_end + timedelta(days=1)

    dedup = {row[0]: row for row in all_rows if len(row) >= 6}
    return [dedup[k] for k in sorted(dedup.keys())]


ASSET_BT_SPECS = {
    "NIFTY": {
        "kind": "angel", "cache_key": "NIFTY_FUT", "exchange": "NFO", "default_token": "58875",
        "bin_size": 12.5, "fp_bin": None, "min_imb": None, "lot_size": 25,
        "anchor_time": "09:21", "eod_hhmm": 1435, "chop_guard": True,
        "min_cpos": 0.65, "vwap_align": False, "include_va_shelves": False,
        "slippage_pts_rt": 2.0, "stt_rate": 0.0002,
    },
    "BANKNIFTY": {
        "kind": "angel", "cache_key": "BANKNIFTY_FUT", "exchange": "NFO", "default_token": "58872",
        "bin_size": 25.0, "fp_bin": None, "min_imb": None, "lot_size": 15,
        "anchor_time": "09:15", "eod_hhmm": 1435, "chop_guard": True,
        "min_cpos": 0.55, "vwap_align": True, "include_va_shelves": True,
        "slippage_pts_rt": 4.0, "stt_rate": 0.0002,
    },
    "FINNIFTY": {
        "kind": "angel", "cache_key": "FINNIFTY_FUT", "exchange": "NFO", "default_token": "58873",
        "bin_size": 12.5, "fp_bin": 2.5, "min_imb": 1.0, "lot_size": 60,
        "anchor_time": "09:15", "eod_hhmm": 1435, "chop_guard": True,
        "min_cpos": 0.55, "vwap_align": False, "include_va_shelves": True,
        "slippage_pts_rt": 2.0, "stt_rate": 0.0002,
    },
    "SENSEX": {
        "kind": "angel", "cache_key": "SENSEX_FUT", "exchange": "BFO", "default_token": "1145756",
        "bin_size": 32.5, "fp_bin": 6.5, "min_imb": 2.0, "lot_size": 20,
        "anchor_time": "09:15", "eod_hhmm": 1435, "chop_guard": True,
        "min_cpos": 0.55, "vwap_align": True, "include_va_shelves": True,
        "slippage_pts_rt": 5.0, "stt_rate": 0.0002,
    },
    "CRUDEOIL": {
        "kind": "angel", "cache_key": "CRUDEOIL_FUT", "exchange": "MCX", "default_token": "576264",
        "bin_size": 4.0, "fp_bin": None, "min_imb": None, "lot_size": 100,
        "anchor_time": "09:15", "eod_hhmm": 2245, "chop_guard": False,
        "min_cpos": 0.65, "vwap_align": False, "include_va_shelves": True,
        "slippage_pts_rt": 1.0, "stt_rate": 0.0001,
    },
    "GOLD": {
        "kind": "angel", "cache_key": "GOLD_FUT", "exchange": "MCX", "default_token": "578779",
        "bin_size": 250.0, "fp_bin": 60.0, "min_imb": 10.0, "lot_size": 10,
        "anchor_time": "09:15", "eod_hhmm": 2245, "chop_guard": False,
        "min_cpos": 0.65, "vwap_align": False, "include_va_shelves": True,
        "slippage_pts_rt": 5.0, "stt_rate": 0.0001,
    },
    "BTC": {
        "kind": "crypto", "binance_symbol": "BTCUSDT", "unit_label": "1 BTC",
        "bin_size": 150.0, "fp_bin": None, "min_imb": None, "lot_size": 1,
        "anchor_time": "03:30", "min_cpos": 0.55, "vwap_align": False,
        "include_va_shelves": True, "fee_rate": 0.0008,
    },
    "ETH": {
        "kind": "crypto", "binance_symbol": "ETHUSDT", "unit_label": "1 ETH",
        "bin_size": 6.0, "fp_bin": 1.5, "min_imb": 5.0, "lot_size": 1,
        "anchor_time": "03:30", "min_cpos": 0.55, "vwap_align": False,
        "include_va_shelves": True, "fee_rate": 0.0008,
    },
}
ALL_BT_SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "CRUDEOIL", "GOLD", "BTC", "ETH")


def _resolve_bt_targets(symbol: str) -> list:
    sym_up = symbol.upper()
    if sym_up == "ALL":
        return list(ALL_BT_SYMBOLS)
    if sym_up in ("BTCUSDT", "ETHUSDT"):
        sym_up = sym_up.replace("USDT", "")
    elif sym_up == "GOLDM":
        sym_up = "GOLD"
    return [sym_up]


def run_frvp_historical_backtest(
    symbol: str = "ALL",
    days: int = 28,
    verbose: bool = True,
    crude_start_hhmm: int = 1100,
    nifty_anchor_time: str = "auto",
    return_stats: bool = False,
    preloaded_data: Optional[dict] = None,
):
    """
    Executes a multi-session institutional backtest of the Fixed Range Volume Profile (FRVP)
    and Low Volume Node (LVN) Playbook on real historical candles across all 8 assets:
      - NIFTY, BANKNIFTY, FINNIFTY (NFO 3m), SENSEX (BFO 3m)
      - CRUDEOIL, GOLD/GOLDM (MCX 3m)
      - BTC, ETH (Binance 15m + Exact Taker Delta, 03:30->03:30 IST anchor)

    Anchor Modes:
      - 'auto'  (Per-asset validated standard: NIFTY 09:21, all other NSE/BSE/MCX 09:15)
      - '09:21' (Satyam Sharma Playbook Standard: Prev Session -> 09:21 AM opening discovery)
      - '09:15' (TradingView soumen999 Standard: Prev 09:15 AM -> Current 09:15 AM)
    """
    import json
    import config
    from frvp_lvn_engine import FixedRangeVolumeProfile, LVNZone, synthesize_candle_footprint

    targets = _resolve_bt_targets(symbol)
    need_angel = (preloaded_data is None) and any(
        ASSET_BT_SPECS.get(t, {}).get("kind") == "angel" for t in targets
    )

    smart = None
    if need_angel:
        from SmartApi.smartConnect import SmartConnect
        import pyotp
        try:
            smart = SmartConnect(api_key=config.ANGEL_API_KEY, timeout=20)
            totp = pyotp.TOTP(config.ANGEL_TOTP_SECRET).now()
            auth_resp = smart.generateSession(config.ANGEL_CLIENT_CODE, config.ANGEL_PIN, totp)
            if not auth_resp.get("status"):
                print(f"❌ Angel One authentication failed: {auth_resp.get('message')}")
                targets = [t for t in targets if ASSET_BT_SPECS.get(t, {}).get("kind") == "crypto"]
                if not targets:
                    return {} if return_stats else None
        except Exception as e:
            print(f"❌ Angel One connection error: {e}")
            targets = [t for t in targets if ASSET_BT_SPECS.get(t, {}).get("kind") == "crypto"]
            if not targets:
                return {} if return_stats else None

    cache_path = Path(__file__).parent / "instruments_cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}

    summary_by_symbol = {}

    for sym in targets:
        spec = ASSET_BT_SPECS.get(sym)
        if not spec:
            print(f"Unknown symbol '{sym}' — skipping.")
            continue

        print("\n" + "="*70)
        print(f"   🏆 INSTITUTIONAL FRVP & LVN HISTORICAL BACKTEST: {sym} ({days}d)")
        print("="*70)

        now = datetime.now()
        from_dt = now - timedelta(days=days)
        is_crypto = (spec["kind"] == "crypto")
        bin_size = spec["bin_size"]
        fp_bin = spec["fp_bin"]
        min_imb = spec["min_imb"]
        lot_size = spec["lot_size"]
        min_cpos = spec["min_cpos"]

        if is_crypto:
            from btc_client import fetch_btc_klines
            binance_sym = spec["binance_symbol"]
            cutoff_time_str = spec["anchor_time"]
            trade_start_hhmm = 0
            eod_cutoff_hhmm = 2359
            btc_days = max(days, 21)
            if preloaded_data is not None:
                if sym not in preloaded_data:
                    print(f"{sym} preload unavailable — skipping {sym}.")
                    continue
                win_start = now - timedelta(days=btc_days + 2)
                btc_bars = [b for b in preloaded_data[sym] if b["dt"] >= win_start]
            else:
                print(f"Fetching {binance_sym} 15-min candles + Exact Exchange Taker Delta (past {btc_days} days)...")
                btc_bars = fetch_btc_klines("15m", days=btc_days, symbol=binance_sym)
            if not btc_bars:
                print(f"No {binance_sym} candle data returned.")
                continue
            print(f"Loaded {len(btc_bars)} {binance_sym} 15m candles (Profile Bin: ${bin_size:g}).")
            daily_candles = {}
            for b in btc_bars:
                crypto_day = (b["dt"] - timedelta(hours=3, minutes=30)).date()
                daily_candles.setdefault(crypto_day, []).append(b)
        else:
            exchange = spec["exchange"]
            cache_key = spec["cache_key"]
            token = (
                cache.get(cache_key, {}).get("token")
                or config.ANGEL_TOKENS.get(cache_key, {}).get("token")
                or spec["default_token"]
            )
            if exchange == "MCX":
                cutoff_time_str = spec["anchor_time"]
                trade_start_hhmm = crude_start_hhmm
            else:
                cutoff_time_str = spec["anchor_time"] if nifty_anchor_time == "auto" else nifty_anchor_time
                trade_start_hhmm = 918 if cutoff_time_str == "09:15" else 925
            eod_cutoff_hhmm = spec["eod_hhmm"]

            if preloaded_data is not None:
                if sym not in preloaded_data:
                    print(f"{sym} preload unavailable — skipping {sym}.")
                    continue
                cutoff_iso = (from_dt - timedelta(days=2)).strftime("%Y-%m-%d")
                raw_candles = [c for c in preloaded_data[sym] if c[0][:10] >= cutoff_iso]
            else:
                print(f"Fetching {sym} 3-min candles ({exchange} Token: {token}, Anchor: {cutoff_time_str}) from {from_dt.date()} to {now.date()}...")
                raw_candles = _fetch_smartapi_candles_chunked(smart, exchange, token, from_dt, now)

            if not raw_candles:
                print(f"No candle data found for {sym}.")
                continue

            print(f"Loaded {len(raw_candles)} candles across past {days} days (Profile Bin: {bin_size} pts | Anchor: {cutoff_time_str}).")

            daily_candles = {}
            for c in raw_candles:
                dt = datetime.fromisoformat(c[0]).replace(tzinfo=None)
                daily_candles.setdefault(dt.date(), []).append({
                    "dt": dt,
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                    "volume": int(c[5]),
                    "raw": c
                })

        sorted_dates = sorted(daily_candles.keys())
        trades = []
        bars_15m_closes = []
        cur_15m_bucket = None
        cur_15m_close = 0.0

        for i in range(len(sorted_dates)):
            curr_date = sorted_dates[i]
            curr_day_candles = daily_candles[curr_date]

            if i == 0:
                for c in curr_day_candles:
                    b_key = (c["dt"].date(), c["dt"].hour, c["dt"].minute // 15)
                    if cur_15m_bucket != b_key:
                        if cur_15m_bucket is not None:
                            bars_15m_closes.append(cur_15m_close)
                        cur_15m_bucket = b_key
                    cur_15m_close = c["close"]
                continue

            prev_date = sorted_dates[i - 1]
            prev_day_candles = daily_candles[prev_date]

            if is_crypto:
                # Master Guide Crypto SOP: Anchor previous 24h cycle (03:30 AM -> 03:30 AM IST)
                anchor_candles_raw = [c["raw"] for c in prev_day_candles]
                session_candles = curr_day_candles
                cutoff_dt = curr_day_candles[0]["dt"]
                if len(anchor_candles_raw) < 40:
                    for c in curr_day_candles:
                        bars_15m_closes.append(c["close"])
                    continue
            else:
                cutoff_dt = curr_day_candles[0]["dt"].replace(
                    hour=int(cutoff_time_str.split(":")[0]),
                    minute=int(cutoff_time_str.split(":")[1]),
                    second=0
                )
                anchor_candles_raw = [c["raw"] for c in prev_day_candles] + \
                                     [c["raw"] for c in curr_day_candles if c["dt"] <= cutoff_dt]
                session_candles = [c for c in curr_day_candles if c["dt"] > cutoff_dt]
                if len(anchor_candles_raw) < 15:
                    continue

            try:
                profile = FixedRangeVolumeProfile.calculate(
                    anchor_candles_raw, bin_size=bin_size, symbol=sym,
                    anchor_start=prev_day_candles[0]["dt"], anchor_end=cutoff_dt
                )
            except Exception:
                continue

            if not is_crypto:
                for c in curr_day_candles:
                    if c["dt"] <= cutoff_dt:
                        b_key = (c["dt"].date(), c["dt"].hour, c["dt"].minute // 15)
                        if cur_15m_bucket != b_key:
                            if cur_15m_bucket is not None:
                                bars_15m_closes.append(cur_15m_close)
                            cur_15m_bucket = b_key
                        cur_15m_close = c["close"]

            poc = profile.poc
            shape = profile.profile_shape
            nodes = [
                {
                    "lvn": lvn,
                    "role": "SUPPORT" if lvn.center_price < poc else "RESISTANCE",
                    "broken": False,
                    "consec_beyond": 0,
                    "flips": 0,
                }
                for lvn in profile.lvns
            ]
            # Retain VAL/VAH edge extreme shelves where configured (or fallback if no valleys)
            if spec["include_va_shelves"] or not nodes:
                if not any(abs(n["lvn"].center_price - profile.val) <= bin_size * 1.5 for n in nodes):
                    nodes.append({
                        "lvn": LVNZone(profile.val, round(profile.val - bin_size, 2), round(profile.val + bin_size, 2), 0, 0.35, poc, profile.val, "SUPPORT"),
                        "role": "SUPPORT", "broken": False, "consec_beyond": 0, "flips": 0,
                    })
                if not any(abs(n["lvn"].center_price - profile.vah) <= bin_size * 1.5 for n in nodes):
                    nodes.append({
                        "lvn": LVNZone(profile.vah, round(profile.vah - bin_size, 2), round(profile.vah + bin_size, 2), 0, 0.35, profile.vah, poc, "RESISTANCE"),
                        "role": "RESISTANCE", "broken": False, "consec_beyond": 0, "flips": 0,
                    })

            if verbose:
                print(f"\n[{curr_date}] Calibration ({'03:30-03:30 IST' if is_crypto else f'up to {cutoff_time_str}'}):")
                print(f"  Shape: {shape} | POC: {poc:.2f} | VAH: {profile.vah:.2f} | VAL: {profile.val:.2f}")
                print(f"  Identified LVNs ({len(profile.lvns)}): {[f'{l.center_price:.1f} (Z: {l.price_low:.1f}-{l.price_high:.1f})' for l in profile.lvns]}")

            # Intraday session VWAP accumulator
            cum_pv, cum_vol = 0.0, 0.0
            if not is_crypto:
                for c in curr_day_candles:
                    if c["dt"] <= cutoff_dt:
                        tp_c = (c["high"] + c["low"] + c["close"]) / 3.0
                        cum_pv += tp_c * c["volume"]
                        cum_vol += c["volume"]

            busy_until_idx = -1
            session_trade_count = 0
            session_loss_count = 0
            MAX_TRADES_PER_DAY = 3
            MAX_LOSSES_PER_DAY = 3 if is_crypto else 2

            for c_idx, candle in enumerate(session_candles):
                b_key = (candle["dt"].date(), candle["dt"].hour, candle["dt"].minute // 15)
                if cur_15m_bucket != b_key:
                    if cur_15m_bucket is not None:
                        bars_15m_closes.append(cur_15m_close)
                    cur_15m_bucket = b_key
                cur_15m_close = candle["close"]

                tp_c = (candle["high"] + candle["low"] + candle["close"]) / 3.0
                cum_pv += tp_c * candle["volume"]
                cum_vol += candle["volume"]
                sess_vwap = (cum_pv / cum_vol) if cum_vol > 0 else candle["close"]

                c_high = candle["high"]
                c_low = candle["low"]
                c_close = candle["close"]
                c_open = candle["open"]
                c_vol = candle["volume"]
                c_delta = candle.get("delta")  # Exact Taker Delta for BTC, None for NSE/MCX OHLCV
                c_time = candle["dt"]

                # Dynamic LVN Invalidation & Role Flip (>2 consecutive closes beyond)
                for n in nodes:
                    l_node = n["lvn"]
                    if n["flips"] >= 1:
                        continue
                    if n["role"] == "SUPPORT":
                        n["consec_beyond"] = n["consec_beyond"] + 1 if c_close < l_node.price_low else 0
                        if n["consec_beyond"] >= 2:
                            n["broken"] = True
                            n["role"] = "RESISTANCE"
                            n["flips"] += 1
                            n["consec_beyond"] = 0
                    else:
                        n["consec_beyond"] = n["consec_beyond"] + 1 if c_close > l_node.price_high else 0
                        if n["consec_beyond"] >= 2:
                            n["broken"] = True
                            n["role"] = "SUPPORT"
                            n["flips"] += 1
                            n["consec_beyond"] = 0

                if c_idx <= busy_until_idx or session_trade_count >= MAX_TRADES_PER_DAY or session_loss_count >= MAX_LOSSES_PER_DAY:
                    continue

                if not is_crypto:
                    hhmm = c_time.hour * 100 + c_time.minute
                    if hhmm < trade_start_hhmm or hhmm > eod_cutoff_hhmm:
                        continue
                    # NSE/BSE Institutional Mid-Day Chop Guard (11:00 - 13:15 IST)
                    if spec["chop_guard"] and 1100 <= hhmm <= 1315:
                        continue
                else:
                    # Crypto Active Global Sessions: avoid dead post-Asia chop (06-10 IST) & NY Equity Open spike (19-21 IST)
                    if (6 <= c_time.hour <= 10) or (19 <= c_time.hour <= 21):
                        continue

                prior_10 = session_candles[max(0, c_idx - 10): c_idx]
                avg_vol = (sum(k["volume"] for k in prior_10) / len(prior_10)) if prior_10 else c_vol
                rng = max(0.01, c_high - c_low)
                atr = (sum(k["high"] - k["low"] for k in prior_10) / len(prior_10)) if prior_10 else rng

                ema9 = _calc_ema(bars_15m_closes[-120:] + [cur_15m_close], 9)
                ema21 = _calc_ema(bars_15m_closes[-120:] + [cur_15m_close], 21)
                mtf_trend = "BULLISH" if c_close > ema9 > ema21 else ("BEARISH" if c_close < ema9 < ema21 else "NEUTRAL")

                curr_sym_sign = "$" if is_crypto else "₹"
                fp_kwargs = {}
                if fp_bin is not None:
                    fp_kwargs["footprint_bin_size"] = fp_bin
                    fp_kwargs["min_imb_vol"] = min_imb
                    fp_kwargs["symbol"] = sym
                curr_footprint = synthesize_candle_footprint(candle, bin_size=bin_size, **fp_kwargs)
                prev_candle = session_candles[c_idx - 1] if c_idx > 0 else None
                prev_footprint = synthesize_candle_footprint(prev_candle, bin_size=bin_size, **fp_kwargs) if prev_candle else None

                for n in nodes:
                    lvn = n["lvn"]

                    if n["role"] == "SUPPORT":
                        if not ((lvn.price_low - bin_size * 1.2) <= c_low <= (lvn.price_high + bin_size * 1.2)):
                            continue
                        auction_finished = curr_footprint.finished_auction_low or (prev_footprint and prev_footprint.finished_auction_low)
                        if not auction_finished:
                            continue
                        stacked_imb = curr_footprint.stacked_buy_imbalance or (prev_footprint and prev_footprint.stacked_buy_imbalance)
                        if not stacked_imb:
                            continue
                        delta_val = c_delta if c_delta is not None else curr_footprint.delta
                        if delta_val <= 0:
                            continue
                        vol_ok = c_vol >= (avg_vol * (1.0 if is_crypto else 1.05))
                        close_pos = (c_close - c_low) / rng
                        is_rej = (c_close >= lvn.price_low) and (c_close >= c_open) and (close_pos >= min_cpos)
                        val_sweep = (c_low <= profile.val and c_close >= profile.val)
                        if not (((is_rej and vol_ok) or (val_sweep and close_pos >= min_cpos and vol_ok))):
                            continue

                        if "D-Shape" in shape:
                            continue
                        if not is_crypto and "b-Shape" in shape and mtf_trend != "BULLISH":
                            continue
                        if sym == "NIFTY" and "P-Shape" in shape:
                            continue
                        if mtf_trend == "BEARISH":
                            continue
                        if spec["vwap_align"] and c_close < sess_vwap:
                            continue
                        max_chase = max(bin_size * 2.5, atr * 0.8) if is_crypto else (bin_size * 2.5)
                        if c_close > lvn.price_high + max_chase:
                            continue

                        entry = c_close
                        sl = round(min(lvn.price_low - bin_size * 1.5, c_low - max(bin_size, atr * 0.4)), 2)
                        risk = max(bin_size * 1.5, round(entry - sl, 2))
                        poc_r = 1.0 if is_crypto else 1.15
                        tgt_r = 1.2 if is_crypto else 1.3
                        if poc >= entry + risk * poc_r:
                            tp1 = round(poc, 2)
                            tp2 = round(max(lvn.upper_hvn, profile.vah, tp1 + risk) if is_crypto else max(lvn.upper_hvn, profile.vah, entry + risk * 2.5), 2)
                        else:
                            tgt = max(lvn.upper_hvn, profile.vah)
                            tp1 = round(tgt, 2) if tgt >= entry + risk * tgt_r else round(entry + risk * 2.0, 2)
                            tp2 = round(max(tp1 + risk * 1.5, entry + risk * 3.0), 2)

                        reward1 = round(tp1 - entry, 2)
                        if reward1 / risk < (1.1 if is_crypto else 1.15):
                            continue

                        trade_res = _simulate_trade_candles(session_candles[c_idx + 1:], entry, sl, tp1, tp2, "LONG")
                        setup_tag = "VAL_SWEEP_BOUNCE" if val_sweep else ("FLIPPED_SUPPORT_BOUNCE" if n["broken"] else "LVN_SUPPORT_BOUNCE")
                        trade_record = {
                            "date": curr_date,
                            "time": c_time.strftime("%H:%M"),
                            "symbol": sym,
                            "direction": "LONG",
                            "setup": setup_tag,
                            "lvn_center": lvn.center_price,
                            "entry": entry,
                            "sl": sl,
                            "tp1": tp1,
                            "tp2": tp2,
                            "risk": risk,
                            "reward": reward1,
                            "rr_planned": f"1:{reward1/risk:.1f}",
                            "result": trade_res["result"],
                            "pts": trade_res["pts"],
                            "pnl_inr": round(trade_res["pts"] * lot_size, 2),
                            "held_bars": trade_res["held_bars"],
                            "checklist": "4/4 Mandatory MET (LVN+Auction+Imbalance+Delta)"
                        }
                        trades.append(trade_record)
                        busy_until_idx = c_idx + trade_res["held_bars"]
                        session_trade_count += 1
                        if trade_res["pts"] <= 0:
                            session_loss_count += 1
                        if verbose:
                            print(f"  👉 [{trade_record['time']}] LONG ({setup_tag}) @ {entry:.2f} (SL: {sl:.2f}, TP1: {tp1:.2f}) -> {trade_res['result']} ({trade_res['pts']:+.2f} pts | {curr_sym_sign}{trade_record['pnl_inr']:+,.0f})")
                        break

                    else:  # RESISTANCE
                        if not ((lvn.price_low - bin_size * 1.2) <= c_high <= (lvn.price_high + bin_size * 1.2)):
                            continue
                        auction_finished = curr_footprint.finished_auction_high or (prev_footprint and prev_footprint.finished_auction_high)
                        if not auction_finished:
                            continue
                        stacked_imb = curr_footprint.stacked_sell_imbalance or (prev_footprint and prev_footprint.stacked_sell_imbalance)
                        if not stacked_imb:
                            continue
                        delta_val = c_delta if c_delta is not None else curr_footprint.delta
                        if delta_val >= 0:
                            continue
                        vol_ok = c_vol >= (avg_vol * (1.0 if is_crypto else 1.05))
                        close_pos = (c_high - c_close) / rng
                        is_rej = (c_close <= lvn.price_high) and (c_close <= c_open) and (close_pos >= min_cpos)
                        vah_sweep = (c_high >= profile.vah and c_close <= profile.vah)
                        if not (((is_rej and vol_ok) or (vah_sweep and close_pos >= min_cpos and vol_ok))):
                            continue

                        if "D-Shape" in shape:
                            continue
                        if not is_crypto and "P-Shape" in shape and mtf_trend != "BEARISH":
                            continue
                        if mtf_trend == "BULLISH":
                            continue
                        if spec["vwap_align"] and c_close > sess_vwap:
                            continue
                        max_chase = max(bin_size * 2.5, atr * 0.8) if is_crypto else (bin_size * 2.5)
                        if c_close < lvn.price_low - max_chase:
                            continue

                        entry = c_close
                        sl = round(max(lvn.price_high + bin_size * 1.5, c_high + max(bin_size, atr * 0.4)), 2)
                        risk = max(bin_size * 1.5, round(sl - entry, 2))
                        poc_r = 1.0 if is_crypto else 1.15
                        tgt_r = 1.2 if is_crypto else 1.3
                        if poc <= entry - risk * poc_r:
                            tp1 = round(poc, 2)
                            tp2 = round(min(lvn.lower_hvn, profile.val, tp1 - risk) if is_crypto else min(lvn.lower_hvn, profile.val, entry - risk * 2.5), 2)
                        else:
                            tgt = min(lvn.lower_hvn, profile.val)
                            tp1 = round(tgt, 2) if tgt <= entry - risk * tgt_r else round(entry - risk * 2.0, 2)
                            tp2 = round(min(tp1 - risk * 1.5, entry - risk * 3.0), 2)

                        reward1 = round(entry - tp1, 2)
                        if reward1 / risk < (1.1 if is_crypto else 1.15):
                            continue

                        trade_res = _simulate_trade_candles(session_candles[c_idx + 1:], entry, sl, tp1, tp2, "SHORT")
                        setup_tag = "VAH_SWEEP_REJECT" if vah_sweep else ("FLIPPED_RESISTANCE_REJECT" if n["broken"] else "LVN_RESISTANCE_REJECT")
                        trade_record = {
                            "date": curr_date,
                            "time": c_time.strftime("%H:%M"),
                            "symbol": sym,
                            "direction": "SHORT",
                            "setup": setup_tag,
                            "lvn_center": lvn.center_price,
                            "entry": entry,
                            "sl": sl,
                            "tp1": tp1,
                            "tp2": tp2,
                            "risk": risk,
                            "reward": reward1,
                            "rr_planned": f"1:{reward1/risk:.1f}",
                            "result": trade_res["result"],
                            "pts": trade_res["pts"],
                            "pnl_inr": round(trade_res["pts"] * lot_size, 2),
                            "held_bars": trade_res["held_bars"],
                            "checklist": "4/4 Mandatory MET (LVN+Auction+Imbalance+Delta)"
                        }
                        trades.append(trade_record)
                        busy_until_idx = c_idx + trade_res["held_bars"]
                        session_trade_count += 1
                        if trade_res["pts"] <= 0:
                            session_loss_count += 1
                        if verbose:
                            print(f"  👉 [{trade_record['time']}] SHORT ({setup_tag}) @ {entry:.2f} (SL: {sl:.2f}, TP1: {tp1:.2f}) -> {trade_res['result']} ({trade_res['pts']:+.2f} pts | {curr_sym_sign}{trade_record['pnl_inr']:+,.0f})")
                        break

        summary_by_symbol[sym] = _print_frvp_summary(trades, sym, lot_size)

    if return_stats:
        return summary_by_symbol


def _simulate_trade_candles(
    candles: list,
    entry: float,
    sl: float,
    tp1: float,
    tp2: float,
    direction: str,
    be_trigger_r: float = 0.85,
    be_offset_r: float = 0.05,
) -> dict:
    """
    Simulates institutional trade execution per Satyam Sharma SOP (Steps 11-13) with
    pre-TP1 Breakeven protection (+0.85R bar-close trigger, no intrabar lookahead):
    - Before TP1: SL is always checked before favorable targets; if candle closes >= +0.85R, SL moves to entry + 0.05R.
    - Step 12: Exit half (50%) at TP1 and move Stop-Loss to CTC (Breakeven).
    - Step 13: Hold remaining 50% runner while Cumulative Delta stays on trade side or until TP2 / CTC.
    """
    if not candles:
        return {"result": "EOD_EXIT", "exit_price": entry, "pts": 0.0, "held_bars": 0}

    risk = abs(entry - sl)
    tp1_hit = False
    be_armed = False
    runner_cum_delta = 0.0

    for idx, c in enumerate(candles):
        h = c["high"]
        l = c["low"]
        cl = c["close"]
        c_delta = c.get("delta")
        if c_delta is None:
            # Synthetic delta from candle close position and volume
            rng = max(0.01, h - l)
            c_pos = (cl - l) / rng
            c_delta = c["volume"] * (2.0 * c_pos - 1.0) * 0.6

        if direction == "LONG":
            if not tp1_hit:
                # Always check protective SL before targets on each bar
                if l <= sl:
                    pts = round(sl - entry, 2)
                    res = "BE_EXIT" if (be_armed and pts >= 0) else "LOSS_SL"
                    return {"result": res, "exit_price": sl, "pts": pts, "held_bars": idx + 1}
                # Check TP1 hit
                if h >= tp1:
                    tp1_hit = True
                    sl = entry
                    runner_cum_delta = max(0.0, float(c_delta))
                    if h >= tp2:
                        pts = round(0.5 * (tp1 - entry) + 0.5 * (tp2 - entry), 2)
                        return {"result": "WIN_TP2", "exit_price": tp2, "pts": pts, "held_bars": idx + 1}
                elif be_trigger_r and risk > 0 and not be_armed and cl >= entry + risk * be_trigger_r:
                    be_armed = True
                    sl = max(sl, round(entry + risk * be_offset_r, 2))
            else:
                runner_cum_delta += float(c_delta)
                if runner_cum_delta < -0.2 * c["volume"] and cl < tp1:
                    pts = round(0.5 * (tp1 - entry) + 0.5 * max(0.0, cl - entry), 2)
                    return {"result": "WIN_CVD_EXIT", "exit_price": cl, "pts": pts, "held_bars": idx + 1}

                if h >= tp2:
                    pts = round(0.5 * (tp1 - entry) + 0.5 * (tp2 - entry), 2)
                    return {"result": "WIN_TP2", "exit_price": tp2, "pts": pts, "held_bars": idx + 1}
                if l <= sl:
                    pts = round(0.5 * (tp1 - entry), 2)
                    return {"result": "WIN_TP1", "exit_price": entry, "pts": pts, "held_bars": idx + 1}

        else:  # SHORT
            if not tp1_hit:
                if h >= sl:
                    pts = round(entry - sl, 2)
                    res = "BE_EXIT" if (be_armed and pts >= 0) else "LOSS_SL"
                    return {"result": res, "exit_price": sl, "pts": pts, "held_bars": idx + 1}
                if l <= tp1:
                    tp1_hit = True
                    sl = entry
                    runner_cum_delta = min(0.0, float(c_delta))
                    if l <= tp2:
                        pts = round(0.5 * (entry - tp1) + 0.5 * (entry - tp2), 2)
                        return {"result": "WIN_TP2", "exit_price": tp2, "pts": pts, "held_bars": idx + 1}
                elif be_trigger_r and risk > 0 and not be_armed and cl <= entry - risk * be_trigger_r:
                    be_armed = True
                    sl = min(sl, round(entry - risk * be_offset_r, 2))
            else:
                runner_cum_delta += float(c_delta)
                if runner_cum_delta > 0.2 * c["volume"] and cl > tp1:
                    pts = round(0.5 * (entry - tp1) + 0.5 * max(0.0, entry - cl), 2)
                    return {"result": "WIN_CVD_EXIT", "exit_price": cl, "pts": pts, "held_bars": idx + 1}

                if l <= tp2:
                    pts = round(0.5 * (entry - tp1) + 0.5 * (entry - tp2), 2)
                    return {"result": "WIN_TP2", "exit_price": tp2, "pts": pts, "held_bars": idx + 1}
                if h >= sl:
                    pts = round(0.5 * (entry - tp1), 2)
                    return {"result": "WIN_TP1", "exit_price": entry, "pts": pts, "held_bars": idx + 1}

    # EOD close
    final_close = candles[-1]["close"]
    if tp1_hit:
        runner_pts = (final_close - entry) if direction == "LONG" else (entry - final_close)
        pts = round(0.5 * abs(tp1 - entry) + 0.5 * max(0.0, runner_pts), 2)
        return {"result": "WIN_TP1", "exit_price": final_close, "pts": pts, "held_bars": len(candles)}
    else:
        pts = (final_close - entry) if direction == "LONG" else (entry - final_close)
        res = "WIN_EOD" if pts > 0 else "LOSS_EOD"
        return {"result": res, "exit_price": final_close, "pts": round(pts, 2), "held_bars": len(candles)}


def _print_frvp_summary(trades: list, symbol: str, lot_size: int) -> dict:
    if not trades:
        print(f"\nNo trades executed for {symbol}.")
        return {"symbol": symbol, "trades": 0, "win_rate": 0.0, "profit_factor": 0.0, "gross_pnl": 0.0, "net_pnl": 0.0}

    total = len(trades)
    be_scratches = [t for t in trades if t["result"] == "BE_EXIT"]
    full_wins = [t for t in trades if t["pts"] > 0 and t["result"] != "BE_EXIT"]
    wins = [t for t in trades if t["pts"] > 0]
    losses = [t for t in trades if t["pts"] <= 0]
    win_rate = (len(full_wins) / total) * 100.0 if total else 0.0
    protected_rate = ((len(full_wins) + len(be_scratches)) / total) * 100.0 if total else 0.0
    gross_gains = sum(t["pts"] for t in wins)
    gross_losses = abs(sum(t["pts"] for t in losses))
    profit_factor = (gross_gains / gross_losses) if gross_losses > 0 else float("inf")

    net_pts = sum(t["pts"] for t in trades)
    net_pnl = net_pts * lot_size
    avg_win_pts = (sum(t["pts"] for t in full_wins) / len(full_wins)) if full_wins else 0.0
    avg_loss_pts = gross_losses / len(losses) if losses else 0.0
    expectancy_pts = net_pts / total if total else 0.0
    expectancy_inr = expectancy_pts * lot_size

    cum_pts = 0.0
    peak_pts = 0.0
    max_dd_pts = 0.0
    for t in trades:
        cum_pts += t["pts"]
        peak_pts = max(peak_pts, cum_pts)
        dd = peak_pts - cum_pts
        max_dd_pts = max(max_dd_pts, dd)
    max_dd_inr = max_dd_pts * lot_size

    cur_consec = 0
    max_consec = 0
    for t in trades:
        if t["pts"] <= 0:
            cur_consec += 1
            max_consec = max(max_consec, cur_consec)
        else:
            cur_consec = 0

    sym_up = symbol.upper()
    bt_spec = ASSET_BT_SPECS.get(sym_up, {})
    is_crypto = ("BTC" in sym_up) or ("ETH" in sym_up)
    cur = "$" if is_crypto else "₹"
    unit_label = bt_spec.get("unit_label", "1 BTC" if "BTC" in sym_up else "1 ETH") if is_crypto else f"1 Lot (Size: {lot_size})"

    print("\n" + "="*70)
    print(f"   🏆 PERFORMANCE REPORT: INSTITUTIONAL FRVP & LVN ({symbol})")
    print("="*70)
    print(f"  Total Trades Executed       : {total}")
    print(f"  Winning Trades (TP1/TP2/CVD): {len(full_wins)} ({win_rate:.1f}% | Incl. BE: {protected_rate:.1f}%)")
    print(f"  BE Protected (+0.85R)       : {len(be_scratches)}")
    print(f"  Losing Trades (SL/EOD)      : {len(losses)} ({(len(losses)/total)*100.0:.1f}%)")
    print(f"  Profit Factor               : {profit_factor:.2f}")
    print(f"  ──────────────────────────────────────────────────────────────────")
    print(f"  Net Points Captured         : {net_pts:+,.2f} pts")
    print(f"  Gross PnL ({unit_label:16s}): {cur}{net_pnl:+,.2f}")
    if is_crypto:
        fee_rate = bt_spec.get("fee_rate", 0.0008)
        est_fees = sum(t["entry"] * fee_rate for t in trades)
        print(f"  Est Exchange Fees (0.08% RT): -{cur}{est_fees:,.2f}")
        print(f"  Net After Fees ({unit_label:11s}): {cur}{net_pnl - est_fees:+,.2f}")
    else:
        # Indian Futures round-trip transaction costs + 1-tick slippage
        is_mcx = ("CRUDE" in sym_up) or ("GOLD" in sym_up)
        slippage_pts_rt = bt_spec.get("slippage_pts_rt", 1.0 if is_mcx else (4.0 if "BANKNIFTY" in sym_up else 2.0))
        stt_rate = bt_spec.get("stt_rate", 0.0001 if is_mcx else 0.0002)
        est_fees = 0.0
        for t in trades:
            notional = t["entry"] * lot_size
            brokerage_gst = 40.0 * 1.18
            stt_ctt = notional * stt_rate
            exch_sebi_stamp = notional * 0.00008
            slippage_inr = slippage_pts_rt * lot_size
            est_fees += brokerage_gst + stt_ctt + exch_sebi_stamp + slippage_inr
        print(f"  Est Brokerage/Taxes/Slippage: -{cur}{est_fees:,.2f}")
        print(f"  Net After Fees ({unit_label:11s}): {cur}{net_pnl - est_fees:+,.2f}")
    print(f"  Average Win                 : +{avg_win_pts:,.2f} pts (+{cur}{avg_win_pts*lot_size:,.0f})")
    print(f"  Average Loss (Tight SL)     : -{avg_loss_pts:,.2f} pts (-{cur}{avg_loss_pts*lot_size:,.0f})")
    print(f"  Win / Loss Ratio            : {avg_win_pts / (avg_loss_pts + 1e-5):.2f}x (Asymmetric R:R)")
    print(f"  Trade Expectancy            : {cur}{expectancy_inr:+,.2f} / trade")
    print(f"  Maximum Drawdown            : {max_dd_pts:,.2f} pts ({cur}{max_dd_inr:,.0f})")
    print(f"  Max Consecutive Losses      : {max_consec}")
    print("="*70 + "\n")

    return {
        "symbol": symbol,
        "trades": total,
        "wins": len(full_wins),
        "be_scratches": len(be_scratches),
        "win_rate": round(win_rate, 1),
        "protected_rate": round(protected_rate, 1),
        "profit_factor": round(profit_factor, 2),
        "net_pts": round(net_pts, 2),
        "gross_pnl": round(net_pnl, 2),
        "est_fees": round(est_fees, 2),
        "net_pnl": round(net_pnl - est_fees, 2),
        "max_dd_pts": round(max_dd_pts, 2),
    }


def _preload_historical_dataset(targets: list, max_days: int) -> dict:
    """Fetches historical datasets once for `max_days` so multi-window walk-forwards share one API pass."""
    import json
    import config
    preloaded = {}
    need_angel = any(ASSET_BT_SPECS.get(t, {}).get("kind") == "angel" for t in targets)
    now = datetime.now()
    from_dt = now - timedelta(days=max_days)

    if need_angel:
        from SmartApi.smartConnect import SmartConnect
        import pyotp
        cache_path = Path(__file__).parent / "instruments_cache.json"
        cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        try:
            smart = SmartConnect(api_key=config.ANGEL_API_KEY, timeout=20)
            totp = pyotp.TOTP(config.ANGEL_TOTP_SECRET).now()
            auth_resp = smart.generateSession(config.ANGEL_CLIENT_CODE, config.ANGEL_PIN, totp)
            if auth_resp.get("status"):
                for sym in targets:
                    spec = ASSET_BT_SPECS.get(sym, {})
                    if spec.get("kind") == "angel":
                        exch = spec["exchange"]
                        cache_key = spec["cache_key"]
                        tok = (
                            cache.get(cache_key, {}).get("token")
                            or config.ANGEL_TOKENS.get(cache_key, {}).get("token")
                            or spec["default_token"]
                        )
                        print(f"[Suite Fetch] Downloading {max_days}d 3m bars for {sym} ({exch}:{tok})...")
                        preloaded[sym] = _fetch_smartapi_candles_chunked(smart, exch, tok, from_dt, now)
        except Exception as e:
            print(f"❌ Angel One preload error: {e}")

    crypto_targets = [t for t in targets if ASSET_BT_SPECS.get(t, {}).get("kind") == "crypto"]
    if crypto_targets:
        from btc_client import fetch_btc_klines
        btc_days = max(max_days, 21)
        for sym in crypto_targets:
            binance_sym = ASSET_BT_SPECS[sym]["binance_symbol"]
            print(f"[Suite Fetch] Downloading {btc_days}d 15m bars for {binance_sym} (Binance)...")
            preloaded[sym] = fetch_btc_klines("15m", days=btc_days, symbol=binance_sym)

    return preloaded


def run_multi_window_backtest(
    symbol: str = "ALL",
    windows: tuple = (30, 90, 180, 365),
    crude_start_hhmm: int = 1100,
    nifty_anchor_time: str = "auto",
) -> dict:
    """Runs walk-forward multi-window backtests across specified lookbacks and prints comparison matrix."""
    targets = _resolve_bt_targets(symbol)
    preloaded = _preload_historical_dataset(targets, max(windows))

    matrix = {}
    for w in windows:
        print(f"\n{'#'*70}")
        print(f"   📊 WALK-FORWARD WINDOW: PAST {w} DAYS")
        print(f"{'#'*70}")
        res = run_frvp_historical_backtest(
            symbol=symbol,
            days=w,
            verbose=False,
            crude_start_hhmm=crude_start_hhmm,
            nifty_anchor_time=nifty_anchor_time,
            return_stats=True,
            preloaded_data=preloaded,
        )
        matrix[w] = res

    print("\n" + "="*94)
    print("   📊 MULTI-WINDOW BACKTEST MATRIX SUMMARY")
    print("="*94)
    print(f"  {'Window':<7} | {'Asset':<10} | {'Trades':<6} | {'TP Win%':<8} | {'Prot%':<7} | {'PF':<6} | {'Gross PnL':<14} | {'Net After Fees':<14}")
    print("  " + "-"*90)
    for w in windows:
        for sym, st in (matrix.get(w) or {}).items():
            cur = "$" if ("BTC" in sym.upper() or "ETH" in sym.upper()) else "₹"
            print(
                f"  {str(w)+'d':<7} | {sym:<10} | {st['trades']:<6} | {st['win_rate']:>5.1f}%  | "
                f"{st.get('protected_rate', st['win_rate']):>5.1f}% | {st['profit_factor']:<6.2f} | "
                f"{cur}{st['gross_pnl']:>+11,.2f} | {cur}{st['net_pnl']:>+11,.2f}"
            )
    print("="*94 + "\n")
    return matrix


# ─── CLI entry ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    parser = argparse.ArgumentParser(description="Institutional Backtester")
    parser.add_argument("--strategy",     choices=["frvp", "csv"], default="frvp", help="Strategy to backtest (default: frvp)")
    parser.add_argument("--symbol",       choices=["NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "CRUDEOIL", "GOLD", "BTC", "ETH", "ALL"], default="ALL", help="Asset symbol (default: ALL)")
    parser.add_argument("--days",         type=int, default=60, help="Historical days to backtest (default: 60)")
    parser.add_argument("--suite",        action="store_true", help="Run multiple rolling windows (default: 30,90,180,365)")
    parser.add_argument("--windows",      type=str, default="30,90,180,365", help="Comma-separated window days for --suite")
    parser.add_argument("--crude-start",  type=int, default=1100, help="Crude/Gold entry start HHMM IST (default: 1100)")
    parser.add_argument("--nifty-anchor", choices=["auto", "09:21", "09:15"], default="auto", help="FRVP anchor cutoff (default: auto -> NIFTY 09:21, Others 09:15)")
    parser.add_argument("--last",         type=int, default=None, help="(csv mode) Only backtest last N signals")
    parser.add_argument("--show-trades",  action="store_true", help="Print per-trade details")
    args = parser.parse_args()

    if args.strategy == "frvp":
        if args.suite:
            win_tuple = tuple(int(x.strip()) for x in args.windows.split(",") if x.strip())
            run_multi_window_backtest(
                symbol=args.symbol, windows=win_tuple,
                crude_start_hhmm=args.crude_start, nifty_anchor_time=args.nifty_anchor
            )
        else:
            run_frvp_historical_backtest(
                symbol=args.symbol, days=args.days, verbose=True,
                crude_start_hhmm=args.crude_start, nifty_anchor_time=args.nifty_anchor
            )
    else:
        run_backtest(limit=args.last, verbose=args.show_trades)
