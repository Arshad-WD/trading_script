"""
dom_analyzer.py
───────────────
Level-2 Depth of Market (DOM) & Time-and-Sales (Tape Speed) Analyzer.
Implements Module 6 Video 1 & Master Guide Page 2 SOP:
  - Quote-Rule aggressive side classification (LTP vs Best Bid / Best Ask)
  - Best-5 Bid/Ask liquidity imbalance tracking (passive Buyers vs Sellers waiting rooms)
  - Large resting Limit Wall / Layering detection
  - Spoofing heuristic (large wall vanishing rapidly without trade absorption)
  - Tape Speed acceleration vs deceleration around LVN zones
"""

from collections import deque
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple


class DOMOrderBookAnalyzer:
    """
    Processes Angel One SNAP_QUOTE Level-2 depth snapshots and ticks.
    Provides real-time institutional DOM & Tape context without external paid feeds.
    """

    def __init__(self, symbol: str, wall_multiplier: float = 2.8, min_wall_qty: int = 150):
        self.symbol = symbol
        self.wall_multiplier = wall_multiplier
        self.min_wall_qty = min_wall_qty

        self._tick_times: deque = deque(maxlen=200)
        self._tick_vols: deque = deque(maxlen=200)
        self._prev_bid_walls: Dict[float, Tuple[int, datetime]] = {}
        self._prev_ask_walls: Dict[float, Tuple[int, datetime]] = {}
        self._spoof_events: deque = deque(maxlen=20)
        self._last_ltp: float = 0.0

    @staticmethod
    def _extract_levels(raw_levels: list, ltp: float = 0.0) -> List[Dict[str, float]]:
        """Normalizes Angel One (paise) or Binance/USD (native float) depth levels."""
        cleaned = []
        if not isinstance(raw_levels, list):
            return cleaned
        for lvl in raw_levels:
            if not isinstance(lvl, dict):
                continue
            price = float(lvl.get("price", 0) or 0)
            # SmartWebSocket v2 streams NSE/MCX depth prices in paise (~100x LTP)
            if ltp > 0 and price > ltp * 10.0:
                price = price / 100.0
            elif ltp <= 0 and price > 500000:
                price = price / 100.0
            qty = float(lvl.get("quantity", lvl.get("qty", 0)) or 0)
            orders = int(lvl.get("no_of_orders", lvl.get("orders", 0)) or 0)
            if price > 0 and qty > 0:
                cleaned.append({"price": round(price, 2), "qty": qty, "orders": orders})
        return cleaned

    def classify_side(self, ltp: float, best_bid: float = 0.0, best_ask: float = 0.0) -> str:
        """
        Uses Quote Rule first (Market Buy hits Ask; Market Sell hits Bid),
        falling back to Tick Rule when spread/depth is unavailable or mid-spread.
        """
        if best_bid > 0 and best_ask > best_bid:
            if ltp >= best_ask:
                self._last_ltp = ltp
                return "BUY"
            if ltp <= best_bid:
                self._last_ltp = ltp
                return "SELL"

        side = "BUY" if (self._last_ltp <= 0 or ltp >= self._last_ltp) else "SELL"
        self._last_ltp = ltp
        return side

    def analyze(
        self,
        timestamp: datetime,
        ltp: float,
        inc_vol: int = 0,
        best_5_buy: Optional[list] = None,
        best_5_sell: Optional[list] = None,
        total_buy_qty: int = 0,
        total_sell_qty: int = 0,
    ) -> dict:
        """Processes a tick + depth snapshot and returns normalized DOM & Tape metrics."""
        self._tick_times.append(timestamp)
        self._tick_vols.append(max(0, inc_vol))

        bids = self._extract_levels(best_5_buy or [], ltp=ltp)
        asks = self._extract_levels(best_5_sell or [], ltp=ltp)

        best_bid = bids[0]["price"] if bids else 0.0
        best_ask = asks[0]["price"] if asks else 0.0
        spread = round(best_ask - best_bid, 2) if (best_bid > 0 and best_ask > best_bid) else 0.0

        side = self.classify_side(ltp, best_bid, best_ask)

        # Top-5 visible liquidity
        top5_bid_qty = sum(b["qty"] for b in bids)
        top5_ask_qty = sum(a["qty"] for a in asks)

        eff_tbq = total_buy_qty if total_buy_qty > 0 else top5_bid_qty
        eff_tsq = total_sell_qty if total_sell_qty > 0 else top5_ask_qty

        dom_imbalance_ratio = 1.0
        if eff_tsq > 0 and eff_tbq > 0:
            dom_imbalance_ratio = round(eff_tbq / eff_tsq, 2)

        dom_bias = "NEUTRAL"
        if dom_imbalance_ratio >= 1.75:
            dom_bias = "BID_HEAVY"
        elif eff_tbq > 0 and eff_tsq > 0 and (eff_tsq / eff_tbq) >= 1.75:
            dom_bias = "ASK_HEAVY"

        # Layering / Large passive wall detection (Module 6 SOP)
        bid_wall = None
        ask_wall = None
        all_qtys = [x["qty"] for x in bids + asks]
        avg_lvl_qty = (sum(all_qtys) / len(all_qtys)) if all_qtys else 0.0

        if avg_lvl_qty > 0:
            threshold = max(self.min_wall_qty, avg_lvl_qty * self.wall_multiplier)
            heavy_bids = [b for b in bids if b["qty"] >= threshold]
            heavy_asks = [a for a in asks if a["qty"] >= threshold]
            if heavy_bids:
                bid_wall = max(heavy_bids, key=lambda x: x["qty"])
            if heavy_asks:
                ask_wall = max(heavy_asks, key=lambda x: x["qty"])

        # Spoofing check: wall disappeared quickly without LTP reaching that level
        spoof_detected = self._check_spoofing(timestamp, ltp, bids, asks)

        # Tape Speed (ticks/sec over last 5s vs 30s baseline)
        recent_5s = sum(1 for t in self._tick_times if (timestamp - t).total_seconds() <= 5.0)
        recent_30s = sum(1 for t in self._tick_times if (timestamp - t).total_seconds() <= 30.0)
        tps_5s = recent_5s / 5.0
        tps_baseline = max(0.2, recent_30s / 30.0)
        tape_ratio = round(tps_5s / tps_baseline, 2)

        if tape_ratio >= 1.8:
            tape_regime = "ACCELERATING"
        elif tape_ratio <= 0.6 and recent_30s >= 6:
            tape_regime = "DECELERATING"
        else:
            tape_regime = "NORMAL"

        return {
            "symbol": self.symbol,
            "side": side,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": spread,
            "top5_bid_qty": top5_bid_qty,
            "top5_ask_qty": top5_ask_qty,
            "total_buy_qty": eff_tbq,
            "total_sell_qty": eff_tsq,
            "dom_imbalance_ratio": dom_imbalance_ratio,
            "dom_bias": dom_bias,
            "bid_wall": bid_wall,
            "ask_wall": ask_wall,
            "spoof_alert": spoof_detected,
            "tape_speed_tps": round(tps_5s, 2),
            "tape_regime": tape_regime,
        }

    def _check_spoofing(
        self,
        timestamp: datetime,
        ltp: float,
        bids: List[Dict[str, float]],
        asks: List[Dict[str, float]],
    ) -> Optional[str]:
        """Flags large resting walls that vanish before price trades into them."""
        spoof_msg = None
        curr_bid_map = {b["price"]: b["qty"] for b in bids}
        curr_ask_map = {a["price"]: a["qty"] for a in asks}

        # Check previous ask walls pulled away before LTP touched them
        for price, (qty, seen_at) in list(self._prev_ask_walls.items()):
            age = (timestamp - seen_at).total_seconds()
            if age <= 8.0 and price not in curr_ask_map and ltp < price - 0.5:
                spoof_msg = f"ASK_SPOOF_PULLED ({qty:,} lots vanished @ {price:.2f})"
                self._spoof_events.append((timestamp, spoof_msg))
                self._prev_ask_walls.pop(price, None)
            elif age > 10.0:
                self._prev_ask_walls.pop(price, None)

        for price, (qty, seen_at) in list(self._prev_bid_walls.items()):
            age = (timestamp - seen_at).total_seconds()
            if age <= 8.0 and price not in curr_bid_map and ltp > price + 0.5:
                spoof_msg = f"BID_SPOOF_PULLED ({qty:,} lots vanished @ {price:.2f})"
                self._spoof_events.append((timestamp, spoof_msg))
                self._prev_bid_walls.pop(price, None)
            elif age > 10.0:
                self._prev_bid_walls.pop(price, None)

        # Record current large walls
        all_qtys = [x["qty"] for x in bids + asks]
        avg_qty = (sum(all_qtys) / len(all_qtys)) if all_qtys else 0.0
        wall_cutoff = max(self.min_wall_qty, avg_qty * self.wall_multiplier)

        for b in bids:
            if b["qty"] >= wall_cutoff:
                self._prev_bid_walls[b["price"]] = (b["qty"], timestamp)
        for a in asks:
            if a["qty"] >= wall_cutoff:
                self._prev_ask_walls[a["price"]] = (a["qty"], timestamp)

        return spoof_msg
