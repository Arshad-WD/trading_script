"""
websocket_feed.py
─────────────────
Real-time tick-by-tick market data via Angel One SmartWebSocket v2.
Replaces the 2-second REST polling loop in run_angel_live().

Subscribed tokens (SNAP_QUOTE mode = full depth + OI):
  - 99926000  : Nifty 50 Spot  (NSE)
  - 99926009  : Nifty Bank Spot (NSE)
  - <dynamic> : Nifty Futures (NFO) — resolved by instrument_manager at startup

Usage (from main.py):
    feed = WebSocketFeed(angel_client, callbacks)
    feed.start()
    # callbacks fire on every tick — no polling needed
    feed.stop()
"""

import json
import logging
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from market_hours import MarketHours

logger = logging.getLogger("WebSocketFeed")

# If no tick received for this many seconds → declare feed stale and reconnect
HEARTBEAT_TIMEOUT_SECONDS = 45

# Angel One SmartWebSocket subscription modes
MODE_LTP        = 1   # Last Traded Price only
MODE_QUOTE      = 2   # LTP + OHLC
MODE_SNAP_QUOTE = 3   # Full: LTP + OHLC + Volume + OI + Depth (we use this)

# Reconnect parameters
MAX_RECONNECT_ATTEMPTS = 10
RECONNECT_DELAY_SECONDS = 5


class WebSocketFeed:
    """
    Wraps Angel One SmartWebSocket v2 to deliver real-time ticks
    via registered callbacks instead of polling.

    Callbacks dict keys (all optional):
        "on_nifty_tick"    : fn(tick: dict)   — called for Nifty spot ticks
        "on_bn_tick"       : fn(tick: dict)   — called for BankNifty spot ticks
        "on_futures_tick"  : fn(tick: dict)   — called for Nifty Futures ticks
        "on_any_tick"      : fn(tick: dict)   — called for every tick regardless
        "on_connect"       : fn()             — called when WS connects
        "on_disconnect"    : fn(reason: str)  — called on disconnect
        "on_error"         : fn(err: str)     — called on WS error
    """

    def __init__(self, angel_client, callbacks: dict = None):
        """
        angel_client: AngelClientManager instance (must already be authenticated).
        callbacks: dict of optional callback functions (see class docstring).
        """
        self._client = angel_client
        self._callbacks = callbacks or {}
        self._ws = None
        self._running = False
        self._reconnect_count = 0
        self._thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._last_tick_time: Optional[datetime] = None

        # Token → instrument mapping (populated in start())
        self._token_map: dict = {}

    # ─── Public API ───────────────────────────────────────────────────────────

    def start(self):
        """Connects WebSocket and begins receiving ticks in a background thread."""
        import config
        token_keys = [
            "NIFTY_SPOT", "BANKNIFTY_SPOT", "FINNIFTY_SPOT", "SENSEX_SPOT",
            "NIFTY_FUT", "BANKNIFTY_FUT", "FINNIFTY_FUT", "SENSEX_FUT",
            "CRUDEOIL_FUT", "GOLD_FUT",
        ]
        self._token_map = {
            config.ANGEL_TOKENS[k]["token"]: k
            for k in token_keys
            if k in config.ANGEL_TOKENS and config.ANGEL_TOKENS[k].get("token")
        }
        self._running = True
        self._last_tick_time = datetime.now()
        self._thread = threading.Thread(target=self._connect_loop, daemon=True, name="WebSocketFeed")
        self._thread.start()
        # Start heartbeat watchdog
        self._watchdog_thread = threading.Thread(target=self._watchdog_loop, daemon=True, name="WSWatchdog")
        self._watchdog_thread.start()
        logger.info("WebSocket feed + heartbeat watchdog started.")

    def stop(self):
        """Gracefully stops the WebSocket feed."""
        self._running = False
        if self._ws:
            try:
                self._ws.close_connection()
            except Exception:
                pass
        logger.info("WebSocket feed stopped.")

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    # ─── Internal ─────────────────────────────────────────────────────────────

    def _connect_loop(self):
        """Main loop — reconnects on failure up to MAX_RECONNECT_ATTEMPTS."""
        while self._running and self._reconnect_count <= MAX_RECONNECT_ATTEMPTS:
            try:
                self._establish_connection()
            except Exception as e:
                logger.warning(f"WebSocket connection error: {e}")
                self._fire("on_error", str(e))

            if not self._running:
                break

            self._reconnect_count += 1
            if self._reconnect_count > MAX_RECONNECT_ATTEMPTS:
                logger.error("Max WebSocket reconnect attempts reached. Feed stopped.")
                break

            delay = RECONNECT_DELAY_SECONDS * min(self._reconnect_count, 6)
            logger.info(f"Reconnecting in {delay}s (attempt {self._reconnect_count}/{MAX_RECONNECT_ATTEMPTS})…")
            time.sleep(delay)

    def _watchdog_loop(self):
        """Monitors tick activity and force-reconnects if feed stalls during market hours."""
        logger.info(f"[WATCHDOG] Tick watchdog active (timeout: {HEARTBEAT_TIMEOUT_SECONDS}s).")
        while self._running:
            time.sleep(10)
            if not self._running:
                break

            # Enforce watchdog during either NSE/BSE (09:15-15:30) or MCX (09:00-23:30) active hours
            if not (
                MarketHours.is_market_open(exchange="NSE")
                or MarketHours.is_market_open(exchange="BSE")
                or MarketHours.is_market_open(exchange="MCX")
            ):
                continue

            if self._last_tick_time:
                elapsed = (datetime.now() - self._last_tick_time).total_seconds()
                if elapsed > HEARTBEAT_TIMEOUT_SECONDS:
                    logger.warning(
                        f"[WATCHDOG] Tick feed stale! No tick received for {elapsed:.1f}s. "
                        f"Forcing WebSocket reconnect..."
                    )
                    self._fire("on_error", f"Watchdog timeout: no tick for {elapsed:.1f}s")
                    if self._ws:
                        try:
                            self._ws.close_connection()
                        except Exception:
                            pass
                    self._last_tick_time = datetime.now()

    def _establish_connection(self):
        """Creates SmartWebSocket and sets up callbacks."""
        from SmartApi.smartWebSocketV2 import SmartWebSocketV2
        import config

        client = self._client
        if not client.is_connected():
            logger.error("Angel One client not authenticated. Cannot start WebSocket.")
            return

        class _CompatSmartWebSocketV2(SmartWebSocketV2):
            """Fixes SmartApi==1.5.5 on_close arity mismatch with websocket-client>=1.0."""

            def _on_close(self, wsapp, *args):
                try:
                    self.on_close(wsapp, *args)
                except TypeError:
                    self.on_close(wsapp)

            def _on_error(self, wsapp, error):
                if getattr(self, "DISCONNECT_FLAG", False):
                    return
                super()._on_error(wsapp, error)

        self._ws = _CompatSmartWebSocketV2(
            auth_token=client.jwt_token,
            api_key=client.api_key,
            client_code=client.client_code,
            feed_token=client.feed_token,
            max_retry_attempt=3
        )

        def on_open(wsapp):
            logger.info("WebSocket connected. Subscribing to tokens…")
            self._reconnect_count = 0  # reset on successful connect
            self._fire("on_connect")
            self._subscribe()

        def on_data(wsapp, message):
            self._handle_tick(message)

        def on_error(wsapp, error):
            logger.warning(f"WebSocket error: {error}")
            self._fire("on_error", str(error))

        def on_close(wsapp, close_status_code, close_msg):
            reason = f"code={close_status_code} msg={close_msg}"
            logger.info(f"WebSocket closed: {reason}")
            self._fire("on_disconnect", reason)

        self._ws.on_open    = on_open
        self._ws.on_data    = on_data
        self._ws.on_error   = on_error
        self._ws.on_close   = on_close

        # Blocking call — returns when socket closes
        self._ws.connect()

    def _subscribe(self):
        """Sends subscription request for all configured tokens across NSE, NFO, BSE, BFO, and MCX."""
        import config

        correlation_id = "trading_engine_v2"
        exchange_type_map = {
            "NSE": 1,  # NSE_CM
            "NFO": 2,  # NSE_FO
            "BSE": 3,  # BSE_CM
            "BFO": 4,  # BSE_FO
            "MCX": 5,  # MCX_FO
        }
        grouped: dict = {}
        for info in config.ANGEL_TOKENS.values():
            exch = info.get("exchange", "")
            tok = info.get("token", "")
            ex_type = exchange_type_map.get(exch)
            if ex_type and tok:
                grouped.setdefault(ex_type, []).append(tok)

        token_list = [
            {"exchangeType": ex_type, "tokens": toks}
            for ex_type, toks in grouped.items()
            if toks
        ]
        self._ws.subscribe(correlation_id, MODE_SNAP_QUOTE, token_list)
        logger.info(f"Subscribed to tokens across {len(token_list)} exchanges: {[t for g in token_list for t in g['tokens']]}")

    def _handle_tick(self, message):
        """
        Parses incoming WebSocket tick and routes to the right callback.
        Angel One SNAP_QUOTE tick schema (v2):
          token, last_traded_price, open_price_of_the_day, high_price_of_the_day,
          low_price_of_the_day, close_price, volume_trade_for_the_day,
          open_interest, ...
        Prices are in paise (divide by 100 to get rupees).
        """
        try:
            self._last_tick_time = datetime.now()
            # message may be bytes or dict depending on SDK version
            if isinstance(message, (bytes, bytearray)):
                data = json.loads(message.decode("utf-8"))
            elif isinstance(message, str):
                data = json.loads(message)
            else:
                data = message  # already dict

            token = str(data.get("token", data.get("tk", "")))

            # Normalize prices (paise → rupees) + extract Level-2 DOM Depth (SNAP_QUOTE)
            tick = {
                "token":          token,
                "instrument":     self._token_map.get(token, "UNKNOWN"),
                "timestamp":      datetime.now(),
                "ltp":            data.get("last_traded_price", data.get("lp", 0)) / 100,
                "open":           data.get("open_price_of_the_day",  data.get("op", 0)) / 100,
                "high":           data.get("high_price_of_the_day",  data.get("h",  0)) / 100,
                "low":            data.get("low_price_of_the_day",   data.get("lo", 0)) / 100,
                "close":          data.get("close_price",            data.get("c",  0)) / 100,
                "volume":         int(data.get("volume_trade_for_the_day", data.get("v", 0)) or 0),
                "oi":             int(data.get("open_interest",           data.get("oi", 0)) or 0),
                "avg_price":      data.get("average_trade_price",     data.get("ap", 0)) / 100,
                "best_5_buy":     data.get("best_5_buy_data", []),
                "best_5_sell":    data.get("best_5_sell_data", []),
                "total_buy_qty":  int(data.get("total_buy_quantity", 0) or 0),
                "total_sell_qty": int(data.get("total_sell_quantity", 0) or 0),
                "raw":            data,
            }

            # Route to instrument-specific callbacks
            instrument = self._token_map.get(token, "")
            route_map = {
                "NIFTY_SPOT":     "on_nifty_tick",
                "BANKNIFTY_SPOT": "on_bn_tick",
                "FINNIFTY_SPOT":  "on_finnifty_tick",
                "SENSEX_SPOT":    "on_sensex_tick",
                "NIFTY_FUT":      "on_futures_tick",
                "BANKNIFTY_FUT":  "on_bn_futures_tick",
                "FINNIFTY_FUT":   "on_finnifty_futures_tick",
                "SENSEX_FUT":     "on_sensex_futures_tick",
                "CRUDEOIL_FUT":   "on_crude_tick",
                "GOLD_FUT":       "on_gold_futures_tick",
            }
            event = route_map.get(instrument)
            if event:
                self._fire(event, tick)

            self._fire("on_any_tick", tick)

        except Exception as e:
            logger.debug(f"Tick parse error: {e} | raw={message}")

    def _fire(self, event: str, *args):
        """Safely calls a registered callback by event name."""
        cb = self._callbacks.get(event)
        if cb:
            try:
                cb(*args)
            except Exception as e:
                logger.warning(f"Callback '{event}' raised: {e}")


# ─── Convenience: build callbacks dict for main engine ────────────────────────

def build_callbacks(
    vwap_tracker_nifty,
    vwap_tracker_bn,
    iceberg_detector,
    lead_lag_monitor,
    confluence_engine_cls,
    oi_analyzer_cls,
    notifier,
    logger_obj,
    levels_ref: dict,
    state_ref: dict,
    mtf_filter=None,
    vwap_tracker_crude=None,
    iceberg_detector_crude=None,
    frvp_engine_nifty=None,
    frvp_engine_crude=None,
    mtf_filter_crude=None,
    news_caution_fn=None,
    frvp_engine_bn=None,
    mtf_filter_bn=None,
    iceberg_detector_bn=None,
    tick_recorder=None,
    frvp_engine_fin=None,
    mtf_filter_fin=None,
    iceberg_detector_fin=None,
    vwap_tracker_fin=None,
    frvp_engine_sensex=None,
    mtf_filter_sensex=None,
    iceberg_detector_sensex=None,
    vwap_tracker_sensex=None,
    frvp_engine_gold=None,
    mtf_filter_gold=None,
    iceberg_detector_gold=None,
    vwap_tracker_gold=None,
) -> dict:
    """
    Returns a callbacks dict wired to all engine components.
    Fixes Gap 1 & Live Orderflow Pipeline:
      - Routes NIFTY/BANKNIFTY/FINNIFTY/SENSEX/CRUDEOIL/GOLD Futures incremental volume + L2 DOM + Quote-Rule side to FRVP & Iceberg
      - Runs Level-2 DOM wall/spoof & Tape Speed analysis on every Futures tick
      - Unifies FRVP + Confluence alerts without Spot/Futures duplicate spam
    """
    from confluence_engine import ConfluenceEngine
    from dom_analyzer import DOMOrderBookAnalyzer
    from live_trade_tracker import LiveTradeTracker

    dom_nifty  = DOMOrderBookAnalyzer(symbol="NIFTY_FUT", min_wall_qty=500)
    dom_bn     = DOMOrderBookAnalyzer(symbol="BANKNIFTY_FUT", min_wall_qty=300)
    dom_fin    = DOMOrderBookAnalyzer(symbol="FINNIFTY_FUT", min_wall_qty=200)
    dom_sensex = DOMOrderBookAnalyzer(symbol="SENSEX_FUT", min_wall_qty=200)
    dom_crude  = DOMOrderBookAnalyzer(symbol="CRUDEOIL_FUT", min_wall_qty=100)
    dom_gold   = DOMOrderBookAnalyzer(symbol="GOLD_FUT", min_wall_qty=50)
    trade_tracker = LiveTradeTracker()

    state_ref.setdefault("prev_fut_vol",   0)
    state_ref.setdefault("prev_fut_oi",    0)
    state_ref.setdefault("prev_fut_price", 0.0)
    state_ref.setdefault("prev_bn_vol",    0)
    state_ref.setdefault("prev_bn_oi",     0)
    state_ref.setdefault("prev_bn_price",  0.0)
    state_ref.setdefault("last_whale",     None)
    state_ref.setdefault("last_bn_whale",  None)
    state_ref.setdefault("last_fin_whale", None)
    state_ref.setdefault("last_sensex_whale", None)
    state_ref.setdefault("last_crude_whale", None)
    state_ref.setdefault("last_gold_whale", None)
    state_ref.setdefault("last_ll_state",  {})
    state_ref.setdefault("nifty_ltp",      0.0)
    state_ref.setdefault("bn_ltp",         0.0)
    state_ref.setdefault("fin_ltp",        0.0)
    state_ref.setdefault("sensex_ltp",     0.0)
    state_ref.setdefault("gold_ltp",       0.0)
    state_ref.setdefault("nifty_vwap_state", {})
    state_ref.setdefault("bn_vwap_state",    {})
    state_ref.setdefault("fin_vwap_state",   {})
    state_ref.setdefault("sensex_vwap_state", {})
    state_ref.setdefault("crude_vwap_state", {})
    state_ref.setdefault("gold_vwap_state",  {})
    state_ref.setdefault("crude_ltp",      0.0)
    state_ref.setdefault("prev_crude_vol", 0)
    state_ref.setdefault("crude_tick_count", 0)

    def _dispatch_setup(setup: dict, title: str, timestamp: Optional[datetime] = None):
        notifier.send_alert(title, setup["formatted_message"])
        trade_tracker.register_signal(setup, timestamp=timestamp)
        logger_obj.log_trade(
            symbol=setup["symbol"],
            direction=setup["direction"],
            setup_type=setup.get("grade", setup.get("setup_type", "A+")),
            score=setup["score"],
            entry=setup["entry"],
            sl=setup["stop_loss"],
            t1=setup["target_1"],
            t2=setup["target_2"],
            rr=setup["risk_reward"]
        )

    def on_nifty_tick(tick: dict):
        """Spot Nifty index tick: tracks Lead-Lag divergence against BankNifty."""
        ltp = tick["ltp"]
        if ltp <= 0:
            return
        state_ref["nifty_ltp"] = ltp
        n_vwap = state_ref["nifty_vwap_state"].get("vwap", ltp)

        bn_ltp = state_ref["bn_ltp"]
        if bn_ltp > 0:
            ll_state = lead_lag_monitor.update(
                ltp, n_vwap, bn_ltp, state_ref["bn_vwap_state"].get("vwap", 0)
            )
            state_ref["last_ll_state"] = ll_state
            if ll_state["banknifty_leads"] and ll_state["signal"] in ("BANKNIFTY_LEADING_BULLISH", "BANKNIFTY_LEADING_BEARISH"):
                msg = (
                    f"Signal: {ll_state['signal']}\n"
                    f"BankNifty %Chg: {ll_state['banknifty_pct_chg']}%\n"
                    f"Nifty %Chg: {ll_state['nifty_pct_chg']}%\n"
                    f"Action: {ll_state['action_recommendation']}"
                )
                notifier.send_alert("LIVE LEAD-LAG SIGNAL", msg)

    def on_bn_tick(tick: dict):
        ltp = tick["ltp"]
        if ltp <= 0:
            return
        state_ref["bn_ltp"] = ltp
        b_state = vwap_tracker_bn.update(tick["timestamp"], ltp, 2000)
        state_ref["bn_vwap_state"] = b_state

    def on_finnifty_tick(tick: dict):
        ltp = tick["ltp"]
        if ltp <= 0:
            return
        state_ref["fin_ltp"] = ltp
        if vwap_tracker_fin and not state_ref.get("fin_vwap_state"):
            state_ref["fin_vwap_state"] = vwap_tracker_fin.update(tick["timestamp"], ltp, 1)

    def on_sensex_tick(tick: dict):
        ltp = tick["ltp"]
        if ltp <= 0:
            return
        state_ref["sensex_ltp"] = ltp
        if vwap_tracker_sensex and not state_ref.get("sensex_vwap_state"):
            state_ref["sensex_vwap_state"] = vwap_tracker_sensex.update(tick["timestamp"], ltp, 1)

    def _process_futures_tick(
        tick: dict,
        *,
        symbol: str,
        token_key: str,
        iceberg_sym: str,
        alert_label: str,
        vol_key: str,
        ltp_key: str,
        vwap_key: str,
        whale_key: str,
        dom_analyzer,
        vwap_tracker,
        frvp_engine,
        mtf_filt,
        iceberg_det,
        wall_step: Optional[float] = None,
        extra_oi_key: Optional[str] = None,
        extra_vwap_key: Optional[str] = None,
        extra_vol_key: Optional[str] = None,
        print_every: int = 0,
        print_count_key: str = "",
    ):
        """Shared Futures tick processor for L2 DOM, VWAP, TradeTracker, Iceberg & FRVP."""
        ltp = tick["ltp"]
        vol = tick["volume"]
        oi = tick["oi"]
        exch_vwap = tick["avg_price"]
        if ltp <= 0:
            return

        now = tick["timestamp"]
        prev_vol = state_ref.get(vol_key, 0)
        inc_vol = (vol - prev_vol) if (prev_vol > 0 and vol >= prev_vol) else 0
        state_ref[vol_key] = vol
        state_ref[ltp_key] = ltp
        if extra_vol_key:
            state_ref[extra_vol_key] = vol
        if extra_oi_key:
            state_ref[extra_oi_key] = oi
        if extra_vwap_key:
            state_ref[extra_vwap_key] = exch_vwap

        if vwap_tracker and (inc_vol > 0 or not state_ref.get(vwap_key)):
            state_ref[vwap_key] = vwap_tracker.update(now, ltp, inc_vol if inc_vol > 0 else 1)
        vwap_val = state_ref.get(vwap_key, {}).get("vwap") or (exch_vwap or ltp)

        dom_state = dom_analyzer.analyze(
            timestamp=now,
            ltp=ltp,
            inc_vol=inc_vol,
            best_5_buy=tick.get("best_5_buy"),
            best_5_sell=tick.get("best_5_sell"),
            total_buy_qty=tick.get("total_buy_qty", 0),
            total_sell_qty=tick.get("total_sell_qty", 0),
        )
        side = dom_state["side"]

        if tick_recorder and inc_vol > 0:
            tick_recorder.record(token_key, now, ltp, inc_vol, side, oi=oi, dom_imbalance=dom_state.get("dom_imbalance_ratio", 1.0))

        trade_tracker.on_tick(
            symbol=symbol,
            price=ltp,
            timestamp=now,
            inc_vol=inc_vol,
            side=side,
            notifier=notifier,
        )

        wall_levels = None
        if wall_step and wall_step > 0:
            wall_levels = {
                "call_wall": round(ltp / wall_step) * wall_step + wall_step,
                "put_wall": round(ltp / wall_step) * wall_step - wall_step,
            }

        if inc_vol > 0 and iceberg_det:
            cvd = frvp_engine.footprint_aggregator.cum_delta if frvp_engine else 0.0
            resolved = iceberg_det.on_tick(
                timestamp=now,
                price=ltp,
                incremental_volume=inc_vol,
                side=side,
                cum_delta=cvd,
                symbol=iceberg_sym,
                call_wall=wall_levels["call_wall"] if wall_levels else 0,
                put_wall=wall_levels["put_wall"] if wall_levels else 0,
            )
            for alert in resolved:
                state_ref[whale_key] = alert
                notifier.send_alert(f"{alert_label} WHALE ABSORPTION", alert["formatted_message"])

            sliced_alert = iceberg_det.check_sliced_order(symbol=iceberg_sym)
            if sliced_alert:
                notifier.send_alert(f"{alert_label} SLICED ICEBERG", sliced_alert["formatted_message"])

        mtf_state = mtf_filt.get_bias() if mtf_filt else None
        if frvp_engine:
            sig = frvp_engine.on_tick(
                timestamp=now,
                price=ltp,
                volume=inc_vol,
                side=side,
                whale_alert=state_ref.get(whale_key),
                dom_state=dom_state,
                mtf_state=mtf_state,
                levels=wall_levels,
                sess_vwap=vwap_val,
            )
            if sig:
                _dispatch_setup(sig, f"A+ INSTITUTIONAL LVN SETUP ({alert_label})", timestamp=now)
                state_ref[whale_key] = None

        if print_every > 0 and print_count_key:
            step = state_ref.get(print_count_key, 0) + 1
            state_ref[print_count_key] = step
            if step % print_every == 1:
                print(
                    f"[{now.strftime('%H:%M:%S')}] [{symbol}] LTP: {ltp:.2f} | "
                    f"Vol: {vol:,} | OI: {oi:,} | VWAP: {vwap_val:.2f} | DOM: {dom_state['dom_bias']}",
                    flush=True,
                )
    def on_futures_tick(tick: dict):
        """Nifty Futures tick: Real Volume, Real OI, L2 DOM, Footprint, Iceberg & FRVP."""
        fut_ltp = tick["ltp"]
        fut_vol = tick["volume"]
        fut_oi  = tick["oi"]
        if fut_ltp <= 0:
            return

        now        = tick["timestamp"]
        prev_vol   = state_ref["prev_fut_vol"]
        prev_oi    = state_ref["prev_fut_oi"]
        prev_price = state_ref["prev_fut_price"]

        # Exact incremental traded volume guard
        inc_vol = (fut_vol - prev_vol) if (prev_vol > 0 and fut_vol >= prev_vol) else 0
        state_ref["prev_fut_vol"] = fut_vol

        # Update real Futures VWAP
        if inc_vol > 0 or not state_ref["nifty_vwap_state"]:
            v_add = inc_vol if inc_vol > 0 else 1
            n_state = vwap_tracker_nifty.update(now, fut_ltp, v_add)
            state_ref["nifty_vwap_state"] = n_state
        else:
            n_state = state_ref["nifty_vwap_state"]

        # Analyze Level-2 DOM & Quote-Rule Side
        dom_state = dom_nifty.analyze(
            timestamp=now,
            ltp=fut_ltp,
            inc_vol=inc_vol,
            best_5_buy=tick.get("best_5_buy"),
            best_5_sell=tick.get("best_5_sell"),
            total_buy_qty=tick.get("total_buy_qty", 0),
            total_sell_qty=tick.get("total_sell_qty", 0),
        )
        side = dom_state["side"]

        if tick_recorder and inc_vol > 0:
            tick_recorder.record("NIFTY_FUT", now, fut_ltp, inc_vol, side, oi=fut_oi, dom_imbalance=dom_state.get("dom_imbalance_ratio", 1.0))

        # Track active NIFTY trade (Satyam Sharma Steps 12-13: TP1->CTC & CVD runner exit)
        trade_tracker.on_tick(
            symbol="NIFTY",
            price=fut_ltp,
            timestamp=now,
            inc_vol=inc_vol,
            side=side,
            notifier=notifier,
        )

        # OI build-up classification
        if fut_oi != prev_oi and prev_oi > 0 and prev_price > 0:
            oi_analysis = oi_analyzer_cls.classify_oi_buildup(
                prev_price, fut_ltp, prev_oi, fut_oi, symbol="NSE:NIFTY-I"
            )
            if oi_analysis.get("formatted_message"):
                notifier.send_alert("OI BUILD-UP", oi_analysis["formatted_message"])

        if fut_oi > 0:
            state_ref["prev_fut_oi"] = fut_oi
        state_ref["prev_fut_price"] = fut_ltp

        # Whale / Iceberg + Sliced Order detection (with real Quote-Rule side + real CVD!)
        fut_cvd = frvp_engine_nifty.footprint_aggregator.cum_delta if frvp_engine_nifty else 0.0
        if inc_vol > 0 and levels_ref:
            resolved = iceberg_detector.on_tick(
                timestamp=now, price=fut_ltp,
                incremental_volume=inc_vol, side=side,
                cum_delta=fut_cvd,
                symbol="NSE:NIFTY-I",
                call_wall=levels_ref.get("call_wall", 0),
                put_wall=levels_ref.get("put_wall", 0)
            )
            for alert in resolved:
                state_ref["last_whale"] = alert
                notifier.send_alert("WHALE ORDER ABSORPTION", alert["formatted_message"])

            sliced_alert = iceberg_detector.check_sliced_order(symbol="NSE:NIFTY-I")
            if sliced_alert:
                notifier.send_alert("SLICED ICEBERG ORDER", sliced_alert["formatted_message"])

        # FRVP & LVN Orderflow Evaluation (Continuous background data + Execution at LVN/VA)
        mtf_state = mtf_filter.get_bias() if mtf_filter else None
        lvn_signal = None
        lvn_state = None
        if frvp_engine_nifty:
            lvn_signal = frvp_engine_nifty.on_tick(
                timestamp=now,
                price=fut_ltp,
                volume=inc_vol,
                side=side,
                whale_alert=state_ref.get("last_whale"),
                dom_state=dom_state,
                mtf_state=mtf_state,
                levels=levels_ref,
                sess_vwap=n_state.get("vwap"),
            )
            if lvn_signal:
                _dispatch_setup(lvn_signal, "A+ INSTITUTIONAL LVN SETUP (NIFTY FUT)", timestamp=now)
                state_ref["last_whale"] = None

            engaged = frvp_engine_nifty.engaged_lvn
            if engaged:
                lvn_state = {
                    "is_at_lvn": True,
                    "lvn_center": engaged.center_price,
                    "poc": frvp_engine_nifty.profile.poc if frvp_engine_nifty.profile else fut_ltp,
                    "direction": lvn_signal.get("direction") if lvn_signal else ("LONG" if engaged.role == "SUPPORT" else "SHORT"),
                    "setup_type": lvn_signal.get("setup_type", "LVN_ENGAGED") if lvn_signal else engaged.role,
                    "orderflow_confirmed": bool(lvn_signal),
                    "confirmations": lvn_signal.get("confirmations", []) if lvn_signal else [],
                    "stop_loss": lvn_signal.get("stop_loss") if lvn_signal else None,
                    "target_1": lvn_signal.get("target_1") if lvn_signal else None,
                    "target_2": lvn_signal.get("target_2") if lvn_signal else None,
                    "checklist": lvn_signal.get("checklist") if lvn_signal else None,
                }

        # Unified Macro Confluence Evaluation (strictly gated by LVN + Orderflow when FRVP is active)
        if not lvn_signal and levels_ref and inc_vol > 0:
            news_caution = news_caution_fn(now) if news_caution_fn else False
            confluence = ConfluenceEngine.evaluate_setup(
                current_price=fut_ltp, symbol="NIFTY",
                vwap_state=n_state, levels=levels_ref,
                whale_alert=state_ref.get("last_whale"),
                lead_lag_state=state_ref.get("last_ll_state", {}),
                timestamp=now,
                mtf_state=mtf_state,
                is_simulated=False,
                lvn_state=lvn_state,
                dom_state=dom_state,
                news_caution=news_caution,
                require_lvn=bool(frvp_engine_nifty),
            )
            if confluence and confluence["score"] >= ConfluenceEngine.MIN_A_PLUS_SCORE:
                _dispatch_setup(confluence, "A+ INSTITUTIONAL SETUP (NIFTY)", timestamp=now)
                state_ref["last_whale"] = None

    def on_crude_tick(tick: dict):
        _process_futures_tick(
            tick,
            symbol="CRUDEOIL",
            token_key="CRUDEOIL_FUT",
            iceberg_sym="MCX:CRUDEOIL",
            alert_label="CRUDE OIL",
            vol_key="prev_crude_vol",
            ltp_key="crude_ltp",
            vwap_key="crude_vwap_state",
            whale_key="last_crude_whale",
            dom_analyzer=dom_crude,
            vwap_tracker=vwap_tracker_crude,
            frvp_engine=frvp_engine_crude,
            mtf_filt=mtf_filter_crude,
            iceberg_det=iceberg_detector_crude,
            wall_step=50.0,
            extra_vol_key="crude_vol",
            extra_oi_key="crude_oi",
            extra_vwap_key="crude_vwap",
            print_every=5,
            print_count_key="crude_tick_count",
        )

    def on_bn_futures_tick(tick: dict):
        _process_futures_tick(
            tick,
            symbol="BANKNIFTY",
            token_key="BANKNIFTY_FUT",
            iceberg_sym="NSE:BANKNIFTY-I",
            alert_label="BANKNIFTY FUT",
            vol_key="prev_bn_vol",
            ltp_key="bn_ltp",
            vwap_key="bn_vwap_state",
            whale_key="last_bn_whale",
            dom_analyzer=dom_bn,
            vwap_tracker=vwap_tracker_bn,
            frvp_engine=frvp_engine_bn,
            mtf_filt=mtf_filter_bn,
            iceberg_det=iceberg_detector_bn,
        )

    def on_finnifty_futures_tick(tick: dict):
        _process_futures_tick(
            tick,
            symbol="FINNIFTY",
            token_key="FINNIFTY_FUT",
            iceberg_sym="NSE:FINNIFTY-I",
            alert_label="FINNIFTY FUT",
            vol_key="prev_fin_vol",
            ltp_key="fin_ltp",
            vwap_key="fin_vwap_state",
            whale_key="last_fin_whale",
            dom_analyzer=dom_fin,
            vwap_tracker=vwap_tracker_fin,
            frvp_engine=frvp_engine_fin,
            mtf_filt=mtf_filter_fin,
            iceberg_det=iceberg_detector_fin,
        )

    def on_sensex_futures_tick(tick: dict):
        _process_futures_tick(
            tick,
            symbol="SENSEX",
            token_key="SENSEX_FUT",
            iceberg_sym="BSE:SENSEX-I",
            alert_label="SENSEX FUT",
            vol_key="prev_sensex_vol",
            ltp_key="sensex_ltp",
            vwap_key="sensex_vwap_state",
            whale_key="last_sensex_whale",
            dom_analyzer=dom_sensex,
            vwap_tracker=vwap_tracker_sensex,
            frvp_engine=frvp_engine_sensex,
            mtf_filt=mtf_filter_sensex,
            iceberg_det=iceberg_detector_sensex,
        )

    def on_gold_futures_tick(tick: dict):
        _process_futures_tick(
            tick,
            symbol="GOLD",
            token_key="GOLD_FUT",
            iceberg_sym="MCX:GOLDM",
            alert_label="GOLDM",
            vol_key="prev_gold_vol",
            ltp_key="gold_ltp",
            vwap_key="gold_vwap_state",
            whale_key="last_gold_whale",
            dom_analyzer=dom_gold,
            vwap_tracker=vwap_tracker_gold,
            frvp_engine=frvp_engine_gold,
            mtf_filt=mtf_filter_gold,
            iceberg_det=iceberg_detector_gold,
            print_every=10,
            print_count_key="gold_tick_count",
        )

    def on_connect():
        logger.info("[WS] Connected to Angel One real-time feed.")
        notifier.send_alert("SYSTEM", "✅ WebSocket connected — real-time L2 DOM + FRVP feed active.")

    def on_disconnect(reason: str):
        logger.warning(f"[WS] Disconnected: {reason}")

    def on_error(err: str):
        logger.warning(f"[WS] Error: {err}")

    return {
        "on_nifty_tick":            on_nifty_tick,
        "on_bn_tick":               on_bn_tick,
        "on_finnifty_tick":         on_finnifty_tick,
        "on_sensex_tick":           on_sensex_tick,
        "on_futures_tick":          on_futures_tick,
        "on_bn_futures_tick":       on_bn_futures_tick,
        "on_finnifty_futures_tick": on_finnifty_futures_tick,
        "on_sensex_futures_tick":   on_sensex_futures_tick,
        "on_crude_tick":            on_crude_tick,
        "on_gold_futures_tick":     on_gold_futures_tick,
        "on_connect":               on_connect,
        "on_disconnect":            on_disconnect,
        "on_error":                 on_error,
    }
