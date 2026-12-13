"""
btc_client.py
─────────────
Zero-cost, zero-API-key Market Data & L2 Orderflow client for BTCUSDT
via Binance public market data CDN (data-api.binance.vision / api.binance.com).

Provides:
  - Historical OHLCV + REAL Taker Buy / Sell Delta (exact aggressive buyer vs seller flow!)
  - Real-time L2 Order Book (DOM depth) & Aggregate Trades stream
  - Master Guide anchors:
      1. 4-Hour Macro (2 months = 60 days rolling profile)
      2. Daily Intraday (Previous 03:30 AM -> Current 03:30 AM IST anchor)
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Optional, Any
import requests

logger = logging.getLogger("BTCClient")

IST = timezone(timedelta(hours=5, minutes=30))

BINANCE_REST_BASES = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
]


def fetch_btc_klines(
    interval: str = "4h",
    days: int = 180,
    symbol: str = "BTCUSDT",
) -> List[dict]:
    """
    Fetches historical klines from Binance public CDN with full pagination.
    Returns list of dicts with exact exchange Delta (`ask_vol - bid_vol`).
    """
    end_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)

    interval_minutes = {
        "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
        "1h": 60, "2h": 120, "4h": 240, "6h": 360, "12h": 720, "1d": 1440,
    }
    bar_mins = interval_minutes.get(interval, 15)
    max_pages = max(15, int((days * 1440) / (bar_mins * 1000)) + 3)

    all_rows = []
    cur_start = start_ms

    for _ in range(max_pages):  # dynamic pagination across multi-month/year horizons
        if cur_start >= end_ms:
            break
        batch = None
        for base in BINANCE_REST_BASES:
            try:
                resp = requests.get(
                    f"{base}/api/v3/klines",
                    params={
                        "symbol": symbol,
                        "interval": interval,
                        "startTime": cur_start,
                        "endTime": end_ms,
                        "limit": 1000,
                    },
                    timeout=10,
                )
                if resp.status_code == 200:
                    batch = resp.json()
                    break
            except Exception as e:
                logger.debug(f"BTC REST failed on {base}: {e}")
                continue

        if not batch:
            break

        for row in batch:
            open_ms = int(row[0])
            dt_ist = datetime.fromtimestamp(open_ms / 1000.0, tz=IST).replace(tzinfo=None)
            o = float(row[1])
            h = float(row[2])
            l = float(row[3])
            cl = float(row[4])
            vol = float(row[5])
            taker_buy = float(row[9])
            taker_sell = max(0.0, vol - taker_buy)
            delta = taker_buy - taker_sell

            all_rows.append({
                "dt": dt_ist,
                "open": o,
                "high": h,
                "low": l,
                "close": cl,
                "volume": vol,
                "ask_vol": taker_buy,
                "bid_vol": taker_sell,
                "delta": delta,
                "raw": [dt_ist.isoformat(), o, h, l, cl, max(1.0, vol)],
            })

        last_open = int(batch[-1][0])
        if last_open <= cur_start or len(batch) < 1000:
            break
        cur_start = last_open + 1

    # Deduplicate & sort chronologically
    dedup = {r["dt"]: r for r in all_rows}
    return [dedup[k] for k in sorted(dedup.keys())]


def fetch_btc_l2_snapshot(symbol: str = "BTCUSDT", limit: int = 10) -> dict:
    """Fetches current LTP + L2 Order Book (DOM) snapshot cleanly."""
    ltp = 0.0
    bids = []
    asks = []
    for base in BINANCE_REST_BASES:
        try:
            r_book = requests.get(
                f"{base}/api/v3/depth",
                params={"symbol": symbol, "limit": limit},
                timeout=6,
            )
            r_price = requests.get(
                f"{base}/api/v3/ticker/price",
                params={"symbol": symbol},
                timeout=6,
            )
            if r_book.status_code == 200 and r_price.status_code == 200:
                depth = r_book.json()
                ltp = float(r_price.json().get("price", 0) or 0)
                bids = [{"price": float(p), "qty": float(q)} for p, q in depth.get("bids", [])]
                asks = [{"price": float(p), "qty": float(q)} for p, q in depth.get("asks", [])]
                break
        except Exception:
            continue

    return {
        "symbol": symbol,
        "timestamp": datetime.now(IST).replace(tzinfo=None),
        "ltp": ltp,
        "best_5_buy": bids[:5],
        "best_5_sell": asks[:5],
        "total_buy_qty": int(sum(b["qty"] for b in bids) * 1000),
        "total_sell_qty": int(sum(a["qty"] for a in asks) * 1000),
    }


class BTCWebSocketFeed:
    """
    Lightweight live BTCUSDT real-time WebSocket stream (aggTrade + depth5)
    for 24/7 crypto orderflow monitoring without API keys.
    """

    def __init__(self, on_trade_cb, symbol: str = "btcusdt"):
        self.on_trade_cb = on_trade_cb
        self.symbol = symbol.lower()
        self._running = False
        self._ws = None
        self._thread: Optional[threading.Thread] = None
        self._latest_depth: dict = {"bids": [], "asks": []}

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="BTCWebSocket")
        self._thread.start()

    def stop(self):
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def _run_loop(self):
        import websocket
        url = f"wss://stream.binance.com:9443/stream?streams={self.symbol}@aggTrade/{self.symbol}@depth5@100ms"
        while self._running:
            try:
                def on_message(ws, msg):
                    payload = json.loads(msg)
                    stream = payload.get("stream", "")
                    data = payload.get("data", {})
                    if "depth5" in stream:
                        self._latest_depth = {
                            "bids": [{"price": float(p), "qty": float(q)} for p, q in data.get("bids", [])],
                            "asks": [{"price": float(p), "qty": float(q)} for p, q in data.get("asks", [])],
                        }
                    elif "aggTrade" in stream:
                        price = float(data.get("p", 0))
                        qty = float(data.get("q", 0))
                        # Binance `m` == True means buyer is Market Maker -> Aggressive SELLER!
                        side = "SELL" if data.get("m") else "BUY"
                        bids = self._latest_depth["bids"]
                        asks = self._latest_depth["asks"]
                        self.on_trade_cb({
                            "symbol": self.symbol.upper(),
                            "timestamp": datetime.now(IST).replace(tzinfo=None),
                            "ltp": price,
                            "volume": qty,
                            "side": side,
                            "best_5_buy": bids,
                            "best_5_sell": asks,
                            "total_buy_qty": int(sum(b["qty"] for b in bids) * 1000),
                            "total_sell_qty": int(sum(a["qty"] for a in asks) * 1000),
                        })

                def on_error(ws, err):
                    logger.warning(f"BTC WebSocket error: {err}")

                self._ws = websocket.WebSocketApp(url, on_message=on_message, on_error=on_error)
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as e:
                logger.warning(f"BTC WebSocket reconnect: {e}")
            if self._running:
                time.sleep(3)
