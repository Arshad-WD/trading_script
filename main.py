import argparse
import json
import os
import threading
import time
import random
from datetime import datetime, timedelta
from typing import Optional
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import config
from angel_client import AngelClientManager
from vwap_tracker import VWAPTracker
from oi_analyzer import OIAnalyzer
from iceberg_detector import IcebergAbsorptionDetector
from lead_lag_monitor import LeadLagMonitor
from telegram_notifier import TelegramNotifier
from news_feed import ForexFactoryCalendar
from confluence_engine import ConfluenceEngine
from trade_logger import SignalLogger
from instrument_manager import update_config_tokens
from option_chain_fetcher import OptionChainFetcher
from websocket_feed import WebSocketFeed, build_callbacks
from market_hours import MarketHours
from mtf_filter import MultiTimeframeFilter
from position_sizer import PositionSizer
from live_trade_tracker import LiveTradeTracker
from tick_recorder import TickRecorder
from frvp_lvn_engine import (
    FRVPLVNEngine,
    fetch_and_calibrate_smartapi,
    fetch_and_calibrate_btc,
    create_default_calibrated_engine,
    get_index_specs,
)

_health_server_started = False


def _start_health_server() -> None:
    """Starts a tiny HTTP /health endpoint on $PORT (default 8080) for blitz.cloud / PaaS healthchecks."""
    global _health_server_started
    if _health_server_started:
        return
    port = int(os.getenv("PORT", "8080"))

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({
                "status": "ok",
                "service": "trading-engine",
                "ist": MarketHours.now_ist().isoformat(),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True, name="HealthServer").start()
        _health_server_started = True
        print(f"[HEALTH] HTTP healthcheck listening on 0.0.0.0:{port}/health", flush=True)
    except OSError as e:
        print(f"[HEALTH] Healthcheck server skipped ({e})", flush=True)


def display_economic_news() -> list:
    """
    Fetches and displays upcoming high-impact economic news from ForexFactory.
    Returns events list so execution can avoid slippage windows (+/- 15 mins).
    """
    cal = ForexFactoryCalendar()
    events = cal.get_upcoming_high_impact(hours_ahead=48)
    if events:
        print("\n📅 [UPCOMING HIGH-IMPACT ECONOMIC EVENTS - FOREXFACTORY]")
        for e in events[:4]:
            print(f"   ⚡ {e['country']} | {e['title']} | Forecast: {e['forecast']} | Time: {e['time_ist']}")
        print()
    return events

def run_simulation():
    """
    Simulates real market conditions with Nifty & BankNifty live ticks,
    whale volume surges, iceberg absorption, sliced orders, and option chain levels.
    """
    _start_health_server()
    print("\n" + "="*65, flush=True)
    print("   STARTING REALISTIC MARKET ENGINE (SIMULATION MODE)", flush=True)
    print("="*65 + "\n", flush=True)

    display_economic_news()

    notifier = TelegramNotifier()
    logger = SignalLogger()
    nifty_vwap = VWAPTracker("NIFTY")
    bn_vwap = VWAPTracker("BANKNIFTY")
    iceberg_detector = IcebergAbsorptionDetector(
        volume_threshold=10000,
        price_tolerance_points=3.0,
        window_seconds=15
    )
    lead_lag = LeadLagMonitor(divergence_threshold_pct=0.20)

    # Simulated starting levels matching Telegram screenshots
    call_wall = 25000.0
    put_wall = 24900.0
    gamma_plus_wall = 25100.0
    gamma_minus_wall = 24900.0
    levels = {
        "call_wall": call_wall,
        "put_wall": put_wall,
        "gamma_plus": gamma_plus_wall,
        "gamma_minus": gamma_minus_wall
    }

    nifty_price = 24995.0
    bn_price = 59012.0
    lead_lag.set_day_open(nifty_price, bn_price)

    # Initial LEVELS snapshot
    levels_msg = OIAnalyzer.format_levels_report(
        symbol="NIFTY", spot_price=nifty_price,
        call_wall=call_wall, call_oi=27810000, second_call_wall=25100,
        put_wall=put_wall, put_oi=24580000, second_put_wall=24800,
        max_pain=24900, pcr=0.81, gamma_plus=gamma_plus_wall,
        gamma_minus=gamma_minus_wall, zero_gamma=25162.22
    )
    notifier.send_alert("LEVELS", levels_msg)

    # ── FRVP & LVN Engine Calibration (Institutional SOP) ───────────
    frvp_engine = create_default_calibrated_engine(symbol="NIFTY", current_price=nifty_price, bin_size=2.5)
    print("\n" + frvp_engine.format_calibration_report() + "\n", flush=True)
    notifier.send_alert("VOLUME PROFILE BENCHMARK", frvp_engine.format_calibration_report())

    print("[INFO] Simulated market stream running. Press Ctrl+C to exit.\n", flush=True)

    sim_time = datetime.now().replace(hour=10, minute=15, second=0)
    step = 0
    cum_delta = 5390.0
    last_whale_alert = None

    try:
        while True:
            step += 1
            sim_time += timedelta(seconds=2)

            # Price action drift
            if step in [1, 2, 3]:
                # Simulate absorption at Call wall (price hovers near 24,995 - 25,000)
                nifty_delta = random.choice([0.0, 0.5])
                bn_delta = -35.0  # BankNifty dragging bearish strongly
                tick_vol = 60000 if step == 1 else random.randint(400, 1500)
                side = "BUY"
            elif step == 10:
                # BankNifty Whale Breakout
                bn_delta = -25.0
                nifty_delta = -1.0
                tick_vol = 1320
                side = "SELL"
            else:
                nifty_delta = random.choice([-2.0, -1.0, 0.0, 1.0, 2.0])
                bn_delta = random.choice([-15.0, -5.0, 5.0, 15.0])
                tick_vol = random.randint(500, 2500)
                side = "BUY" if nifty_delta >= 0 else "SELL"

            nifty_price = round(nifty_price + nifty_delta, 2)
            bn_price = round(bn_price + bn_delta, 2)
            cum_delta += tick_vol if side == "BUY" else -tick_vol

            # Update VWAPs
            n_state = nifty_vwap.update(sim_time, nifty_price, tick_vol)
            bn_state = bn_vwap.update(sim_time, bn_price, tick_vol * 2)

            # Process ticks for Whale & Absorption detection
            resolved_whale_alerts = iceberg_detector.on_tick(
                timestamp=sim_time, price=nifty_price, incremental_volume=tick_vol,
                side=side, cum_delta=cum_delta, symbol="NSE:NIFTY-I",
                call_wall=call_wall, put_wall=put_wall
            )
            for alert in resolved_whale_alerts:
                last_whale_alert = alert
                notifier.send_alert("WHALE ALERT", alert["formatted_message"])

            # Check for Sliced Order pattern
            sliced_alert = iceberg_detector.check_sliced_order(symbol="NSE:NIFTY-I")
            if sliced_alert:
                notifier.send_alert("SLICED ORDER", sliced_alert["formatted_message"])

            # Evaluate FRVP & LVN Orderflow Rejection Engine (Strict Waiting Rule)
            lvn_signal = frvp_engine.on_tick(
                timestamp=sim_time, price=nifty_price, volume=tick_vol,
                side=side, whale_alert=last_whale_alert
            )
            if lvn_signal:
                notifier.send_alert("A+ INSTITUTIONAL LVN SETUP", lvn_signal["formatted_message"])
                logger.log_trade(
                    symbol=lvn_signal["symbol"],
                    direction=lvn_signal["direction"],
                    setup_type=lvn_signal["grade"],
                    score=lvn_signal["score"],
                    entry=lvn_signal["entry"],
                    sl=lvn_signal["stop_loss"],
                    t1=lvn_signal["target_1"],
                    t2=lvn_signal["target_2"],
                    rr=lvn_signal["risk_reward"]
                )

            engaged = frvp_engine.engaged_lvn
            lvn_state = None
            if engaged:
                lvn_state = {
                    "is_at_lvn": True,
                    "lvn_center": engaged.center_price,
                    "poc": frvp_engine.profile.poc if frvp_engine.profile else nifty_price,
                    "orderflow_confirmed": bool(lvn_signal),
                    "confirmations": lvn_signal.get("confirmations", []) if lvn_signal else [],
                    "stop_loss": lvn_signal.get("stop_loss") if lvn_signal else None,
                    "target_1": lvn_signal.get("target_1") if lvn_signal else None,
                    "target_2": lvn_signal.get("target_2") if lvn_signal else None,
                    "checklist": lvn_signal.get("checklist") if lvn_signal else None,
                }

            # Update Lead-Lag Monitor
            ll_state = lead_lag.update(nifty_price, n_state["vwap"], bn_price, bn_state["vwap"])

            # Evaluate Confluence Engine (A+ High Probability Setup)
            confluence_setup = ConfluenceEngine.evaluate_setup(
                current_price=nifty_price, symbol="NIFTY",
                vwap_state=n_state, levels=levels,
                whale_alert=last_whale_alert, lead_lag_state=ll_state,
                timestamp=sim_time,
                is_simulated=True,
                lvn_state=lvn_state
            )
            if confluence_setup and confluence_setup["score"] >= ConfluenceEngine.MIN_A_PLUS_SCORE:
                # Deliver A+ setup alert
                notifier.send_alert("A+ INSTITUTIONAL SETUP", confluence_setup["formatted_message"])
                # Log to CSV
                logger.log_trade(
                    symbol=confluence_setup["symbol"],
                    direction=confluence_setup["direction"],
                    setup_type=confluence_setup["grade"],
                    score=confluence_setup["score"],
                    entry=confluence_setup["entry"],
                    sl=confluence_setup["stop_loss"],
                    t1=confluence_setup["target_1"],
                    t2=confluence_setup["target_2"],
                    rr=confluence_setup["risk_reward"]
                )
                last_whale_alert = None  # Reset so it doesn't re-trigger continuously

            # Periodic Status Line
            if step % 4 == 0:
                print(
                    f"[{sim_time.strftime('%H:%M:%S')}] "
                    f"NIFTY: {nifty_price:.2f} (VWAP: {n_state['vwap']:.2f}) | "
                    f"BANKNIFTY: {bn_price:.2f} | "
                    f"Lead-Lag: {ll_state['signal']}",
                    flush=True
                )

            time.sleep(1)

    except KeyboardInterrupt:
        print("\n[INFO] Simulation stopped by user.", flush=True)

def run_angel_live(with_btc: bool = False):
    """
    Connects to Angel One SmartAPI with:
      - Auto-rollover Nifty & MCX Crude Oil Futures tokens (instrument_manager)
      - Real-time WebSocket tick-by-tick streaming for NSE & MCX
      - Live option chain levels refreshed every 5 min (option_chain_fetcher)
      - Multi-Asset VWAP, Iceberg & Whale absorption monitoring
    """
    _start_health_server()
    print("\n" + "="*65, flush=True)
    print("   CONNECTING TO LIVE ANGEL ONE SMARTAPI (MULTI-ASSET FEED)", flush=True)
    print("="*65 + "\n", flush=True)

    client = AngelClientManager()
    if not client.is_connected():
        print("[ERROR] Angel One authentication failed. Check credentials in .env.", flush=True)
        return

    print(f"[SUCCESS] Connected to Angel One! User: {client.user_profile.get('name')}", flush=True)
    news_events = display_economic_news()

    def _is_news_caution(_now: datetime) -> bool:
        return any(abs(ev.get("diff_minutes", 999)) <= 15 for ev in news_events)

    # ── STEP 1: Auto-rollover Futures tokens (Nifty/BN/FINNIFTY/SENSEX/Crude/GoldM) ─
    resolved_tokens = update_config_tokens(smart_api=client.smart_api)
    angel_asset_specs = [
        {"key": "NIFTY",     "tok_key": "NIFTY_FUT",     "exch": "NFO", "bin": 12.5,  "anchor": "09:21", "open_exch": "NSE", "window": config.EVALUATION_WINDOW_SECONDS},
        {"key": "BANKNIFTY", "tok_key": "BANKNIFTY_FUT", "exch": "NFO", "bin": 25.0,  "anchor": "09:15", "open_exch": "NSE", "window": config.EVALUATION_WINDOW_SECONDS},
        {"key": "FINNIFTY",  "tok_key": "FINNIFTY_FUT",  "exch": "NFO", "bin": 12.5,  "anchor": "09:15", "open_exch": "NSE", "window": config.EVALUATION_WINDOW_SECONDS},
        {"key": "SENSEX",    "tok_key": "SENSEX_FUT",    "exch": "BFO", "bin": 32.5,  "anchor": "09:15", "open_exch": "BSE", "window": config.EVALUATION_WINDOW_SECONDS},
        {"key": "CRUDEOIL",  "tok_key": "CRUDEOIL_FUT",  "exch": "MCX", "bin": 4.0,   "anchor": "09:15", "open_exch": "MCX", "window": 20},
        {"key": "GOLD",      "tok_key": "GOLD_FUT",      "exch": "MCX", "bin": 250.0, "anchor": "09:15", "open_exch": "MCX", "window": 20},
    ]
    for spec in angel_asset_specs:
        fut_info = resolved_tokens.get(spec["tok_key"], {})
        print(
            f"[AUTO-ROLLOVER] {spec['key']:10s} → Token: {fut_info.get('token')} | "
            f"Symbol: {fut_info.get('symbol')} | Expiry: {fut_info.get('expiry')}",
            flush=True
        )

    notifier   = TelegramNotifier()
    sig_logger = SignalLogger()
    lead_lag   = LeadLagMonitor(divergence_threshold_pct=0.20)

    vwaps = {spec["key"]: VWAPTracker(spec["key"]) for spec in angel_asset_specs}
    icebergs = {}
    for spec in angel_asset_specs:
        key = spec["key"]
        if key == "NIFTY":
            w_vol = config.WHALE_VOLUME_THRESHOLD
            a_pts = config.ABSORPTION_PRICE_POINTS
        else:
            w_vol = config.ASSET_CONFIGS[key]["whale_volume"]
            a_pts = config.ASSET_CONFIGS[key]["absorption_points"]
        icebergs[key] = IcebergAbsorptionDetector(
            volume_threshold=w_vol,
            price_tolerance_points=a_pts,
            window_seconds=spec["window"],
        )

    # Initial REST snapshot
    data = client.get_spot_and_futures()
    print(f"\n[SNAPSHOT]", flush=True)
    for spot_key in ("NIFTY_SPOT", "BANKNIFTY_SPOT", "FINNIFTY_SPOT", "SENSEX_SPOT"):
        s_data = data.get(config.ANGEL_TOKENS[spot_key]["token"], {})
        print(f"  {spot_key:15s}: LTP {s_data.get('ltp')} | Open: {s_data.get('open')} | Chg: {s_data.get('percent_change')}%", flush=True)
    for spec in angel_asset_specs:
        f_data = data.get(config.ANGEL_TOKENS[spec["tok_key"]]["token"], {})
        print(
            f"  {spec['tok_key']:15s}: LTP {f_data.get('ltp')} | "
            f"Vol: {f_data.get('volume', 0):,} | OI: {f_data.get('oi', 0):,} | VWAP: {f_data.get('avg_price', 0):,}",
            flush=True
        )
    print("", flush=True)

    n_spot0 = data.get(config.ANGEL_TOKENS["NIFTY_SPOT"]["token"], {})
    bn_spot0 = data.get(config.ANGEL_TOKENS["BANKNIFTY_SPOT"]["token"], {})
    if n_spot0.get("open", 0) > 0 and bn_spot0.get("open", 0) > 0:
        lead_lag.set_day_open(n_spot0["open"], bn_spot0["open"])

    # ── STEP 2: Option chain fetcher (5-min background refresh) ───────────
    levels_ref = {
        "call_wall":  25200.0,
        "put_wall":   25000.0,
        "gamma_plus": 25300.0,
        "gamma_minus": 24900.0,
        "max_pain":   25100.0,
        "pcr":        0.95,
    }
    oc_fetcher = OptionChainFetcher(smart_api=client.smart_api)
    if MarketHours.is_market_open(exchange="NSE"):
        initial_levels = oc_fetcher.fetch_once()
        if initial_levels:
            levels_ref.update(initial_levels)
            print(f"[OC] Call Wall: {initial_levels['call_wall']} | Put Wall: {initial_levels['put_wall']} | PCR: {initial_levels['pcr']}", flush=True)
    else:
        print("[OC] NSE equity session closed — option chain in standby mode.", flush=True)

    def _oc_sync_loop():
        while True:
            time.sleep(oc_fetcher.interval)
            if MarketHours.is_market_open(exchange="NSE"):
                new_levels = oc_fetcher.fetch_once()
                if new_levels:
                    levels_ref.update(new_levels)

    _oc_thread = threading.Thread(target=_oc_sync_loop, daemon=True, name="OptionChainSync")
    _oc_thread.start()

    tick_recorder = TickRecorder()

    # ── STEP 3: Calibrate FRVP & LVN Engines FIRST (serialized, no MTF contention) ─
    print("\n[FRVP] Calibrating Fixed Range Volume Profiles (NIFTY->09:21 | Others->09:15)...", flush=True)
    frvps = {}
    for spec in angel_asset_specs:
        key = spec["key"]
        eng = fetch_and_calibrate_smartapi(
            smart_api=client.smart_api,
            symbol=key,
            exchange=spec["exch"],
            token=config.ANGEL_TOKENS[spec["tok_key"]]["token"],
            bin_size=spec["bin"],
            anchor_time=spec["anchor"],
        )
        frvps[key] = eng
        print(eng.format_calibration_report(), flush=True)
        notifier.send_alert(f"VOLUME PROFILE BENCHMARK ({key})", eng.format_calibration_report())

    # ── STEP 4: Multi-Timeframe (15M) Trend Filters (staggered startup) ────
    mtfs = {}
    for idx, spec in enumerate(angel_asset_specs):
        key = spec["key"]
        mtf = MultiTimeframeFilter(
            smart_api=client.smart_api,
            symbol=key,
            token=config.ANGEL_TOKENS[spec["tok_key"]]["token"],
            exchange=spec["exch"],
        )
        mtf.start_background_tracker(initial_delay=2.0 + idx * 1.5)
        mtfs[key] = mtf

    # Background auto-recalibration: NIFTY 09:21 IST | All other Angel Futures 09:15 IST
    def _frvp_recal_loop():
        last_recal_date = {spec["key"]: None for spec in angel_asset_specs}
        while True:
            time.sleep(20)
            now_ist = MarketHours.now_ist()
            if not MarketHours.is_market_open(now_ist, exchange="MCX"):
                continue
            today = now_ist.date()
            hhmm = now_ist.hour * 100 + now_ist.minute
            for spec in angel_asset_specs:
                key = spec["key"]
                anchor_hhmm = int(spec["anchor"].replace(":", ""))
                if (
                    hhmm >= anchor_hhmm
                    and last_recal_date[key] != today
                    and MarketHours.is_market_open(now_ist, exchange=spec["open_exch"])
                ):
                    fresh = fetch_and_calibrate_smartapi(
                        smart_api=client.smart_api,
                        symbol=key,
                        exchange=spec["exch"],
                        token=config.ANGEL_TOKENS[spec["tok_key"]]["token"],
                        bin_size=spec["bin"],
                        anchor_time=spec["anchor"],
                    )
                    if fresh.profile:
                        frvps[key].profile = fresh.profile
                        frvps[key].active_lvns = fresh.active_lvns
                        frvps[key]._flip_counts.clear()
                        notifier.send_alert(
                            f"FRVP AUTO-RECALIBRATED ({key} {spec['anchor']})",
                            frvps[key].format_calibration_report(),
                        )
                    last_recal_date[key] = today

    threading.Thread(target=_frvp_recal_loop, daemon=True, name="FRVPRecalSync").start()

    # ── STEP 5: Market Hours Check (NSE, BSE & MCX) ────────────────────────
    nse_phase = MarketHours.session_phase(exchange="NSE")
    bse_phase = MarketHours.session_phase(exchange="BSE")
    mcx_phase = MarketHours.session_phase(exchange="MCX")
    nse_open  = MarketHours.is_market_open(exchange="NSE")
    bse_open  = MarketHours.is_market_open(exchange="BSE")
    mcx_open  = MarketHours.is_market_open(exchange="MCX")

    print(f"[MARKET STATUS] Current IST: {MarketHours.now_ist().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print(f"  • NSE (Equity / F&O): {nse_phase} ({'OPEN' if nse_open else 'CLOSED'})", flush=True)
    print(f"  • BSE (Sensex BFO)  : {bse_phase} ({'OPEN' if bse_open else 'CLOSED'})", flush=True)
    print(f"  • MCX (Commodities) : {mcx_phase} ({'OPEN' if mcx_open else 'CLOSED'})\n", flush=True)

    # ── STEP 6: WebSocket real-time feed ───────────────────────────────────
    state_ref = {}
    callbacks = build_callbacks(
        vwap_tracker_nifty=vwaps["NIFTY"],
        vwap_tracker_bn=vwaps["BANKNIFTY"],
        iceberg_detector=icebergs["NIFTY"],
        lead_lag_monitor=lead_lag,
        confluence_engine_cls=ConfluenceEngine,
        oi_analyzer_cls=OIAnalyzer,
        notifier=notifier,
        logger_obj=sig_logger,
        levels_ref=levels_ref,
        state_ref=state_ref,
        mtf_filter=mtfs["NIFTY"],
        vwap_tracker_crude=vwaps["CRUDEOIL"],
        iceberg_detector_crude=icebergs["CRUDEOIL"],
        frvp_engine_nifty=frvps["NIFTY"],
        frvp_engine_crude=frvps["CRUDEOIL"],
        mtf_filter_crude=mtfs["CRUDEOIL"],
        news_caution_fn=_is_news_caution,
        frvp_engine_bn=frvps["BANKNIFTY"],
        mtf_filter_bn=mtfs["BANKNIFTY"],
        iceberg_detector_bn=icebergs["BANKNIFTY"],
        tick_recorder=tick_recorder,
        frvp_engine_fin=frvps["FINNIFTY"],
        mtf_filter_fin=mtfs["FINNIFTY"],
        iceberg_detector_fin=icebergs["FINNIFTY"],
        vwap_tracker_fin=vwaps["FINNIFTY"],
        frvp_engine_sensex=frvps["SENSEX"],
        mtf_filter_sensex=mtfs["SENSEX"],
        iceberg_detector_sensex=icebergs["SENSEX"],
        vwap_tracker_sensex=vwaps["SENSEX"],
        frvp_engine_gold=frvps["GOLD"],
        mtf_filter_gold=mtfs["GOLD"],
        iceberg_detector_gold=icebergs["GOLD"],
        vwap_tracker_gold=vwaps["GOLD"],
    )
    feed = WebSocketFeed(angel_client=client, callbacks=callbacks)

    print("[INFO] Starting real-time WebSocket tick stream. Press Ctrl+C to exit.\n", flush=True)
    notifier.send_alert("SYSTEM", (
        f"🚀 Trading Engine LIVE (Multi-Asset)\n"
        f"Mode: WebSocket (Tick-by-Tick Feed)\n"
        f"NSE/BSE: {nse_phase} | MCX: {mcx_phase}\n"
        f"Angel Feeds: NIFTY, BANKNIFTY, FINNIFTY, SENSEX, CRUDEOIL, GOLDM\n"
        + ("Crypto Feeds: BTCUSDT, ETHUSDT (Binance 24/7)\n" if with_btc else "")
        + "Live Ticks Streaming Active!"
    ))

    crypto_feeds = start_crypto_streams(notifier, sig_logger, tick_recorder=tick_recorder) if with_btc else []

    try:
        feed.start()
        # Main thread stays alive — WebSocket runs in its daemon thread
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[INFO] Stopping…", flush=True)
        feed.stop()
        for cf in crypto_feeds:
            cf.stop()
        tick_recorder.flush()
        print("[INFO] WebSocket feed stopped. Goodbye.", flush=True)


def start_crypto_stream_worker(
    notifier,
    sig_logger,
    tick_recorder=None,
    symbol: str = "BTCUSDT",
    bin_size: Optional[float] = None,
    fp_bin: Optional[float] = None,
    min_wall_qty: Optional[float] = None,
):
    """Starts a 24/7 zero-auth Binance WebSocket L2 + FRVP engine for a crypto symbol (BTCUSDT/ETHUSDT)."""
    from btc_client import BTCWebSocketFeed
    from dom_analyzer import DOMOrderBookAnalyzer

    sym_up = symbol.upper()
    specs = get_index_specs(sym_up)
    resolved_bin = bin_size if bin_size is not None else specs["profile_bin"]
    resolved_fp_bin = fp_bin if fp_bin is not None else specs["footprint_bin"]
    resolved_wall = min_wall_qty if min_wall_qty is not None else (10.0 if "ETH" in sym_up else 2.0)

    crypto_frvp = fetch_and_calibrate_btc(symbol=sym_up, bin_size=resolved_bin, footprint_bin_size=resolved_fp_bin)
    crypto_dom = DOMOrderBookAnalyzer(symbol=sym_up, min_wall_qty=resolved_wall)
    crypto_vwap = VWAPTracker(sym_up)
    asset_cfg = config.ASSET_CONFIGS.get(sym_up, config.ASSET_CONFIGS["BTCUSDT"])
    crypto_iceberg = IcebergAbsorptionDetector(
        volume_threshold=asset_cfg["whale_volume"],
        price_tolerance_points=asset_cfg["absorption_points"],
        window_seconds=20,
    )
    print(crypto_frvp.format_calibration_report(), flush=True)
    notifier.send_alert(f"VOLUME PROFILE BENCHMARK ({sym_up})", crypto_frvp.format_calibration_report())

    c_state = {"count": 0, "last_whale": None, "last_recal_day": None}
    c_tracker = LiveTradeTracker()
    short_label = sym_up.replace("USDT", "")

    def _crypto_recal_loop():
        while True:
            time.sleep(30)
            now_ist = MarketHours.now_ist()
            crypto_day = (now_ist - timedelta(hours=3, minutes=30)).date()
            hhmm = now_ist.hour * 100 + now_ist.minute
            if hhmm >= 330 and c_state["last_recal_day"] != crypto_day:
                fresh_c = fetch_and_calibrate_btc(symbol=sym_up, bin_size=resolved_bin, footprint_bin_size=resolved_fp_bin)
                if fresh_c.profile:
                    crypto_frvp.profile = fresh_c.profile
                    crypto_frvp.active_lvns = fresh_c.active_lvns
                    crypto_frvp._flip_counts.clear()
                    c_state["last_recal_day"] = crypto_day
                    notifier.send_alert(f"FRVP AUTO-RECALIBRATED ({short_label} 03:30)", crypto_frvp.format_calibration_report())

    threading.Thread(target=_crypto_recal_loop, daemon=True, name=f"{short_label}RecalSync").start()

    def on_crypto_trade(tick: dict):
        ltp = tick["ltp"]
        vol = tick["volume"]
        now = tick["timestamp"]
        if ltp <= 0:
            return
        crypto_vwap.update(now, ltp, max(1, int(vol * 100)))
        dom_state = crypto_dom.analyze(
            timestamp=now, ltp=ltp, inc_vol=vol,
            best_5_buy=tick.get("best_5_buy"), best_5_sell=tick.get("best_5_sell"),
            total_buy_qty=tick.get("total_buy_qty", 0), total_sell_qty=tick.get("total_sell_qty", 0),
        )
        side = tick.get("side") or dom_state["side"]

        if tick_recorder and vol > 0:
            tick_recorder.record(sym_up, now, ltp, vol, side, dom_imbalance=dom_state.get("dom_imbalance_ratio", 1.0))

        c_tracker.on_tick(
            symbol=sym_up, price=ltp, timestamp=now,
            inc_vol=vol, side=side, notifier=notifier,
        )

        resolved = crypto_iceberg.on_tick(
            timestamp=now, price=ltp, incremental_volume=vol,
            side=side, cum_delta=crypto_frvp.footprint_aggregator.cum_delta,
            symbol=f"BINANCE:{sym_up}",
        )
        for a in resolved:
            c_state["last_whale"] = a
            notifier.send_alert(f"{short_label} WHALE ABSORPTION", a["formatted_message"])

        sliced_c = crypto_iceberg.check_sliced_order(symbol=f"BINANCE:{sym_up}")
        if sliced_c:
            notifier.send_alert(f"{short_label} SLICED ICEBERG ORDER", sliced_c["formatted_message"])

        sig = crypto_frvp.on_tick(
            timestamp=now, price=ltp, volume=vol, side=side,
            whale_alert=c_state.get("last_whale"), dom_state=dom_state,
        )
        if sig:
            notifier.send_alert(f"A+ INSTITUTIONAL LVN SETUP ({sym_up})", sig["formatted_message"])
            c_tracker.register_signal(sig, timestamp=now)
            sig_logger.log_trade(
                symbol=sig["symbol"], direction=sig["direction"],
                setup_type=sig["grade"], score=sig["score"],
                entry=sig["entry"], sl=sig["stop_loss"],
                t1=sig["target_1"], t2=sig["target_2"], rr=sig["risk_reward"],
            )
            c_state["last_whale"] = None

        c_state["count"] += 1
        if c_state["count"] % 40 == 1:
            print(
                f"[{now.strftime('%H:%M:%S')}] [{sym_up}] LTP: ${ltp:,.2f} | "
                f"Side: {side} | DOM: {dom_state['dom_bias']} | State: {crypto_frvp.current_state}",
                flush=True
            )

    crypto_feed = BTCWebSocketFeed(on_trade_cb=on_crypto_trade, symbol=sym_up.lower())
    crypto_feed.start()
    return crypto_feed


def start_btc_stream_worker(notifier, sig_logger, tick_recorder=None):
    """Backward-compatible wrapper starting BTCUSDT stream worker."""
    return start_crypto_stream_worker(
        notifier, sig_logger, tick_recorder=tick_recorder,
        symbol="BTCUSDT", bin_size=150.0, fp_bin=25.0, min_wall_qty=2.0,
    )


def start_crypto_streams(notifier, sig_logger, tick_recorder=None) -> list:
    """Starts 24/7 Binance live streams for BTCUSDT and ETHUSDT."""
    return [
        start_crypto_stream_worker(
            notifier, sig_logger, tick_recorder=tick_recorder,
            symbol="BTCUSDT", bin_size=150.0, fp_bin=25.0, min_wall_qty=2.0,
        ),
        start_crypto_stream_worker(
            notifier, sig_logger, tick_recorder=tick_recorder,
            symbol="ETHUSDT", bin_size=6.0, fp_bin=1.5, min_wall_qty=10.0,
        ),
    ]


def run_btc_live():
    """Standalone 24/7 BTCUSDT & ETHUSDT live orderflow engine (Zero broker API keys required)."""
    _start_health_server()
    print("\n" + "="*65, flush=True)
    print("   CONNECTING TO 24/7 BTC & ETH LIVE ORDERFLOW (BINANCE PUBLIC)", flush=True)
    print("="*65 + "\n", flush=True)
    notifier = TelegramNotifier()
    sig_logger = SignalLogger()
    tick_recorder = TickRecorder()
    crypto_feeds = start_crypto_streams(notifier, sig_logger, tick_recorder=tick_recorder)
    notifier.send_alert("SYSTEM", "🚀 BTCUSDT & ETHUSDT 24/7 Live Orderflow Engine ACTIVE (L2 DOM + FRVP + Taker Delta)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[INFO] Stopping crypto feeds…", flush=True)
        for cf in crypto_feeds:
            cf.stop()
        tick_recorder.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Institutional Orderflow & Lead-Lag Trading Engine")
    parser.add_argument("--simulate",  action="store_true", help="Run with simulated market feed")
    parser.add_argument("--backtest",  action="store_true", help="Run backtester on signals_history.csv")
    parser.add_argument("--last",      type=int, default=None, help="(backtest) Only last N signals")
    parser.add_argument("--show-trades", action="store_true",  help="(backtest) Verbose per-trade output")
    parser.add_argument("--broker",    choices=["angel", "binance", "dhan"], default="angel", help="Broker/Feed (angel, binance for 24/7 BTC/ETH, dhan)")
    parser.add_argument("--with-btc",  action="store_true", help="Run 24/7 BTCUSDT & ETHUSDT streams alongside Angel One")
    args = parser.parse_args()

    if args.backtest:
        from backtester import run_backtest
        run_backtest(limit=args.last, verbose=args.show_trades)
    elif args.simulate:
        run_simulation()
    elif args.broker == "binance":
        run_btc_live()
    elif args.broker == "angel":
        run_angel_live(with_btc=args.with_btc)
    elif args.broker == "dhan":
        run_simulation()
