"""
frvp_lvn_engine.py
──────────────────
Institutional Fixed Range Volume Profile (FRVP) & Low Volume Node (LVN)
Orderflow Trading Engine.

Based on the Institutional Orderflow Playbook SOP (Satyam Sharma):
- Core Law: Context precedes Orderflow. Volume Profile provides location context;
  Footprint provides execution timing. Orderflow without location is purely noise.
- Strict Waiting Rule: Footprint, Delta, and Tape reading are strictly turned OFF/ignored
  until price physically approaches and taps a validated Low Volume Node (LVN).
- Calibration: FRVP anchored from Previous Trading Day session start to Current Day 09:21 AM.
  Timeframe: 3-Minute candles. Block size: 2.5 pts (Nifty), 2.0 pts (Crude Oil).
- Execution Triggers on LVN Tap:
    1. Absorption at Node (High aggressive volume absorbed by passive limits).
    2. Delta Divergence / Delta Confirmation (+ve delta on long, -ve delta on short).
    3. Diagonal Imbalance (>= 300% cross bid/ask ratio away from node).
    4. Finished Auction (Zero print at extreme confirming exhaustion).
- Risk Management:
    - Stop Loss: Strictly 1–2 ticks beyond the outer boundary of the LVN zone.
    - Take Profit 1 (TP1): Point of Control (POC) of anchor range.
    - Take Profit 2 (TP2): Opposing High Volume Node (HVN) or Value Area boundary (VAH/VAL).
"""

import math
import logging
from datetime import datetime, time, timedelta
from typing import List, Dict, Tuple, Optional, Any
from dataclasses import dataclass, field

logger = logging.getLogger("FRVPLVNEngine")


@dataclass
class LVNZone:
    """Represents a validated Low Volume Node price zone."""
    center_price: float
    price_low: float
    price_high: float
    volume: float
    relative_depth: float       # Ratio of LVN volume to adjacent HVN peak (e.g. 0.30 = 70% volume drop)
    upper_hvn: float            # Upper adjacent High Volume Node
    lower_hvn: float            # Lower adjacent High Volume Node
    role: str = "SUPPORT"       # "SUPPORT" (tested from above) or "RESISTANCE" (tested from below)
    tested_count: int = 0
    last_tested_at: Optional[datetime] = None
    is_broken: bool = False     # Invalidation: price accepted beyond node for >2 candles
    consecutive_candles_inside: int = 0

    def contains_or_near(self, price: float, tolerance: float = 3.0) -> bool:
        """Checks if a price is within the LVN zone bounds or within tolerance."""
        return (self.price_low - tolerance) <= price <= (self.price_high + tolerance)


@dataclass
class VolumeProfileResult:
    """Complete summary of a calculated Fixed Range Volume Profile."""
    symbol: str
    bin_size: float
    anchor_start: datetime
    anchor_end: datetime
    total_volume: float
    poc: float                  # Point of Control (maximum volume price bin)
    poc_volume: float
    vah: float                  # Value Area High (70% volume upper bound)
    val: float                  # Value Area Low (70% volume lower bound)
    profile_shape: str          # "B-Shape", "P-Shape", "b-Shape", "D-Shape"
    hvns: List[float]           # High Volume Nodes
    lvns: List[LVNZone]         # Identified Low Volume Node zones
    price_bins: Dict[float, float] = field(default_factory=dict)  # price -> volume


@dataclass
class FootprintBar:
    """Micro-structural 3-minute footprint bar with bid/ask distribution."""
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    delta: float                # ask_volume - bid_volume
    cumulative_delta: float
    candle_poc: float
    finished_auction_high: bool # 0 print on extreme bid/left
    finished_auction_low: bool  # 0 print on extreme ask/right
    buy_imbalances: List[Tuple[float, float, float]] = field(default_factory=list)   # (price, ask_vol, bid_vol_diag)
    sell_imbalances: List[Tuple[float, float, float]] = field(default_factory=list)  # (price, bid_vol, ask_vol_diag)
    stacked_buy_imbalance: bool = False  # >= 3 contiguous price levels with >= 300% buy imbalance
    stacked_sell_imbalance: bool = False # >= 3 contiguous price levels with >= 300% sell imbalance
    stacked_buy_levels: List[float] = field(default_factory=list)
    stacked_sell_levels: List[float] = field(default_factory=list)
    levels: Dict[float, Dict[str, float]] = field(default_factory=dict)             # price -> {bid, ask, delta}


class FixedRangeVolumeProfile:
    """
    Fixed Range Volume Profile (FRVP) calculator.
    Discretizes 3-min OHLCV candles into price bins and identifies
    POC, VAH, VAL, HVNs, and LVNs per institutional SOP.
    """

    @staticmethod
    def calculate(
        candles: List[List[Any]],
        bin_size: float = 2.5,
        symbol: str = "NIFTY",
        anchor_start: Optional[datetime] = None,
        anchor_end: Optional[datetime] = None
    ) -> VolumeProfileResult:
        """
        Calculates FRVP from candle array: [[timestamp, open, high, low, close, volume], ...].
        """
        if not candles:
            raise ValueError("No candles provided for Volume Profile calculation.")

        price_bins: Dict[float, float] = {}
        total_vol = 0.0

        # Binning candles
        for c in candles:
            # c format: [timestamp, open, high, low, close, volume]
            o, h, l, cl, v = float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])
            if v <= 0 or h < l:
                continue

            total_vol += v
            # Discretize candle range [l, h] into bins
            min_bin = math.floor(l / bin_size) * bin_size
            max_bin = math.ceil(h / bin_size) * bin_size

            # Number of bins covered by candle
            num_bins = max(1, int(round((max_bin - min_bin) / bin_size)) + 1)
            vol_per_bin = v / num_bins

            # Triangular weighting centered around typical price
            typ_price = (o + h + l + cl) / 4.0
            weights = []
            curr_p = min_bin
            while curr_p <= max_bin + 1e-5:
                dist = abs(curr_p - typ_price)
                # Linear decay weight
                span = max(bin_size, (h - l))
                w = max(0.2, 1.0 - (dist / (span + 1e-5)))
                weights.append(w)
                curr_p = round(curr_p + bin_size, 2)

            w_sum = sum(weights) if sum(weights) > 0 else 1.0
            curr_p = min_bin
            for w in weights:
                p_level = round(curr_p, 2)
                allocated = vol_per_bin * (w / (w_sum / len(weights)))
                price_bins[p_level] = price_bins.get(p_level, 0.0) + allocated
                curr_p = round(curr_p + bin_size, 2)

        if not price_bins:
            raise ValueError("Failed to populate volume profile bins.")

        sorted_prices = sorted(price_bins.keys())
        
        # 1. Identify Point of Control (POC)
        poc = max(sorted_prices, key=lambda p: price_bins[p])
        poc_vol = price_bins[poc]

        # 2. Value Area Calculation (70% total volume around POC)
        target_va_vol = 0.70 * total_vol
        va_vol = poc_vol
        poc_idx = sorted_prices.index(poc)
        up_idx = poc_idx + 1
        down_idx = poc_idx - 1

        while va_vol < target_va_vol and (up_idx < len(sorted_prices) or down_idx >= 0):
            up_vol = price_bins[sorted_prices[up_idx]] if up_idx < len(sorted_prices) else -1.0
            down_vol = price_bins[sorted_prices[down_idx]] if down_idx >= 0 else -1.0

            if up_vol >= down_vol and up_vol >= 0:
                va_vol += up_vol
                up_idx += 1
            elif down_vol >= 0:
                va_vol += down_vol
                down_idx -= 1
            else:
                break

        val = sorted_prices[max(0, down_idx + 1)]
        vah = sorted_prices[min(len(sorted_prices) - 1, up_idx - 1)]

        # 3. Detect HVNs and LVNs
        hvns, lvns = FixedRangeVolumeProfile._detect_nodes(
            sorted_prices, price_bins, poc, poc_vol, bin_size
        )

        # 4. Classify Profile Shape (B, P, b, D)
        profile_shape = FixedRangeVolumeProfile._classify_shape(
            sorted_prices, price_bins, poc, vah, val, hvns, lvns
        )

        t_start = anchor_start or datetime.now()
        t_end = anchor_end or datetime.now()

        return VolumeProfileResult(
            symbol=symbol,
            bin_size=bin_size,
            anchor_start=t_start,
            anchor_end=t_end,
            total_volume=total_vol,
            poc=poc,
            poc_volume=poc_vol,
            vah=vah,
            val=val,
            profile_shape=profile_shape,
            hvns=hvns,
            lvns=lvns,
            price_bins=price_bins
        )

    @staticmethod
    def _detect_nodes(
        sorted_prices: List[float],
        price_bins: Dict[float, float],
        poc: float,
        poc_vol: float,
        bin_size: float
    ) -> Tuple[List[float], List[LVNZone]]:
        """
        Identifies High Volume Nodes (HVNs - local volume peaks) and
        Low Volume Nodes (LVNs - troughs/indentations between peaks).
        """
        n = len(sorted_prices)
        if n < 5:
            return [poc], []

        vols = [price_bins[p] for p in sorted_prices]

        # Smooth volumes slightly with 3-bin moving average to filter single-tick noise
        smoothed_vols = []
        for i in range(n):
            window = vols[max(0, i - 1): min(n, i + 2)]
            smoothed_vols.append(sum(window) / len(window))

        # Find local peaks (HVNs)
        hvn_indices = []
        for i in range(1, n - 1):
            if smoothed_vols[i] >= smoothed_vols[i - 1] and smoothed_vols[i] >= smoothed_vols[i + 1]:
                # Prominence check: Peak volume must be at least 35% of POC volume
                if smoothed_vols[i] >= (0.35 * poc_vol):
                    hvn_indices.append(i)

        # Ensure POC is in HVN list
        poc_idx = sorted_prices.index(poc)
        if poc_idx not in hvn_indices:
            hvn_indices.append(poc_idx)
        hvn_indices.sort()

        hvns = [sorted_prices[i] for i in hvn_indices]

        # Find LVNs (troughs between successive HVNs)
        lvns: List[LVNZone] = []
        for k in range(len(hvn_indices) - 1):
            idx1 = hvn_indices[k]
            idx2 = hvn_indices[k + 1]

            if idx2 - idx1 < 2:
                continue

            # Find the minimum volume bin in this interval
            trough_idx = min(range(idx1 + 1, idx2), key=lambda i: smoothed_vols[i])
            trough_vol = smoothed_vols[trough_idx]
            peak_avg = (smoothed_vols[idx1] + smoothed_vols[idx2]) / 2.0

            # SOP Rule: LVN is a clear structural depression (<= 45% of surrounding peak volume)
            rel_depth = trough_vol / (peak_avg + 1e-5)
            if rel_depth <= 0.45:
                center_p = sorted_prices[trough_idx]
                zone_low = round(center_p - (bin_size * 1.0), 2)
                zone_high = round(center_p + (bin_size * 1.0), 2)

                lvns.append(LVNZone(
                    center_price=center_p,
                    price_low=zone_low,
                    price_high=zone_high,
                    volume=trough_vol,
                    relative_depth=round(rel_depth, 3),
                    upper_hvn=sorted_prices[idx2],
                    lower_hvn=sorted_prices[idx1]
                ))

        # Check edge LVNs (low-volume shelves just beyond VAH and VAL)
        # 1. Lower edge shelf (below VAL)
        val_idx = min(range(n), key=lambda i: abs(sorted_prices[i] - sorted_prices[poc_idx]))
        for i in range(1, min(hvn_indices[0] if hvn_indices else 1, n - 1)):
            if smoothed_vols[i] <= 0.30 * poc_vol and smoothed_vols[i] < smoothed_vols[i + 1]:
                p = sorted_prices[i]
                if not any(z.contains_or_near(p) for z in lvns):
                    lvns.append(LVNZone(
                        center_price=p,
                        price_low=round(p - bin_size, 2),
                        price_high=round(p + bin_size, 2),
                        volume=smoothed_vols[i],
                        relative_depth=0.30,
                        upper_hvn=sorted_prices[hvn_indices[0]] if hvn_indices else poc,
                        lower_hvn=sorted_prices[0]
                    ))
                break

        return hvns, lvns

    @staticmethod
    def _classify_shape(
        sorted_prices: List[float],
        price_bins: Dict[float, float],
        poc: float,
        vah: float,
        val: float,
        hvns: List[float],
        lvns: List[LVNZone]
    ) -> str:
        """
        Classifies profile shape per Auction Market Theory SOP:
          - B-Shape: Double distribution (Two prominent peaks separated by deep LVN).
          - P-Shape: Bullish distribution (Volume concentrated at top, thin stem at bottom).
          - b-Shape: Bearish distribution (Volume concentrated at bottom, thin stem at top).
          - D-Shape: Symmetrical bell curve (Range-bound balance market).
        """
        p_min = sorted_prices[0]
        p_max = sorted_prices[-1]
        p_range = p_max - p_min
        if p_range <= 0:
            return "D-Shape"

        poc_rel_pos = (poc - p_min) / p_range

        # Double distribution (B-Shape): at least 2 distinct HVNs and an LVN between them
        if len(hvns) >= 2 and len(lvns) >= 1:
            # Check if one HVN is in upper half and one in lower half
            lower_hvns = [h for h in hvns if (h - p_min) / p_range < 0.45]
            upper_hvns = [h for h in hvns if (h - p_min) / p_range > 0.55]
            if lower_hvns and upper_hvns:
                return "B-Shape (Double Distribution)"

        if poc_rel_pos >= 0.65:
            return "P-Shape (Bullish Accumulation / Short-Covering)"
        elif poc_rel_pos <= 0.35:
            return "b-Shape (Bearish Distribution / Long-Liquidation)"
        else:
            return "D-Shape (Balanced Range Market)"


class FootprintBarAggregator:
    """
    Builds micro-structural 3-minute Footprint bars from live or simulated ticks.
    Calculates Bid x Ask volume per price level, Delta, Candle POC,
    Diagonal Imbalances (>= 300%), and Finished/Unfinished Auctions.
    """

    def __init__(self, bar_duration_seconds: int = 180, bin_size: float = 2.5):
        self.bar_duration = bar_duration_seconds
        self.bin_size = bin_size
        self.current_bar: Optional[FootprintBar] = None
        self.bar_start_time: Optional[datetime] = None
        self.completed_bars: List[FootprintBar] = []
        self.cum_delta: float = 0.0

    def on_tick(self, timestamp: datetime, price: float, volume: int, side: str = "BUY") -> Optional[FootprintBar]:
        """
        Processes a tick. Returns a completed FootprintBar when a 3-min window closes.
        """
        completed = None

        if self.bar_start_time is None:
            self.bar_start_time = timestamp
            self._start_new_bar(timestamp, price)

        # Check if 3-minute candle duration expired
        elif (timestamp - self.bar_start_time).total_seconds() >= self.bar_duration:
            self._finalize_current_bar()
            completed = self.current_bar
            self.completed_bars.append(completed)
            # Retain only last 50 completed bars
            if len(self.completed_bars) > 50:
                self.completed_bars.pop(0)

            self.bar_start_time = timestamp
            self._start_new_bar(timestamp, price)

        # Update current bar
        bar = self.current_bar
        bar.high = max(bar.high, price)
        bar.low = min(bar.low, price)
        bar.close = price
        bar.volume += volume

        # Quantize price to bin
        b_price = round(round(price / self.bin_size) * self.bin_size, 2)
        if b_price not in bar.levels:
            bar.levels[b_price] = {"bid": 0.0, "ask": 0.0, "delta": 0.0}

        # Side classification: Market Buy hits Ask; Market Sell hits Bid
        if side.upper() == "BUY":
            bar.levels[b_price]["ask"] += volume
            bar.delta += volume
            self.cum_delta += volume
        else:
            bar.levels[b_price]["bid"] += volume
            bar.delta -= volume
            self.cum_delta -= volume

        bar.levels[b_price]["delta"] = bar.levels[b_price]["ask"] - bar.levels[b_price]["bid"]
        bar.cumulative_delta = self.cum_delta

        return completed

    def _start_new_bar(self, timestamp: datetime, price: float):
        b_price = round(round(price / self.bin_size) * self.bin_size, 2)
        self.current_bar = FootprintBar(
            timestamp=timestamp,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=0,
            delta=0.0,
            cumulative_delta=self.cum_delta,
            candle_poc=b_price,
            finished_auction_high=False,
            finished_auction_low=False,
            buy_imbalances=[],
            sell_imbalances=[],
            levels={b_price: {"bid": 0.0, "ask": 0.0, "delta": 0.0}}
        )

    def _finalize_current_bar(self):
        bar = self.current_bar
        if not bar or not bar.levels:
            return

        sorted_levels = sorted(bar.levels.keys())

        # Candle POC
        bar.candle_poc = max(sorted_levels, key=lambda p: bar.levels[p]["bid"] + bar.levels[p]["ask"])

        # Check Finished Auction at Extremes
        # Low extreme: Zero on right side (ask) = Finished Auction on Buy Side
        lowest_lvl = sorted_levels[0]
        if bar.levels[lowest_lvl]["ask"] == 0 and bar.levels[lowest_lvl]["bid"] > 0:
            bar.finished_auction_low = True

        # High extreme: Zero on left side (bid) = Finished Auction on Sell Side
        highest_lvl = sorted_levels[-1]
        if bar.levels[highest_lvl]["bid"] == 0 and bar.levels[highest_lvl]["ask"] > 0:
            bar.finished_auction_high = True

        # Diagonal Imbalance Detection (>= 300% ratio diagonally: Ask at P vs Bid at P-bin)
        imbalance_ratio = 3.0
        for i in range(len(sorted_levels) - 1):
            lower_p = sorted_levels[i]
            upper_p = sorted_levels[i + 1]

            bid_lower = bar.levels[lower_p]["bid"]
            ask_upper = bar.levels[upper_p]["ask"]

            # Diagonal Buy Imbalance: Ask[P+1] >= 3.0 * Bid[P]
            if bid_lower > 0 and (ask_upper / bid_lower) >= imbalance_ratio and ask_upper >= 15:
                bar.buy_imbalances.append((upper_p, ask_upper, bid_lower))
            elif bid_lower == 0 and ask_upper >= 15:
                bar.buy_imbalances.append((upper_p, ask_upper, 0.0))

            # Diagonal Sell Imbalance: Bid[lower] >= 3.0 * Ask[upper]
            if ask_upper > 0 and (bid_lower / ask_upper) >= imbalance_ratio and bid_lower >= 15:
                bar.sell_imbalances.append((lower_p, bid_lower, ask_upper))
            elif ask_upper == 0 and bid_lower >= 15:
                bar.sell_imbalances.append((lower_p, bid_lower, 0.0))

        # Stacked Imbalance Detection (>= 3 contiguous price levels with imbalance)
        # As established in Module 4 Orderflow: Stacked imbalances reveal institutional initiative
        buy_imb_levels = sorted([imb[0] for imb in bar.buy_imbalances])
        curr_streak = []
        for p in buy_imb_levels:
            if not curr_streak or abs(p - curr_streak[-1] - self.bin_size) < 1e-4:
                curr_streak.append(p)
            else:
                if len(curr_streak) >= 3:
                    bar.stacked_buy_imbalance = True
                    bar.stacked_buy_levels = list(curr_streak)
                    break
                curr_streak = [p]
        if len(curr_streak) >= 3:
            bar.stacked_buy_imbalance = True
            bar.stacked_buy_levels = list(curr_streak)

        sell_imb_levels = sorted([imb[0] for imb in bar.sell_imbalances])
        curr_streak = []
        for p in sell_imb_levels:
            if not curr_streak or abs(p - curr_streak[-1] - self.bin_size) < 1e-4:
                curr_streak.append(p)
            else:
                if len(curr_streak) >= 3:
                    bar.stacked_sell_imbalance = True
                    bar.stacked_sell_levels = list(curr_streak)
                    break
                curr_streak = [p]
        if len(curr_streak) >= 3:
            bar.stacked_sell_imbalance = True
            bar.stacked_sell_levels = list(curr_streak)


class FRVPLVNEngine:
    """
    Main Orchestrator for Fixed Range Volume Profile (FRVP) and Low Volume Node (LVN)
    Rejection Strategy adhering to Satyam Sharma's Institutional Orderflow Playbook SOP.

    Execution Flow:
    1. Calibrate Profile from Previous Day Session Start to Current Day 09:21 AM.
    2. Identify and mark high-conviction LVNs.
    3. Strict Waiting Rule: Outside LVNs, Orderflow evaluation is QUIET/STANDBY.
    4. On LVN Tap: Price touches marked LVN. Engine activates footprint micro-structure checks:
         - Absorption
         - Delta Divergence / Delta Confirmation
         - Buying / Selling Imbalance (>= 300%)
         - Finished Auction
    5. Trigger Rejection Trade:
         - Stop Loss: Strictly 1–2 ticks beyond the outer boundary of the LVN zone.
         - TP1: POC of anchor profile.
         - TP2: Opposing HVN or Value Area boundary.
    """

    def __init__(self, symbol: str = "NIFTY", bin_size: float = 2.5):
        self.symbol = symbol
        self.bin_size = bin_size
        self.profile: Optional[VolumeProfileResult] = None
        self.active_lvns: List[LVNZone] = []
        self.footprint_aggregator = FootprintBarAggregator(bar_duration_seconds=180, bin_size=bin_size)
        self.current_state = "STANDBY"     # "STANDBY", "WAITING_FOR_LVN", "LVN_ENGAGED"
        self.engaged_lvn: Optional[LVNZone] = None
        self.recent_bars: List[FootprintBar] = []
        self._last_signal_time: Optional[datetime] = None
        self.cooldown_minutes = 5

    def calibrate_profile(
        self,
        candles: List[List[Any]],
        anchor_start: Optional[datetime] = None,
        anchor_end: Optional[datetime] = None
    ) -> VolumeProfileResult:
        """
        Calibrates the FRVP using historical 3-minute candles up to 09:21 AM.
        """
        self.profile = FixedRangeVolumeProfile.calculate(
            candles=candles,
            bin_size=self.bin_size,
            symbol=self.symbol,
            anchor_start=anchor_start,
            anchor_end=anchor_end
        )
        self.active_lvns = list(self.profile.lvns)
        self.current_state = "WAITING_FOR_LVN"

        logger.info(
            f"[FRVP CALIBRATED] {self.symbol} | POC: {self.profile.poc:.2f} | "
            f"VAH: {self.profile.vah:.2f} | VAL: {self.profile.val:.2f} | "
            f"Shape: {self.profile.profile_shape} | LVNs Count: {len(self.active_lvns)}"
        )
        for idx, lvn in enumerate(self.active_lvns):
            logger.info(
                f"  • LVN #{idx+1}: {lvn.center_price:.2f} "
                f"(Zone: {lvn.price_low:.2f} - {lvn.price_high:.2f}, Depth: {lvn.relative_depth*100:.1f}%)"
            )

        return self.profile

    def get_engaged_lvn(self, price: float, tolerance: float = 3.0) -> Optional[LVNZone]:
        """
        Checks if current price is inside or within tolerance of any marked LVN.
        """
        for lvn in self.active_lvns:
            if lvn.contains_or_near(price, tolerance=tolerance):
                return lvn
        return None

    def check_cvd_expansion(self, direction: str) -> Tuple[bool, str]:
        """
        Module 4 Video 1: Cumulative Delta (CVD) trend continuation.
        E.g. CVD continuously expanding: +455 -> +490 -> +550 -> +800 -> +900.
        Signals institutional aggression and high conviction to hold runner towards TP2.
        """
        if len(self.recent_bars) < 2:
            return False, ""

        deltas = [b.cumulative_delta for b in self.recent_bars[-3:]]
        if len(deltas) >= 3:
            if direction == "LONG" and deltas[2] > deltas[1] > deltas[0]:
                return True, f"CVD Expanding Bullish ({deltas[0]:,.0f} ➔ {deltas[1]:,.0f} ➔ {deltas[2]:,.0f})"
            elif direction == "SHORT" and deltas[2] < deltas[1] < deltas[0]:
                return True, f"CVD Expanding Bearish ({deltas[0]:,.0f} ➔ {deltas[1]:,.0f} ➔ {deltas[2]:,.0f})"
        elif len(deltas) == 2:
            if direction == "LONG" and deltas[1] > deltas[0]:
                return True, f"CVD Expanding Bullish ({deltas[0]:,.0f} ➔ {deltas[1]:,.0f})"
            elif direction == "SHORT" and deltas[1] < deltas[0]:
                return True, f"CVD Expanding Bearish ({deltas[0]:,.0f} ➔ {deltas[1]:,.0f})"
        return False, ""

    def on_tick(
        self,
        timestamp: datetime,
        price: float,
        volume: int,
        side: str = "BUY",
        whale_alert: Optional[dict] = None
    ) -> Optional[dict]:
        """
        Primary event handler called on each incoming tick.
        Strictly enforces SOP: Evaluates orderflow ONLY when price is at an LVN.
        """
        completed_bar = self.footprint_aggregator.on_tick(timestamp, price, volume, side)
        if completed_bar:
            self.recent_bars.append(completed_bar)
            if len(self.recent_bars) > 20:
                self.recent_bars.pop(0)

            # Course Rule: Dynamic LVN Invalidation & Role Flip
            # If price accepts inside/beyond an LVN for >2 consecutive bars, mark as broken & flip role
            for l_node in self.active_lvns:
                if l_node.is_broken:
                    continue
                if l_node.role == "SUPPORT":
                    if completed_bar.close < l_node.price_low:
                        l_node.consecutive_candles_inside += 1
                    else:
                        l_node.consecutive_candles_inside = 0
                elif l_node.role == "RESISTANCE":
                    if completed_bar.close > l_node.price_high:
                        l_node.consecutive_candles_inside += 1
                    else:
                        l_node.consecutive_candles_inside = 0

                if l_node.consecutive_candles_inside >= 2:
                    l_node.is_broken = True
                    old_role = l_node.role
                    l_node.role = "RESISTANCE" if old_role == "SUPPORT" else "SUPPORT"
                    logger.warning(
                        f"[LVN INVALIDATION & FLIP] LVN {l_node.center_price:.2f} broken after 2 consecutive closes beyond. "
                        f"Flipped from {old_role} to {l_node.role}."
                    )

        # ─── Strict SOP Rule 1: Location-First (Strict Waiting Rule) ───────────
        # Check if price physically touches a marked LVN zone
        lvn = self.get_engaged_lvn(price, tolerance=self.bin_size * 1.2)

        if not lvn:
            # Outside LVN: Suppress orderflow evaluation (Discipline rule)
            self.current_state = "WAITING_FOR_LVN"
            self.engaged_lvn = None
            return None

        # Price is at LVN!
        self.current_state = "LVN_ENGAGED"
        self.engaged_lvn = lvn
        lvn.tested_count += 1
        lvn.last_tested_at = timestamp

        # Cooldown check between signals
        if self._last_signal_time and (timestamp - self._last_signal_time).total_seconds() < (self.cooldown_minutes * 60):
            return None

        # ─── Strict SOP Rule 2: Orderflow Micro-Structure Confirmation ─────────
        curr_bar = self.footprint_aggregator.current_bar
        prev_bar = self.recent_bars[-1] if self.recent_bars else None

        signal = self._evaluate_lvn_rejection(
            timestamp=timestamp,
            price=price,
            lvn=lvn,
            curr_bar=curr_bar,
            prev_bar=prev_bar,
            whale_alert=whale_alert
        )

        if signal:
            self._last_signal_time = timestamp

        return signal

    def _evaluate_lvn_rejection(
        self,
        timestamp: datetime,
        price: float,
        lvn: LVNZone,
        curr_bar: Optional[FootprintBar],
        prev_bar: Optional[FootprintBar],
        whale_alert: Optional[dict]
    ) -> Optional[dict]:
        """
        Evaluates the 4 Micro-structural phenomena at the LVN tap:
          1. Absorption at Node
          2. Delta Divergence / Delta Confirmation
          3. Diagonal Buying/Selling Imbalance (>= 300%)
          4. Finished Auction Signal
        """
        if not self.profile:
            return None

        # Determine directional intent:
        # Is price testing LVN as Support (bounce UP towards POC) or Resistance (rejection DOWN towards POC)?
        poc = self.profile.poc
        
        # If node role is set, respect it; otherwise establish from POC orientation
        if lvn.role == "RESISTANCE" or (not lvn.is_broken and lvn.center_price > poc):
            direction = "SHORT"
            rejection_side = "RESISTANCE_REJECTION"
        else:
            direction = "LONG"
            rejection_side = "SUPPORT_BOUNCE"

        confirmations = []
        score = 0

        # ── 1. Absorption at Node ─────────────────────────────────────────────
        absorption_confirmed = False
        if whale_alert:
            res = whale_alert.get("result", "")
            bias = whale_alert.get("bias", "")
            if "ABSORBED" in res or bias == "REVERSAL_LIKELY":
                absorption_confirmed = True
                confirmations.append(f"Whale Volume Absorbed at LVN ({whale_alert.get('volume', 0):,} contracts)")
                score += 30

        # Check if candle volume is elevated with price holding at the LVN
        if not absorption_confirmed and curr_bar and curr_bar.volume >= 5000:
            if direction == "LONG" and curr_bar.close >= lvn.price_low:
                absorption_confirmed = True
                confirmations.append(f"Passive Absorption of Sellers at LVN Floor (Vol: {curr_bar.volume:,})")
                score += 25
            elif direction == "SHORT" and curr_bar.close <= lvn.price_high:
                absorption_confirmed = True
                confirmations.append(f"Passive Absorption of Buyers at LVN Ceiling (Vol: {curr_bar.volume:,})")
                score += 25

        # ── 2. Delta Confirmation & Divergence ────────────────────────────────
        delta_confirmed = False
        if curr_bar:
            # Positive Delta for Long bounce; Negative Delta for Short rejection
            if direction == "LONG" and curr_bar.delta > 0:
                delta_confirmed = True
                confirmations.append(f"Bullish Delta Confirmation (Delta: +{curr_bar.delta:,.0f})")
                score += 25
            elif direction == "SHORT" and curr_bar.delta < 0:
                delta_confirmed = True
                confirmations.append(f"Bearish Delta Confirmation (Delta: {curr_bar.delta:,.0f})")
                score += 25

            # Delta Divergence: price made extreme at LVN but delta contrasted
            if prev_bar and not delta_confirmed:
                if direction == "LONG" and curr_bar.low <= prev_bar.low and curr_bar.delta > prev_bar.delta:
                    delta_confirmed = True
                    confirmations.append(f"Bullish Delta Divergence (Price Lower Low, Delta Higher: {curr_bar.delta:,.0f} vs {prev_bar.delta:,.0f})")
                    score += 30
                elif direction == "SHORT" and curr_bar.high >= prev_bar.high and curr_bar.delta < prev_bar.delta:
                    delta_confirmed = True
                    confirmations.append(f"Bearish Delta Divergence (Price Higher High, Delta Lower: {curr_bar.delta:,.0f} vs {prev_bar.delta:,.0f})")
                    score += 30

        # ── 3. Diagonal & Stacked Imbalance (>= 300% ratio) ───────────────────
        # Module 4 Video 1: Stacked diagonal imbalances (>= 3 adjacent levels) show massive institutional initiative
        imbalance_confirmed = False
        if curr_bar:
            # Stacked Imbalance Check
            if direction == "LONG" and (curr_bar.stacked_buy_imbalance or (prev_bar and prev_bar.stacked_buy_imbalance)):
                imbalance_confirmed = True
                lvls = curr_bar.stacked_buy_levels or (prev_bar.stacked_buy_levels if prev_bar else [])
                lvls_str = ", ".join(f"{p:.2f}" for p in lvls) if lvls else "3+ levels"
                confirmations.append(f"Stacked Buy Imbalance (>=3 contiguous levels: {lvls_str}) — Institutional Initiative")
                score += 30
            elif direction == "SHORT" and (curr_bar.stacked_sell_imbalance or (prev_bar and prev_bar.stacked_sell_imbalance)):
                imbalance_confirmed = True
                lvls = curr_bar.stacked_sell_levels or (prev_bar.stacked_sell_levels if prev_bar else [])
                lvls_str = ", ".join(f"{p:.2f}" for p in lvls) if lvls else "3+ levels"
                confirmations.append(f"Stacked Sell Imbalance (>=3 contiguous levels: {lvls_str}) — Institutional Hammering")
                score += 30
            elif direction == "LONG" and curr_bar.buy_imbalances:
                imbalance_confirmed = True
                top_imb = curr_bar.buy_imbalances[-1]
                confirmations.append(f"Diagonal Buying Imbalance >= 300% at {top_imb[0]:.2f} (Aggressive buyers stepping in)")
                score += 25
            elif direction == "SHORT" and curr_bar.sell_imbalances:
                imbalance_confirmed = True
                top_imb = curr_bar.sell_imbalances[-1]
                confirmations.append(f"Diagonal Selling Imbalance >= 300% at {top_imb[0]:.2f} (Aggressive sellers hammering down)")
                score += 25

        # ── 4. Value Area Sweep & Reclaim ─────────────────────────────────────
        # Module 2 Video 3: Liquidity sweep outside Value Area into LVN followed by immediate reclaim
        va_sweep_confirmed = False
        if curr_bar and self.profile:
            if direction == "LONG" and curr_bar.low <= self.profile.val and curr_bar.close >= self.profile.val:
                va_sweep_confirmed = True
                confirmations.append(f"VAL Liquidity Sweep & Reclaim (Wicked to {curr_bar.low:.2f}, closed back above VAL {self.profile.val:.2f})")
                score += 25
            elif direction == "SHORT" and curr_bar.high >= self.profile.vah and curr_bar.close <= self.profile.vah:
                va_sweep_confirmed = True
                confirmations.append(f"VAH Liquidity Sweep & Rejection (Spiked to {curr_bar.high:.2f}, closed back below VAH {self.profile.vah:.2f})")
                score += 25

        # ── 5. Cumulative Delta (CVD) Trend Continuation ──────────────────────
        # Module 4 Video 1: Trend continuation when CVD expands steadily in trade direction
        cvd_expanding, cvd_msg = self.check_cvd_expansion(direction)
        if cvd_expanding:
            confirmations.append(f"Cumulative Delta Expansion: {cvd_msg} — Institutional Trend Holding")
            score += 20

        # ── 6. Finished Auction Signal ────────────────────────────────────────
        finished_auction_confirmed = False
        if curr_bar:
            if direction == "LONG" and curr_bar.finished_auction_low:
                finished_auction_confirmed = True
                confirmations.append("Finished Auction on Low (Zero print on extreme ask - Seller exhaustion)")
                score += 20
            elif direction == "SHORT" and curr_bar.finished_auction_high:
                finished_auction_confirmed = True
                confirmations.append("Finished Auction on High (Zero print on extreme bid - Buyer exhaustion)")
                score += 20

        # Playbook Threshold: Requires at least 2 strong orderflow confirmations (Score >= 50)
        if score < 50 or len(confirmations) < 2:
            return None

        # ── 5. Risk Management & Target Calculation ───────────────────────────
        # SOP Rule: Stop Loss sits strictly 1-2 ticks beyond the outer boundary of LVN zone
        tick_offset = self.bin_size * 2.0  # e.g., 5.0 pts for Nifty, 4.0 pts for Crude
        if direction == "LONG":
            sl_price = round(lvn.price_low - tick_offset, 2)
            risk = max(1.0, round(price - sl_price, 2))
            tp1 = round(poc, 2)
            tp2 = round(lvn.upper_hvn if lvn.upper_hvn > poc else self.profile.vah, 2)
        else:
            sl_price = round(lvn.price_high + tick_offset, 2)
            risk = max(1.0, round(sl_price - price, 2))
            tp1 = round(poc, 2)
            tp2 = round(lvn.lower_hvn if lvn.lower_hvn < poc else self.profile.val, 2)

        reward_tp1 = abs(tp1 - price)
        rr_tp1 = f"1 : {reward_tp1 / risk:.1f}"
        reward_tp2 = abs(tp2 - price)
        rr_tp2 = f"1 : {reward_tp2 / risk:.1f}"

        grade = "A+ INSTITUTIONAL LVN REJECTION SETUP"
        icon = "🎯"

        formatted_msg = (
            f"{icon} {grade} (Orderflow Score: {score}/100)\n"
            f"Asset         : {self.symbol}\n"
            f"Trigger       : LVN Physical Tap & Rejection ({rejection_side})\n"
            f"LVN Zone      : {lvn.price_low:.2f} – {lvn.price_high:.2f} (Center: {lvn.center_price:.2f})\n"
            f"Profile Shape : {self.profile.profile_shape}\n"
            f"Direction     : {'CALL / LONG (Bounce towards POC)' if direction == 'LONG' else 'PUT / SHORT (Rejection towards POC)'}\n"
            f"Entry Price   : {price:.2f}\n"
            f"Stop-Loss     : {sl_price:.2f} (Strictly 1–2 ticks beyond LVN outer edge | Risk: {risk:.1f} pts)\n"
            f"Target 1 (POC): {tp1:.2f} (R:R {rr_tp1}) [Primary Price Magnet]\n"
            f"Target 2 (HVN): {tp2:.2f} (R:R {rr_tp2}) [Value Area Boundary / Macro Node]\n\n"
            f"🔬 Verified Orderflow Confirmations (At LVN Tap):\n" +
            "\n".join([f"  ✅ {c}" for c in confirmations]) +
            (f"\n\n📈 Institutional Trailing SOP: CVD expanding with trend. Move Stop-Loss to Breakeven at TP1 and trail runner to TP2 ({tp2:.2f})." if cvd_expanding else "") +
            f"\n\n⚠️ Invalidation Rule: If price accepts inside LVN for >2 candles without rejecting, structural thesis is invalidated."
        )

        return {
            "symbol": self.symbol,
            "direction": direction,
            "grade": grade,
            "score": score,
            "entry": price,
            "stop_loss": sl_price,
            "target_1": tp1,
            "target_2": tp2,
            "risk": risk,
            "reward_tp1": reward_tp1,
            "risk_reward": rr_tp1,
            "risk_reward_tp2": rr_tp2,
            "cvd_expansion": cvd_expanding,
            "lvn_zone": {
                "center": lvn.center_price,
                "low": lvn.price_low,
                "high": lvn.price_high,
                "depth_pct": round(lvn.relative_depth * 100, 1)
            },
            "poc": poc,
            "profile_shape": self.profile.profile_shape,
            "confirmations": confirmations,
            "formatted_message": formatted_msg
        }

    def format_calibration_report(self) -> str:
        """Generates the Telegram morning pre-market report of identified LVN levels."""
        if not self.profile:
            return "No profile calibrated."

        p = self.profile
        lines = [
            f"📊 [INSTITUTIONAL VOLUME PROFILE BENCHMARK - {self.symbol}]",
            f"Calibration: Prev Day Start → Current Day 09:21 AM (3-Min Candles)",
            f"Profile Shape : {p.profile_shape}",
            f"Point of Control (POC): {p.poc:.2f} (Magnet Level)",
            f"Value Area High (VAH) : {p.vah:.2f}",
            f"Value Area Low (VAL)  : {p.val:.2f}",
            f"Total Range Volume   : {p.total_volume:,.0f} contracts\n",
            f"📍 Key High-Conviction Low Volume Nodes (LVN Execution Targets):"
        ]

        if not self.active_lvns:
            lines.append("  • No distinct deep LVNs found within anchor range.")
        else:
            for idx, lvn in enumerate(self.active_lvns):
                lines.append(
                    f"  {idx+1}. LVN Zone: {lvn.price_low:.2f} – {lvn.price_high:.2f} "
                    f"(Center: {lvn.center_price:.2f} | Volume Drop: {(1.0 - lvn.relative_depth)*100:.0f}%)"
                )

        lines.extend([
            "\n🔒 Strict Operating Rule Active:",
            "  • Naked price chart monitored passively.",
            "  • Orderflow (Footprint & Delta) evaluation is strictly STANDBY until price reaches an LVN line.",
            "  • Waiting for price to physically tap one of the above marked zones."
        ])

        return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Helper Functions for SmartAPI Integration & Synthetic Simulation
# ─────────────────────────────────────────────────────────────────────────────

def fetch_and_calibrate_smartapi(
    smart_api,
    symbol: str = "NIFTY",
    exchange: str = "NSE",
    token: str = "99926000",
    bin_size: float = 2.5
) -> FRVPLVNEngine:
    """
    Fetches 3-minute candles from Angel One SmartAPI and calibrates the FRVP engine.
    Anchors: Previous trading day 09:15 AM to Current Day 09:21 AM (or latest completed candle).
    """
    engine = FRVPLVNEngine(symbol=symbol, bin_size=bin_size)
    now = datetime.now()

    # Determine previous trading day
    days_back = 3 if now.weekday() == 0 else 1  # If Monday, look back to Friday
    prev_trading_day = now - timedelta(days=days_back)
    start_time = prev_trading_day.replace(hour=9, minute=15, second=0, microsecond=0)

    # End time: 09:21 AM today if past 09:21, else current time
    cutoff_today = now.replace(hour=9, minute=21, second=0, microsecond=0)
    end_time = cutoff_today if now >= cutoff_today else now

    params = {
        "exchange": exchange,
        "symboltoken": token,
        "interval": "THREE_MINUTE",
        "fromdate": start_time.strftime("%Y-%m-%d %H:%M"),
        "todate": end_time.strftime("%Y-%m-%d %H:%M")
    }

    try:
        resp = smart_api.getCandleData(params) if smart_api else None
        if resp and resp.get("status") is True and len(resp.get("data", [])) >= 10:
            candles = resp.get("data", [])
            engine.calibrate_profile(candles, anchor_start=start_time, anchor_end=end_time)
            logger.info(f"Successfully calibrated FRVP for {symbol} using {len(candles)} SmartAPI candles.")
            return engine
        else:
            logger.warning(f"SmartAPI candle fetch empty or failed for {symbol}. Falling back to default calibration.")
    except Exception as e:
        logger.warning(f"SmartAPI getCandleData error for {symbol}: {e}")

    # Fallback to default structural profile
    return create_default_calibrated_engine(symbol=symbol, bin_size=bin_size)


def create_default_calibrated_engine(
    symbol: str = "NIFTY",
    current_price: float = 24950.0,
    bin_size: float = 2.5
) -> FRVPLVNEngine:
    """
    Creates a pre-calibrated FRVP engine with realistic structural nodes
    anchored around current_price (Used for simulation or API offline fallback).
    """
    engine = FRVPLVNEngine(symbol=symbol, bin_size=bin_size)
    now = datetime.now()
    base_t = now - timedelta(days=1)

    # Construct synthetic candles forming a dual-distribution B-Shape:
    # Lower HVN: current_price - 40
    # LVN Trough: current_price - 15 (e.g. 24,935)
    # Upper HVN / POC: current_price + 15 (e.g. 24,965)
    candles = []
    p_center = round(current_price / bin_size) * bin_size

    # 1. Lower HVN cluster
    for i in range(12):
        t = base_t + timedelta(minutes=3 * i)
        candles.append([t.isoformat(), p_center - 45, p_center - 30, p_center - 50, p_center - 35, 20000])

    # 2. LVN Valley (Sharp transition, thin volume)
    for i in range(12, 15):
        t = base_t + timedelta(minutes=3 * i)
        candles.append([t.isoformat(), p_center - 25, p_center - 10, p_center - 28, p_center - 12, 2500])

    # 3. Upper HVN / POC cluster
    for i in range(15, 35):
        t = base_t + timedelta(minutes=3 * i)
        candles.append([t.isoformat(), p_center + 5, p_center + 30, p_center, p_center + 20, 32000])

    engine.calibrate_profile(candles, anchor_start=base_t, anchor_end=now)
    return engine
