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

def run_frvp_historical_backtest(symbol: str = "ALL", days: int = 14, verbose: bool = True):
    """
    Executes a multi-session institutional backtest of the Fixed Range Volume Profile (FRVP)
    and Low Volume Node (LVN) Rejection Playbook on actual historical 3-minute candles.
    """
    import json
    import config
    from SmartApi.smartConnect import SmartConnect
    import pyotp
    from frvp_lvn_engine import FixedRangeVolumeProfile

    targets = ["NIFTY", "CRUDEOIL"] if symbol.upper() == "ALL" else [symbol.upper()]

    try:
        smart = SmartConnect(api_key=config.ANGEL_API_KEY)
        totp = pyotp.TOTP(config.ANGEL_TOTP_SECRET).now()
        auth_resp = smart.generateSession(config.ANGEL_CLIENT_CODE, config.ANGEL_PIN, totp)
        if not auth_resp.get("status"):
            print(f"❌ Angel One authentication failed: {auth_resp.get('message')}")
            return
    except Exception as e:
        print(f"❌ Angel One connection error: {e}")
        return

    with open(Path(__file__).parent / "instruments_cache.json") as f:
        cache = json.load(f)

    for sym in targets:
        print("\n" + "="*70)
        print(f"   🏆 INSTITUTIONAL FRVP & LVN HISTORICAL BACKTEST: {sym}")
        print("="*70)

        now = datetime.now()
        from_dt = now - timedelta(days=days)

        if sym == "NIFTY":
            token = cache.get("NIFTY_FUT", {}).get("token", "58875")
            exchange = "NFO"
            bin_size = 2.5
            lot_size = 25
            cutoff_time_str = "09:21"
        else:  # CRUDEOIL
            token = cache.get("CRUDEOIL_FUT", {}).get("token", "576264")
            exchange = "MCX"
            bin_size = 2.0
            lot_size = 100
            cutoff_time_str = "09:15"

        params = {
            "exchange": exchange,
            "symboltoken": token,
            "interval": "THREE_MINUTE",
            "fromdate": from_dt.strftime("%Y-%m-%d 09:00"),
            "todate": now.strftime("%Y-%m-%d 23:30")
        }

        print(f"Fetching {sym} 3-min candles ({exchange} Token: {token}) from {from_dt.date()} to {now.date()}...")
        try:
            resp = smart.getCandleData(params)
            raw_candles = resp.get("data", []) if resp else []
        except Exception as e:
            print(f"Candle fetch error for {sym}: {e}")
            continue

        if not raw_candles:
            print(f"No candle data found for {sym}.")
            continue

        print(f"Successfully fetched {len(raw_candles)} candles across past {days} days.")

        # Group by calendar date
        daily_candles = {}
        for c in raw_candles:
            dt = datetime.fromisoformat(c[0])
            date_key = dt.date()
            daily_candles.setdefault(date_key, []).append({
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

        for i in range(1, len(sorted_dates)):
            prev_date = sorted_dates[i - 1]
            curr_date = sorted_dates[i]
            prev_day_candles = daily_candles[prev_date]
            curr_day_candles = daily_candles[curr_date]

            cutoff_dt = curr_day_candles[0]["dt"].replace(
                hour=int(cutoff_time_str.split(":")[0]),
                minute=int(cutoff_time_str.split(":")[1]),
                second=0
            )
            anchor_candles_raw = [c["raw"] for c in prev_day_candles] + \
                                 [c["raw"] for c in curr_day_candles if c["dt"] <= cutoff_dt]

            if len(anchor_candles_raw) < 15:
                continue

            try:
                profile = FixedRangeVolumeProfile.calculate(
                    anchor_candles_raw, bin_size=bin_size, symbol=sym,
                    anchor_start=prev_day_candles[0]["dt"], anchor_end=cutoff_dt
                )
            except Exception:
                continue

            poc = profile.poc
            lvns = profile.lvns

            if verbose:
                print(f"\n[{curr_date}] Calibration up to {cutoff_time_str}:")
                print(f"  Shape: {profile.profile_shape} | POC: {poc:.2f} | VAH: {profile.vah:.2f} | VAL: {profile.val:.2f}")
                print(f"  Identified LVNs ({len(lvns)}): {[f'{l.center_price:.1f} (Z: {l.price_low:.1f}-{l.price_high:.1f})' for l in lvns]}")

            session_candles = [c for c in curr_day_candles if c["dt"] > cutoff_dt]
            last_trade_idx = -10
            broken_lvns = set()
            session_trade_count = 0
            MAX_TRADES_PER_DAY = 3

            for c_idx, candle in enumerate(session_candles):
                if session_trade_count >= MAX_TRADES_PER_DAY:
                    break
                if c_idx - last_trade_idx < 4:
                    continue

                c_high = candle["high"]
                c_low = candle["low"]
                c_close = candle["close"]
                c_open = candle["open"]
                c_vol = candle["volume"]
                c_time = candle["dt"]

                prior_5 = session_candles[max(0, c_idx-5): c_idx]
                avg_vol = (sum(k["volume"] for k in prior_5) / len(prior_5)) if prior_5 else c_vol

                for lvn in lvns:
                    lvn_id = round(lvn.center_price, 1)
                    if lvn_id in broken_lvns:
                        continue

                    # Setup A: Support Bounce
                    if lvn.center_price < poc:
                        if (lvn.price_low - bin_size * 0.5) <= c_low <= (lvn.price_high + bin_size * 1.5):
                            if c_close >= lvn.price_low and c_close >= c_open and c_vol >= (avg_vol * 1.05):
                                entry = c_close
                                sl = round(lvn.price_low - (bin_size * 2.0), 2)
                                tp1 = round(poc, 2)
                                tp2 = round(lvn.upper_hvn if lvn.upper_hvn > poc else profile.vah, 2)
                                risk = max(1.0, round(entry - sl, 2))
                                reward1 = max(1.0, round(tp1 - entry, 2))

                                if reward1 / risk < 1.0:
                                    continue

                                trade_res = _simulate_trade_candles(session_candles[c_idx + 1:], entry, sl, tp1, tp2, "LONG")
                                trade_record = {
                                    "date": curr_date,
                                    "time": c_time.strftime("%H:%M"),
                                    "symbol": sym,
                                    "direction": "LONG",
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
                                }
                                trades.append(trade_record)
                                last_trade_idx = c_idx
                                session_trade_count += 1
                                if trade_res["result"] == "LOSS_SL":
                                    broken_lvns.add(lvn_id)
                                if verbose:
                                    print(f"  👉 [{trade_record['time']}] LONG @ {entry:.2f} (SL: {sl:.2f}, TP: {tp1:.2f}) -> {trade_res['result']} ({trade_res['pts']:+.2f} pts | ₹{trade_record['pnl_inr']:+,.0f})")
                                break

                    # Setup B: Resistance Rejection
                    elif lvn.center_price > poc:
                        if (lvn.price_low - bin_size * 1.5) <= c_high <= (lvn.price_high + bin_size * 0.5):
                            if c_close <= lvn.price_high and c_close <= c_open and c_vol >= (avg_vol * 1.05):
                                entry = c_close
                                sl = round(lvn.price_high + (bin_size * 2.0), 2)
                                tp1 = round(poc, 2)
                                tp2 = round(lvn.lower_hvn if lvn.lower_hvn < poc else profile.val, 2)
                                risk = max(1.0, round(sl - entry, 2))
                                reward1 = max(1.0, round(entry - tp1, 2))

                                if reward1 / risk < 1.0:
                                    continue

                                trade_res = _simulate_trade_candles(session_candles[c_idx + 1:], entry, sl, tp1, tp2, "SHORT")
                                trade_record = {
                                    "date": curr_date,
                                    "time": c_time.strftime("%H:%M"),
                                    "symbol": sym,
                                    "direction": "SHORT",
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
                                }
                                trades.append(trade_record)
                                last_trade_idx = c_idx
                                session_trade_count += 1
                                if trade_res["result"] == "LOSS_SL":
                                    broken_lvns.add(lvn_id)
                                if verbose:
                                    print(f"  👉 [{trade_record['time']}] SHORT @ {entry:.2f} (SL: {sl:.2f}, TP: {tp1:.2f}) -> {trade_res['result']} ({trade_res['pts']:+.2f} pts | ₹{trade_record['pnl_inr']:+,.0f})")
                                break

        _print_frvp_summary(trades, sym, lot_size)


def _simulate_trade_candles(candles: list, entry: float, sl: float, tp1: float, tp2: float, direction: str) -> dict:
    if not candles:
        return {"result": "EOD_EXIT", "exit_price": entry, "pts": 0.0, "held_bars": 0}

    for idx, c in enumerate(candles):
        h = c["high"]
        l = c["low"]

        if direction == "LONG":
            if l <= sl:
                pts = -(entry - sl)
                return {"result": "LOSS_SL", "exit_price": sl, "pts": round(pts, 2), "held_bars": idx + 1}
            if h >= tp2:
                pts = tp2 - entry
                return {"result": "WIN_TP2", "exit_price": tp2, "pts": round(pts, 2), "held_bars": idx + 1}
            if h >= tp1:
                pts = tp1 - entry
                return {"result": "WIN_TP1", "exit_price": tp1, "pts": round(pts, 2), "held_bars": idx + 1}
        else:  # SHORT
            if h >= sl:
                pts = -(sl - entry)
                return {"result": "LOSS_SL", "exit_price": sl, "pts": round(pts, 2), "held_bars": idx + 1}
            if l <= tp2:
                pts = entry - tp2
                return {"result": "WIN_TP2", "exit_price": tp2, "pts": round(pts, 2), "held_bars": idx + 1}
            if l <= tp1:
                pts = entry - tp1
                return {"result": "WIN_TP1", "exit_price": tp1, "pts": round(pts, 2), "held_bars": idx + 1}

    final_close = candles[-1]["close"]
    pts = (final_close - entry) if direction == "LONG" else (entry - final_close)
    res = "WIN_EOD" if pts > 0 else "LOSS_EOD"
    return {"result": res, "exit_price": final_close, "pts": round(pts, 2), "held_bars": len(candles)}


def _print_frvp_summary(trades: list, symbol: str, lot_size: int):
    if not trades:
        print(f"\nNo trades executed for {symbol}.")
        return

    total = len(trades)
    wins = [t for t in trades if t["pts"] > 0]
    losses = [t for t in trades if t["pts"] <= 0]
    win_rate = (len(wins) / total) * 100.0 if total else 0.0
    gross_gains = sum(t["pts"] for t in wins)
    gross_losses = abs(sum(t["pts"] for t in losses))
    profit_factor = (gross_gains / gross_losses) if gross_losses > 0 else float("inf")

    net_pts = sum(t["pts"] for t in trades)
    net_pnl = net_pts * lot_size
    avg_win_pts = gross_gains / len(wins) if wins else 0.0
    avg_loss_pts = gross_losses / len(losses) if losses else 0.0
    expectancy_pts = (win_rate/100.0 * avg_win_pts) - ((1.0 - win_rate/100.0) * avg_loss_pts)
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

    print("\n" + "="*70)
    print(f"   🏆 PERFORMANCE REPORT: INSTITUTIONAL FRVP & LVN ({symbol})")
    print("="*70)
    print(f"  Total Trades Executed       : {total}")
    print(f"  Winning Trades (TP1/TP2)    : {len(wins)} ({win_rate:.1f}%)")
    print(f"  Losing Trades (SL/EOD)      : {len(losses)} ({100.0 - win_rate:.1f}%)")
    print(f"  Profit Factor               : {profit_factor:.2f}")
    print(f"  ──────────────────────────────────────────────────────────────────")
    print(f"  Net Points Captured         : {net_pts:+.2f} pts")
    print(f"  Net Realized PnL (1 Lot)    : ₹{net_pnl:+,.2f}  (Lot Size: {lot_size})")
    print(f"  Average Win                 : +{avg_win_pts:.2f} pts (+₹{avg_win_pts*lot_size:,.0f})")
    print(f"  Average Loss (Tight SL)     : -{avg_loss_pts:.2f} pts (-₹{avg_loss_pts*lot_size:,.0f})")
    print(f"  Win / Loss Ratio            : {avg_win_pts / (avg_loss_pts + 1e-5):.2f}x (Asymmetric R:R)")
    print(f"  Trade Expectancy            : ₹{expectancy_inr:+,.2f} / trade")
    print(f"  Maximum Drawdown            : {max_dd_pts:.2f} pts (₹{max_dd_inr:,.0f})")
    print(f"  Max Consecutive Losses      : {max_consec}")
    print("="*70 + "\n")


# ─── CLI entry ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    parser = argparse.ArgumentParser(description="Institutional Backtester")
    parser.add_argument("--strategy",    choices=["frvp", "csv"], default="frvp", help="Strategy to backtest (default: frvp)")
    parser.add_argument("--symbol",      choices=["NIFTY", "CRUDEOIL", "ALL"], default="ALL", help="Asset symbol (default: ALL)")
    parser.add_argument("--days",        type=int, default=14, help="Historical days to backtest (default: 14)")
    parser.add_argument("--last",        type=int, default=None, help="(csv mode) Only backtest last N signals")
    parser.add_argument("--show-trades", action="store_true",    help="Print per-trade details")
    args = parser.parse_args()

    if args.strategy == "frvp":
        run_frvp_historical_backtest(symbol=args.symbol, days=args.days, verbose=True)
    else:
        run_backtest(limit=args.last, verbose=args.show_trades)
