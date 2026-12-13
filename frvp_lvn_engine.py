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

# ─── TradingView-Aligned Point Scale & Row Size Specs (Indicator by soumen999) ───
INDEX_POINT_SCALES: Dict[str, Dict[str, float]] = {
    "NIFTY": {
        "point_scale": 1.0,
        "row_size": 2.0,
        "profile_bin": 12.5,
        "footprint_bin": 2.5,
        "min_imb_vol": 15.0,
    },
    "BANKNIFTY": {
        "point_scale": 2.5,
        "row_size": 5.0,
        "profile_bin": 25.0,
        "footprint_bin": 5.0,
        "min_imb_vol": 25.0,
    },
    "FINNIFTY": {
        "point_scale": 1.0,
        "row_size": 2.0,
        "profile_bin": 12.5,
        "footprint_bin": 2.5,
        "min_imb_vol": 1.0,
    },
    "SENSEX": {
        "point_scale": 3.25,
        "row_size": 6.5,
        "profile_bin": 32.5,
        "footprint_bin": 6.5,
        "min_imb_vol": 2.0,
    },
    "CRUDEOIL": {
        "point_scale": 2.0,
        "row_size": 2.0,
        "profile_bin": 4.0,
        "footprint_bin": 2.0,
        "min_imb_vol": 5.0,
    },
    "GOLDM": {
        "point_scale": 20.0,
        "row_size": 60.0,
        "profile_bin": 250.0,
        "footprint_bin": 60.0,
        "min_imb_vol": 10.0,
    },
    "GOLD": {
        "point_scale": 20.0,
        "row_size": 60.0,
        "profile_bin": 250.0,
        "footprint_bin": 60.0,
        "min_imb_vol": 10.0,
    },
    "BTC": {
        "point_scale": 12.0,
        "row_size": 25.0,
        "profile_bin": 150.0,
        "footprint_bin": 25.0,
        "min_imb_vol": 0.5,
    },
    "ETH": {
        "point_scale": 0.6,
        "row_size": 1.5,
        "profile_bin": 6.0,
        "footprint_bin": 1.5,
        "min_imb_vol": 5.0,
    },
}

def get_index_specs(symbol: str) -> Dict[str, float]:
    """
    Returns TradingView point scale, row size, profile bin, and footprint bin defaults.
    Matches longest key first so BANKNIFTY/FINNIFTY do not collide with NIFTY.
    """
    sym_upper = symbol.upper()
    for k in sorted(INDEX_POINT_SCALES.keys(), key=len, reverse=True):
        if k in sym_upper:
            return INDEX_POINT_SCALES[k]
    return INDEX_POINT_SCALES["NIFTY"]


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
    volume: float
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
        anchor_end: Optional[datetime] = None,
        max_lvns: int = 3,
        va_pct: float = 0.70
    ) -> VolumeProfileResult:
        """
        Calculates FRVP from candle array: [[timestamp, open, high, low, close, volume], ...].
        Aligns with TradingView 'Daily LVN Drawing for Indian markets' (soumen999):
          - max_lvns = 3 (identifies and plots top 3 most prominent structural LVNs)
          - va_pct = 0.70 (70% Value Area Volume)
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
        target_va_vol = va_pct * total_vol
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

        # 3. Detect HVNs and LVNs (Prioritizing top max_lvns)
        hvns, lvns = FixedRangeVolumeProfile._detect_nodes(
            sorted_prices, price_bins, poc, poc_vol, bin_size, max_lvns=max_lvns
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
        bin_size: float,
        max_lvns: int = 3
    ) -> Tuple[List[float], List[LVNZone]]:
        """
        Identifies High Volume Nodes (HVNs - local volume peaks) and
        Low Volume Nodes (LVNs - troughs/indentations between peaks).
        Prioritizes the top `max_lvns` most prominent LVNs per TradingView standard.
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
        valley_lvns: List[LVNZone] = []
        for k in range(len(hvn_indices) - 1):
            idx1 = hvn_indices[k]
            idx2 = hvn_indices[k + 1]

            if idx2 - idx1 < 2:
                continue

            # Find the minimum volume bin in this interval
            trough_idx = min(range(idx1 + 1, idx2), key=lambda i: smoothed_vols[i])
            trough_vol = smoothed_vols[trough_idx]
            peak_avg = (smoothed_vols[idx1] + smoothed_vols[idx2]) / 2.0

            # SOP Rule: LVN is a clear structural depression (<= 50% of surrounding peak volume)
            rel_depth = trough_vol / (peak_avg + 1e-5)
            if rel_depth <= 0.50:
                center_p = sorted_prices[trough_idx]
                zone_low = round(center_p - (bin_size * 1.0), 2)
                zone_high = round(center_p + (bin_size * 1.0), 2)
                role = "SUPPORT" if center_p < poc else "RESISTANCE"

                valley_lvns.append(LVNZone(
                    center_price=center_p,
                    price_low=zone_low,
                    price_high=zone_high,
                    volume=trough_vol,
                    relative_depth=round(rel_depth, 3),
                    upper_hvn=sorted_prices[idx2],
                    lower_hvn=sorted_prices[idx1],
                    role=role
                ))

        # Prioritize top prominent LVNs by lowest relative depth (TradingView Max LVNs filter)
        if max_lvns and len(valley_lvns) > max_lvns:
            valley_lvns.sort(key=lambda z: z.relative_depth)
            valley_lvns = sorted(valley_lvns[:max_lvns], key=lambda z: z.center_price)

        lvns: List[LVNZone] = list(valley_lvns)

        # Symmetrical Edge LVNs (low-volume rejection shelves just beyond HVN / VAH / VAL)
        # 1. Lower edge shelf (below first HVN -> SUPPORT shelf)
        if hvn_indices:
            for i in range(hvn_indices[0] - 1, 0, -1):
                if smoothed_vols[i] <= 0.35 * poc_vol and smoothed_vols[i] < smoothed_vols[i + 1]:
                    p = sorted_prices[i]
                    if not any(z.contains_or_near(p, tolerance=bin_size * 1.5) for z in lvns):
                        lvns.append(LVNZone(
                            center_price=p,
                            price_low=round(p - bin_size, 2),
                            price_high=round(p + bin_size, 2),
                            volume=smoothed_vols[i],
                            relative_depth=round(smoothed_vols[i] / (poc_vol + 1e-5), 3),
                            upper_hvn=sorted_prices[hvn_indices[0]],
                            lower_hvn=sorted_prices[0],
                            role="SUPPORT"
                        ))
                    break

            # 2. Upper edge shelf (above last HVN -> RESISTANCE shelf)
            for i in range(hvn_indices[-1] + 1, n - 1):
                if smoothed_vols[i] <= 0.35 * poc_vol and smoothed_vols[i] < smoothed_vols[i - 1]:
                    p = sorted_prices[i]
                    if not any(z.contains_or_near(p, tolerance=bin_size * 1.5) for z in lvns):
                        lvns.append(LVNZone(
                            center_price=p,
                            price_low=round(p - bin_size, 2),
                            price_high=round(p + bin_size, 2),
                            volume=smoothed_vols[i],
                            relative_depth=round(smoothed_vols[i] / (poc_vol + 1e-5), 3),
                            upper_hvn=sorted_prices[-1],
                            lower_hvn=sorted_prices[hvn_indices[-1]],
                            role="RESISTANCE"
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

    def __init__(self, bar_duration_seconds: int = 180, bin_size: float = 2.5, min_imb_vol: float = 15.0):
        self.bar_duration = bar_duration_seconds
        self.bin_size = bin_size
        self.min_imb_vol = min_imb_vol
        self.current_bar: Optional[FootprintBar] = None
        self.bar_start_time: Optional[datetime] = None
        self.completed_bars: List[FootprintBar] = []
        self.cum_delta: float = 0.0

    def on_tick(self, timestamp: datetime, price: float, volume: float, side: str = "BUY") -> Optional[FootprintBar]:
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
        if self.current_bar:
            self.compute_bar_microstructure(self.current_bar)

    def compute_bar_microstructure(self, bar: FootprintBar):
        """Computes POC, Finished Auctions, Diagonal Imbalances & Stacked Imbalances on a bar."""
        if not bar or not bar.levels:
            return

        sorted_levels = sorted(bar.levels.keys())

        # Candle POC
        bar.candle_poc = max(sorted_levels, key=lambda p: bar.levels[p]["bid"] + bar.levels[p]["ask"])

        # Reset derived structures for safe live intra-bar evaluation
        bar.finished_auction_low = False
        bar.finished_auction_high = False
        bar.buy_imbalances = []
        bar.sell_imbalances = []
        bar.stacked_buy_imbalance = False
        bar.stacked_sell_imbalance = False
        bar.stacked_buy_levels = []
        bar.stacked_sell_levels = []

        # Check Finished Auction at Extremes
        lowest_lvl = sorted_levels[0]
        if bar.levels[lowest_lvl]["ask"] == 0 and bar.levels[lowest_lvl]["bid"] > 0:
            bar.finished_auction_low = True

        highest_lvl = sorted_levels[-1]
        if bar.levels[highest_lvl]["bid"] == 0 and bar.levels[highest_lvl]["ask"] > 0:
            bar.finished_auction_high = True

        # Diagonal Imbalance Detection (>= 300% ratio diagonally across adjacent bins)
        imbalance_ratio = 3.0
        min_v = self.min_imb_vol
        for i in range(len(sorted_levels) - 1):
            lower_p = sorted_levels[i]
            upper_p = sorted_levels[i + 1]
            if abs((upper_p - lower_p) - self.bin_size) > 1e-3:
                continue

            bid_lower = bar.levels[lower_p]["bid"]
            ask_upper = bar.levels[upper_p]["ask"]

            if bid_lower > 0 and (ask_upper / bid_lower) >= imbalance_ratio and ask_upper >= min_v:
                bar.buy_imbalances.append((upper_p, ask_upper, bid_lower))
            elif bid_lower == 0 and ask_upper >= min_v:
                bar.buy_imbalances.append((upper_p, ask_upper, 0.0))

            if ask_upper > 0 and (bid_lower / ask_upper) >= imbalance_ratio and bid_lower >= min_v:
                bar.sell_imbalances.append((lower_p, bid_lower, ask_upper))
            elif ask_upper == 0 and bid_lower >= min_v:
                bar.sell_imbalances.append((lower_p, bid_lower, 0.0))

        # Stacked Imbalance Detection (>= 3 contiguous price levels with imbalance)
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


def synthesize_candle_footprint(
    candle: dict,
    bin_size: float = 2.5,
    min_imb_vol: Optional[float] = None,
    footprint_bin_size: Optional[float] = None,
    symbol: str = "",
) -> FootprintBar:
    """
    Reconstructs an institutional micro-structural FootprintBar from candle OHLCV data.
    Accurately maps:
      1. Finished Auction Low (0 print on Ask extreme) when a rejection lower wick exists.
      2. Finished Auction High (0 print on Bid extreme) when a rejection upper wick exists.
      3. Stacked Diagonal Imbalance (>= 300% ratio across >= 3 contiguous levels) during directional expansion.
      4. Candle POC, Bid/Ask distribution, and exact or estimated Delta.
    """
    o = float(candle.get("open", 0.0))
    h = float(candle.get("high", 0.0))
    l = float(candle.get("low", 0.0))
    c = float(candle.get("close", 0.0))
    v = float(candle.get("volume", 0.0))
    delta = candle.get("delta")
    dt = candle.get("dt", datetime.now())

    # Resolve footprint bin size & min imbalance threshold cleanly via specs or bin fallback
    if symbol:
        specs = get_index_specs(symbol)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else specs["footprint_bin"]
        min_imb = specs["min_imb_vol"] if min_imb_vol is None else min_imb_vol
    elif bin_size >= 200.0:  # GoldM (Profile Bin 250, Footprint Bin 60)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else 60.0
        min_imb = 10.0 if min_imb_vol is None else min_imb_vol
    elif bin_size > 50.0:  # BTC (Profile Bin $150, Footprint Bin $25)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else 25.0
        min_imb = 0.5 if min_imb_vol is None else min_imb_vol
    elif bin_size >= 30.0:  # Sensex (Profile Bin 32.5, Footprint Bin 6.5)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else 6.5
        min_imb = 2.0 if min_imb_vol is None else min_imb_vol
    elif bin_size >= 20.0:  # BankNifty (Profile Bin 25.0, Footprint Bin 5.0)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else 5.0
        min_imb = 25.0 if min_imb_vol is None else min_imb_vol
    elif bin_size > 3.0:  # Crude Oil (4.0) / ETH (6.0)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else (1.5 if abs(bin_size - 6.0) < 0.1 else 2.0)
        min_imb = 5.0 if min_imb_vol is None else min_imb_vol
    else:  # Nifty / FinNifty (Footprint Bin 2.5)
        fp_bin = footprint_bin_size if footprint_bin_size is not None else bin_size
        min_imb = 15.0 if min_imb_vol is None else min_imb_vol

    min_p = round(round(l / fp_bin) * fp_bin, 2)
    max_p = round(round(h / fp_bin) * fp_bin, 2)
    n_steps = max(1, int(round((max_p - min_p) / fp_bin)) + 1)
    levels_keys = [round(min_p + i * fp_bin, 2) for i in range(n_steps)]

    if delta is not None:
        b_delta = float(delta)
    else:
        rng = max(0.01, h - l)
        c_pos = (c - l) / rng
        b_delta = v * (2.0 * c_pos - 1.0) * 0.6

    ask_tot = max(0.0, (v + b_delta) / 2.0)
    bid_tot = max(0.0, (v - b_delta) / 2.0)

    levels = {p: {"bid": 0.0, "ask": 0.0, "delta": 0.0} for p in levels_keys}

    if c >= o:  # Bullish
        # Lowest level: 0 print on ask if lower rejection wick exists
        lowest_p = levels_keys[0]
        has_lower_wick = (l < min(o, c)) and ((min(o, c) - l) >= (fp_bin * 0.4))
        if has_lower_wick and len(levels_keys) >= 2:
            wick_vol = max(min_imb, bid_tot * 0.15)
            levels[lowest_p] = {"bid": wick_vol, "ask": 0.0, "delta": -wick_vol}
        else:
            levels[lowest_p] = {"bid": bid_tot * 0.1, "ask": ask_tot * 0.1, "delta": 0.0}

        # Body levels: stacked buy imbalance if body >= 3 bins
        body_levels = [p for p in levels_keys if min(o, c) <= p <= max(o, c)]
        if len(body_levels) >= 3 and b_delta > 0:
            b_val = max(0.1, min_imb * 0.25)
            a_val = max(min_imb, b_val * 3.5)
            for p in body_levels:
                levels[p] = {"bid": b_val, "ask": a_val, "delta": a_val - b_val}
    else:  # Bearish
        highest_p = levels_keys[-1]
        has_upper_wick = (h > max(o, c)) and ((h - max(o, c)) >= (fp_bin * 0.4))
        if has_upper_wick and len(levels_keys) >= 2:
            wick_vol = max(min_imb, ask_tot * 0.15)
            levels[highest_p] = {"bid": 0.0, "ask": wick_vol, "delta": wick_vol}
        else:
            levels[highest_p] = {"bid": bid_tot * 0.1, "ask": ask_tot * 0.1, "delta": 0.0}

        body_levels = [p for p in levels_keys if min(o, c) <= p <= max(o, c)]
        if len(body_levels) >= 3 and b_delta < 0:
            a_val = max(0.1, min_imb * 0.25)
            b_val = max(min_imb, a_val * 3.5)
            for p in body_levels:
                levels[p] = {"bid": b_val, "ask": a_val, "delta": b_val - a_val}

    bar = FootprintBar(
        timestamp=dt,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=v,
        delta=b_delta,
        cumulative_delta=b_delta,
        candle_poc=levels_keys[len(levels_keys) // 2],
        finished_auction_high=False,
        finished_auction_low=False,
        buy_imbalances=[],
        sell_imbalances=[],
        levels=levels,
    )
    agg = FootprintBarAggregator(bin_size=fp_bin, min_imb_vol=min_imb)
    agg.compute_bar_microstructure(bar)
    return bar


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

    def __init__(
        self,
        symbol: str = "NIFTY",
        bin_size: Optional[float] = None,
        footprint_bin_size: Optional[float] = None,
        include_va_shelves: Optional[bool] = None,
    ):
        self.symbol = symbol
        specs = get_index_specs(symbol)
        self.bin_size = bin_size if bin_size is not None else specs["profile_bin"]
        sym_up = symbol.upper()
        self._is_exact_nifty = ("NIFTY" in sym_up) and ("BANKNIFTY" not in sym_up) and ("FINNIFTY" not in sym_up)
        self._is_crypto = ("BTC" in sym_up) or ("ETH" in sym_up)
        # Pure structural LVNs on NIFTY only; all other calibrated assets retain VAL/VAH extreme shelves.
        if include_va_shelves is None:
            self.include_va_shelves = not self._is_exact_nifty
        else:
            self.include_va_shelves = include_va_shelves
        # Micro footprint keeps fine tick granularity while FRVP uses volatility-scaled bins
        self.footprint_bin_size = footprint_bin_size if footprint_bin_size is not None else specs["footprint_bin"]
        bar_dur = 900 if self._is_crypto else 180
        min_imb = specs["min_imb_vol"]
        self.profile: Optional[VolumeProfileResult] = None
        self.active_lvns: List[LVNZone] = []
        self.footprint_aggregator = FootprintBarAggregator(
            bar_duration_seconds=bar_dur, bin_size=self.footprint_bin_size, min_imb_vol=min_imb
        )
        self.current_state = "STANDBY"     # "STANDBY", "WAITING_FOR_LVN", "LVN_ENGAGED"
        self.engaged_lvn: Optional[LVNZone] = None
        self.recent_bars: List[FootprintBar] = []
        self._last_signal_time: Optional[datetime] = None
        self.cooldown_minutes = 5
        self._flip_counts: Dict[float, int] = {}

    def calibrate_profile(
        self,
        candles: List[List[Any]],
        anchor_start: Optional[datetime] = None,
        anchor_end: Optional[datetime] = None
    ) -> VolumeProfileResult:
        """
        Calibrates the FRVP using historical 3-minute candles up to 09:21 AM.
        Includes structural LVNs and VAL/VAH extreme shelves so live role flips track identically to backtest.
        """
        self.profile = FixedRangeVolumeProfile.calculate(
            candles=candles,
            bin_size=self.bin_size,
            symbol=self.symbol,
            anchor_start=anchor_start,
            anchor_end=anchor_end
        )
        self.active_lvns = list(self.profile.lvns)
        for lvn in self.active_lvns:
            lvn.role = "SUPPORT" if lvn.center_price < self.profile.poc else "RESISTANCE"

        # Register VAL/VAH edge extreme shelves when enabled (or as fallback if profile has no internal valleys)
        if self.include_va_shelves or not self.active_lvns:
            if not any(abs(z.center_price - self.profile.val) <= self.bin_size * 1.5 for z in self.active_lvns):
                self.active_lvns.append(LVNZone(
                    center_price=self.profile.val,
                    price_low=round(self.profile.val - self.bin_size, 2),
                    price_high=round(self.profile.val + self.bin_size, 2),
                    volume=0.0,
                    relative_depth=0.35,
                    upper_hvn=self.profile.poc,
                    lower_hvn=self.profile.val,
                    role="SUPPORT"
                ))
            if not any(abs(z.center_price - self.profile.vah) <= self.bin_size * 1.5 for z in self.active_lvns):
                self.active_lvns.append(LVNZone(
                    center_price=self.profile.vah,
                    price_low=round(self.profile.vah - self.bin_size, 2),
                    price_high=round(self.profile.vah + self.bin_size, 2),
                    volume=0.0,
                    relative_depth=0.35,
                    upper_hvn=self.profile.vah,
                    lower_hvn=self.profile.poc,
                    role="RESISTANCE"
                ))

        self.current_state = "WAITING_FOR_LVN"
        self._flip_counts.clear()

        logger.info(
            f"[FRVP CALIBRATED] {self.symbol} | POC: {self.profile.poc:.2f} | "
            f"VAH: {self.profile.vah:.2f} | VAL: {self.profile.val:.2f} | "
            f"Shape: {self.profile.profile_shape} | LVNs Count: {len(self.active_lvns)}"
        )
        for idx, lvn in enumerate(self.active_lvns):
            logger.info(
                f"  • LVN #{idx+1} [{lvn.role}]: {lvn.center_price:.2f} "
                f"(Zone: {lvn.price_low:.2f} - {lvn.price_high:.2f}, Depth: {lvn.relative_depth*100:.1f}%)"
            )

        return self.profile

    def _rolling_avg_volume(self) -> float:
        """Computes dynamic rolling average volume across completed bars."""
        sym_up = self.symbol.upper()
        if "BTC" in sym_up:
            default_v = 5.0
        elif "ETH" in sym_up:
            default_v = 50.0
        elif "CRUDE" in sym_up:
            default_v = 200.0
        elif "GOLD" in sym_up:
            default_v = 100.0
        elif "FINNIFTY" in sym_up:
            default_v = 10.0
        elif "SENSEX" in sym_up:
            default_v = 15.0
        else:
            default_v = 1500.0
        if not self.recent_bars:
            return default_v
        vols = [b.volume for b in self.recent_bars[-10:] if b.volume > 0]
        if not vols:
            return default_v
        return sum(vols) / len(vols)

    def get_engaged_lvn(self, price: float, tolerance: float = 3.0) -> Optional[LVNZone]:
        """
        Checks if current price is inside or within tolerance of any marked LVN
        or Value Area extreme shelf registered in `self.active_lvns`.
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
        whale_alert: Optional[dict] = None,
        dom_state: Optional[dict] = None,
        mtf_state: Optional[dict] = None,
        levels: Optional[dict] = None,
        sess_vwap: Optional[float] = None,
    ) -> Optional[dict]:
        """
        Primary event handler called on each incoming tick.
        Gap 1 Fix: Background Data Engine (Footprint, CVD, Rolling Vol) runs 100% of the time,
        while execution signals stay muted until price physically touches an LVN or VA boundary.
        """
        completed_bar = self.footprint_aggregator.on_tick(timestamp, price, volume, side)
        if completed_bar:
            self.recent_bars.append(completed_bar)
            if len(self.recent_bars) > 20:
                self.recent_bars.pop(0)

            # Gap 6 Fix: Dynamic LVN Invalidation & Role Flip (Support <-> Resistance)
            # If price closes >2 consecutive 3-min bars accepted beyond the node, flip its role once.
            for l_node in self.active_lvns:
                key = round(l_node.center_price, 2)
                if self._flip_counts.get(key, 0) >= 1:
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
                    l_node.consecutive_candles_inside = 0
                    self._flip_counts[key] = self._flip_counts.get(key, 0) + 1
                    old_role = l_node.role
                    l_node.role = "RESISTANCE" if old_role == "SUPPORT" else "SUPPORT"
                    logger.warning(
                        f"[LVN INVALIDATION & ROLE FLIP] LVN {l_node.center_price:.2f} broken after 2 consecutive closes beyond. "
                        f"Flipped from {old_role} to {l_node.role}."
                    )

        # ─── Strict SOP Rule 1: Location-First (Strict Waiting Rule) ───────────
        lvn = self.get_engaged_lvn(price, tolerance=self.bin_size * 1.2)

        if not lvn:
            # Outside LVN / VA Boundary: Execution stays STANDBY (Noise Suppression)
            self.current_state = "WAITING_FOR_LVN"
            self.engaged_lvn = None
            return None

        # Price is at LVN or VA Boundary!
        self.current_state = "LVN_ENGAGED"
        self.engaged_lvn = lvn
        lvn.tested_count += 1
        lvn.last_tested_at = timestamp

        # Cooldown check between signals
        if self._last_signal_time and (timestamp - self._last_signal_time).total_seconds() < (self.cooldown_minutes * 60):
            return None

        # ─── Strict SOP Rule 2: Orderflow Micro-Structure Confirmation ─────────
        curr_bar = self.footprint_aggregator.current_bar
        if curr_bar:
            self.footprint_aggregator.compute_bar_microstructure(curr_bar)
        prev_bar = self.recent_bars[-1] if self.recent_bars else None

        signal = self._evaluate_lvn_rejection(
            timestamp=timestamp,
            price=price,
            lvn=lvn,
            curr_bar=curr_bar,
            prev_bar=prev_bar,
            whale_alert=whale_alert,
            dom_state=dom_state,
            mtf_state=mtf_state,
            levels=levels,
            sess_vwap=sess_vwap,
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
        whale_alert: Optional[dict],
        dom_state: Optional[dict] = None,
        mtf_state: Optional[dict] = None,
        levels: Optional[dict] = None,
        sess_vwap: Optional[float] = None,
    ) -> Optional[dict]:
        """
        Evaluates complete institutional confirmation stack at LVN / VA extreme:
          1. Passive Absorption (Whale or Dynamic Relative Volume + Hold)
          2. Delta Confirmation & Delta Divergence
          3. Diagonal & Stacked Imbalance (>= 300% / >= 3 levels)
          4. Value Area Sweep & Reclaim (VAL / VAH)
          5. Cumulative Delta (CVD) Trend Expansion
          6. Finished Auction Signal (0 print at extreme)
          7. Level-2 DOM Limit Wall & Tape Speed Confirmation
          8. Profile Shape, Option Walls & MTF 15M Trend Alignment
        """
        if not self.profile:
            return None

        poc = self.profile.poc
        if lvn.role == "RESISTANCE" or (not lvn.is_broken and lvn.center_price > poc):
            direction = "SHORT"
            rejection_side = "BREAK_RETEST_SHORT" if lvn.is_broken else "RESISTANCE_REJECTION"
        else:
            direction = "LONG"
            rejection_side = "BREAK_RETEST_LONG" if lvn.is_broken else "SUPPORT_BOUNCE"

        # Gap 5 Fix: Anti-Chasing Guard (Do not enter if price already ran too far from LVN boundary)
        max_chase = self.bin_size * 2.5
        if direction == "LONG" and price > lvn.price_high + max_chase:
            return None
        if direction == "SHORT" and price < lvn.price_low - max_chase:
            return None

        confirmations = []
        orderflow_hits = 0
        score = 0

        # ── 1. Checklist Item 1: Is Market on LVN? (Mandatory) ────────────────
        is_at_lvn = True

        # ── 2. Checklist Item 2: Auction Finished? (Mandatory) ────────────────
        # Long: 0 print on Ask extreme (Low). Short: 0 print on Bid extreme (High).
        auction_finished = False
        if direction == "LONG":
            if (curr_bar and curr_bar.finished_auction_low) or (prev_bar and prev_bar.finished_auction_low):
                auction_finished = True
        else:
            if (curr_bar and curr_bar.finished_auction_high) or (prev_bar and prev_bar.finished_auction_high):
                auction_finished = True

        # ── 3. Checklist Item 3: Stacked Imbalance? (Mandatory) ───────────────
        # Long: >= 3 contiguous levels of >= 300% buy imbalance. Short: >= 3 contiguous levels of >= 300% sell imbalance.
        stacked_imbalance = False
        stacked_lvls = []
        if direction == "LONG":
            if curr_bar and curr_bar.stacked_buy_imbalance:
                stacked_imbalance = True
                stacked_lvls = curr_bar.stacked_buy_levels
            elif prev_bar and prev_bar.stacked_buy_imbalance:
                stacked_imbalance = True
                stacked_lvls = prev_bar.stacked_buy_levels
        else:
            if curr_bar and curr_bar.stacked_sell_imbalance:
                stacked_imbalance = True
                stacked_lvls = curr_bar.stacked_sell_levels
            elif prev_bar and prev_bar.stacked_sell_imbalance:
                stacked_imbalance = True
                stacked_lvls = prev_bar.stacked_sell_levels

        # ── 4. Checklist Item 4: Is Delta Positive / Negative? (Mandatory) ────
        # Long: Delta must be positive (+ve). Short: Delta must be negative (-ve).
        delta_confirmed = False
        delta_val = curr_bar.delta if curr_bar else (prev_bar.delta if prev_bar else 0.0)
        if direction == "LONG":
            if curr_bar and curr_bar.delta > 0:
                delta_confirmed = True
                delta_val = curr_bar.delta
            elif prev_bar and prev_bar.delta > 0:
                delta_confirmed = True
                delta_val = prev_bar.delta
        else:
            if curr_bar and curr_bar.delta < 0:
                delta_confirmed = True
                delta_val = curr_bar.delta
            elif prev_bar and prev_bar.delta < 0:
                delta_confirmed = True
                delta_val = prev_bar.delta

        # ── 5. Checklist Item 5: Absorption? (Optional Confidence Booster) ────
        absorption_confirmed = False
        if whale_alert:
            res = whale_alert.get("result", "")
            bias = whale_alert.get("bias", "")
            if "ABSORBED" in res or bias == "REVERSAL_LIKELY":
                absorption_confirmed = True
                confirmations.append(f"Whale Volume Absorbed at LVN ({whale_alert.get('volume', 0):,} contracts)")
                score += 30
                orderflow_hits += 1

        avg_vol = self._rolling_avg_volume()
        sym_up = self.symbol.upper()
        if "BTC" in sym_up:
            min_floor = 5.0
        elif "ETH" in sym_up:
            min_floor = 50.0
        elif "CRUDE" in sym_up:
            min_floor = 150.0
        elif "GOLD" in sym_up:
            min_floor = 20.0
        elif "FINNIFTY" in sym_up:
            min_floor = 1.0
        elif "SENSEX" in sym_up:
            min_floor = 5.0
        else:
            min_floor = 1000.0
        dyn_vol_thresh = max(min_floor, avg_vol * 1.25)

        if not absorption_confirmed and curr_bar and curr_bar.volume >= dyn_vol_thresh:
            if direction == "LONG" and curr_bar.close >= lvn.price_low:
                absorption_confirmed = True
                confirmations.append(f"Passive Absorption at Support (Vol: {curr_bar.volume:,} vs Avg {avg_vol:,.0f})")
                score += 25
                orderflow_hits += 1
            elif direction == "SHORT" and curr_bar.close <= lvn.price_high:
                absorption_confirmed = True
                confirmations.append(f"Passive Absorption at Resistance (Vol: {curr_bar.volume:,} vs Avg {avg_vol:,.0f})")
                score += 25
                orderflow_hits += 1

        # ── Satyam Sharma Strict Pre-Trade Checklist Gate ─────────────────────
        # Conditions 1-4 are STRICTLY MANDATORY. Condition 5 is OPTIONAL.
        checklist = {
            "is_market_on_lvn": is_at_lvn,
            "auction_finished": bool(auction_finished),
            "stacked_imbalance": bool(stacked_imbalance),
            "delta_confirmed": bool(delta_confirmed),
            "absorption": bool(absorption_confirmed),
            "all_mandatory_met": bool(is_at_lvn and auction_finished and stacked_imbalance and delta_confirmed)
        }

        if not checklist["all_mandatory_met"]:
            # One or more mandatory conditions are not fulfilled -> Strictly no trade!
            return None

        # ── Add Mandatory Confirmations to Execution Stack ────────────────────
        if direction == "LONG":
            confirmations.append("Finished Auction on Low (0 print on Ask extreme — Seller exhaustion)")
            score += 20
            orderflow_hits += 1
            lvls_str = ", ".join(f"{p:.2f}" for p in stacked_lvls) if stacked_lvls else "3+ levels"
            confirmations.append(f"Stacked Buy Imbalance (>=3 contiguous levels: {lvls_str}) — Institutional Initiative")
            score += 30
            orderflow_hits += 1
            confirmations.append(f"Bullish Delta Confirmation (Delta: +{delta_val:,.0f})")
            score += 25
            orderflow_hits += 1
        else:
            confirmations.append("Finished Auction on High (0 print on Bid extreme — Buyer exhaustion)")
            score += 20
            orderflow_hits += 1
            lvls_str = ", ".join(f"{p:.2f}" for p in stacked_lvls) if stacked_lvls else "3+ levels"
            confirmations.append(f"Stacked Sell Imbalance (>=3 contiguous levels: {lvls_str}) — Institutional Hammering")
            score += 30
            orderflow_hits += 1
            confirmations.append(f"Bearish Delta Confirmation (Delta: {delta_val:,.0f})")
            score += 25
            orderflow_hits += 1

        # Delta Divergence bonus (if present)
        if prev_bar:
            if direction == "LONG" and curr_bar and curr_bar.low <= prev_bar.low and curr_bar.delta > prev_bar.delta:
                confirmations.append(f"Bullish Delta Divergence (Price Lower Low, Delta Higher: {curr_bar.delta:,.0f} vs {prev_bar.delta:,.0f})")
                score += 10
            elif direction == "SHORT" and curr_bar and curr_bar.high >= prev_bar.high and curr_bar.delta < prev_bar.delta:
                confirmations.append(f"Bearish Delta Divergence (Price Higher High, Delta Lower: {curr_bar.delta:,.0f} vs {prev_bar.delta:,.0f})")
                score += 10

        # ── 4. Value Area Sweep & Reclaim ─────────────────────────────────────
        va_sweep_confirmed = False
        if curr_bar and self.profile:
            if direction == "LONG" and curr_bar.low <= self.profile.val and curr_bar.close >= self.profile.val:
                va_sweep_confirmed = True
                confirmations.append(f"VAL Liquidity Sweep & Reclaim (Wicked {curr_bar.low:.2f}, reclaimed VAL {self.profile.val:.2f})")
                score += 25
                orderflow_hits += 1
            elif direction == "SHORT" and curr_bar.high >= self.profile.vah and curr_bar.close <= self.profile.vah:
                va_sweep_confirmed = True
                confirmations.append(f"VAH Liquidity Sweep & Rejection (Spiked {curr_bar.high:.2f}, rejected VAH {self.profile.vah:.2f})")
                score += 25
                orderflow_hits += 1

        # ── 5. Cumulative Delta (CVD) Trend Continuation ──────────────────────
        cvd_expanding, cvd_msg = self.check_cvd_expansion(direction)
        if cvd_expanding:
            confirmations.append(f"Cumulative Delta Expansion: {cvd_msg}")
            score += 20
            orderflow_hits += 1

        # ── 6. Level-2 DOM Limit Wall & Tape Speed Confirmation (Module 6 SOP) ─
        if dom_state:
            dom_bias = dom_state.get("dom_bias", "NEUTRAL")
            tape_regime = dom_state.get("tape_regime", "NORMAL")
            spoof_alert = dom_state.get("spoof_alert")

            if direction == "LONG":
                if dom_state.get("bid_wall") or dom_bias == "BID_HEAVY":
                    wall_p = dom_state["bid_wall"]["price"] if dom_state.get("bid_wall") else price
                    confirmations.append(f"DOM Passive Bid Support Wall ({dom_bias}, Imbalance {dom_state.get('dom_imbalance_ratio', 1.0)}x @ {wall_p:.2f})")
                    score += 15
                    orderflow_hits += 1
                if spoof_alert and "BID_SPOOF" in spoof_alert:
                    score -= 15
                    confirmations.append(f"Warning: {spoof_alert} (-15 pts)")
            else:
                if dom_state.get("ask_wall") or dom_bias == "ASK_HEAVY":
                    wall_p = dom_state["ask_wall"]["price"] if dom_state.get("ask_wall") else price
                    confirmations.append(f"DOM Passive Ask Resistance Wall ({dom_bias}, Imbalance {dom_state.get('dom_imbalance_ratio', 1.0)}x @ {wall_p:.2f})")
                    score += 15
                    orderflow_hits += 1
                if spoof_alert and "ASK_SPOOF" in spoof_alert:
                    score -= 15
                    confirmations.append(f"Warning: {spoof_alert} (-15 pts)")

            if tape_regime == "DECELERATING":
                confirmations.append(f"Tape Speed Deceleration at LVN ({dom_state.get('tape_speed_tps', 0)} ticks/s)")
                score += 10

        # ── 7. Profile Shape, Option Walls & MTF Alignment ─────────────────────
        sym_up = self.symbol.upper()
        shape = self.profile.profile_shape
        is_d_shape = "D-Shape" in shape
        is_p_shape = "P-Shape" in shape
        is_b_bear = "b-Shape" in shape

        if is_d_shape:
            return None
        if self._is_exact_nifty and is_p_shape and direction == "LONG":
            return None

        # Candle close rejection strength filter for NIFTY, CRUDEOIL & GOLD (close_pos >= 0.65)
        if curr_bar and (self._is_exact_nifty or "CRUDE" in sym_up or "GOLD" in sym_up):
            bar_rng = curr_bar.high - curr_bar.low
            if bar_rng > 0:
                cpos = ((curr_bar.close - curr_bar.low) / bar_rng) if direction == "LONG" else ((curr_bar.high - curr_bar.close) / bar_rng)
                if cpos < 0.65:
                    return None

        # Session VWAP alignment for BANKNIFTY & SENSEX (validated across 365d Q1-Q4)
        if ("BANKNIFTY" in sym_up or "SENSEX" in sym_up) and sess_vwap and sess_vwap > 0:
            if (direction == "LONG" and price < sess_vwap) or (direction == "SHORT" and price > sess_vwap):
                return None

        if not self._is_crypto:
            macro_t = mtf_state.get("trend", "NEUTRAL") if mtf_state else "NEUTRAL"
            if is_b_bear and direction == "LONG" and macro_t != "BULLISH":
                return None
            if is_p_shape and direction == "SHORT" and macro_t != "BEARISH":
                return None

        if is_p_shape:
            if direction == "LONG":
                score += 10
                confirmations.append("AMT Shape Aligned: P-Shape Bullish Profile")
            else:
                score -= 15
                confirmations.append("Counter-Shape Penalty: SHORT vs P-Shape (-15 pts)")
        elif is_b_bear:
            if direction == "SHORT":
                score += 10
                confirmations.append("AMT Shape Aligned: b-Shape Bearish Profile")
            else:
                score -= 15
                confirmations.append("Counter-Shape Penalty: LONG vs b-Shape (-15 pts)")

        if levels:
            call_wall = levels.get("call_wall", 0.0)
            put_wall = levels.get("put_wall", 0.0)
            wall_tol = 20.0 if "CRUDE" in sym_up else (100.0 if "SENSEX" in sym_up else (250.0 if "GOLD" in sym_up else 40.0))
            if direction == "SHORT" and call_wall > 0 and abs(price - call_wall) <= wall_tol:
                score += 15
                confirmations.append(f"Option Call Wall Confluence ({call_wall:,.0f})")
            elif direction == "LONG" and put_wall > 0 and abs(price - put_wall) <= wall_tol:
                score += 15
                confirmations.append(f"Option Put Wall Confluence ({put_wall:,.0f})")

        if mtf_state:
            macro_trend = mtf_state.get("trend", "NEUTRAL")
            if (direction == "LONG" and macro_trend == "BEARISH") or (direction == "SHORT" and macro_trend == "BULLISH"):
                return None
            if (direction == "LONG" and macro_trend == "BULLISH") or (direction == "SHORT" and macro_trend == "BEARISH"):
                score += 15
                confirmations.append(f"15M MTF Macro Trend Aligned ({macro_trend})")

        # Session timing & EOD Liquidity Guard
        ts_time = timestamp.time()
        if self._is_crypto:
            h = ts_time.hour
            if (6 <= h <= 10) or (19 <= h <= 21):
                return None
            if time(0, 0) <= ts_time <= time(14, 30):
                score += 10
                confirmations.append("Crypto Master Guide Prime Window (00:00–14:30 IST, +10 pts)")
        elif "CRUDE" in sym_up or "GOLD" in sym_up:
            if ts_time < time(11, 0) or ts_time >= time(22, 45):
                return None
            if time(18, 30) <= ts_time <= time(22, 30):
                score += 10
                confirmations.append("US NYMEX/COMEX Peak Liquidity Window (+10 pts)")
        else:
            if ts_time >= time(14, 35):
                return None
            # NSE/BSE Institutional Mid-Day Chop Guard (11:00 - 13:15 IST)
            if time(11, 0) <= ts_time <= time(13, 15):
                return None

        score = max(0, min(100, score))
        min_req_score = 65 if (is_d_shape and not va_sweep_confirmed) else 50
        if score < min_req_score or orderflow_hits < 2:
            return None

        # ── 8. Fixed Risk Management & Satyam Sharma Trailing SOP (Steps 11-13) ─
        # Stop Loss strictly beyond LVN outer boundary + volatility buffer.
        tick_offset = round(self.bin_size * 1.5, 2)
        is_crypto = self._is_crypto
        poc_r = 1.0 if is_crypto else 1.15
        tgt_r = 1.2 if is_crypto else 1.3
        if direction == "LONG":
            sl_price = round(lvn.price_low - tick_offset, 2)
            risk = max(self.bin_size * 1.5, round(price - sl_price, 2))
            upper_target = max(lvn.upper_hvn, self.profile.vah)
            if poc >= price + risk * poc_r:
                tp1 = round(poc, 2)
                tp2 = round(max(upper_target, tp1 + risk if is_crypto else price + risk * 2.5), 2)
            else:
                tp1 = round(upper_target, 2) if upper_target >= price + risk * tgt_r else round(price + risk * 2.0, 2)
                tp2 = round(max(tp1 + risk * 1.5, price + risk * 3.0), 2)
            reward_tp1 = round(tp1 - price, 2)
        else:
            sl_price = round(lvn.price_high + tick_offset, 2)
            risk = max(self.bin_size * 1.5, round(sl_price - price, 2))
            lower_target = min(lvn.lower_hvn, self.profile.val)
            if poc <= price - risk * poc_r:
                tp1 = round(poc, 2)
                tp2 = round(min(lower_target, tp1 - risk if is_crypto else price - risk * 2.5), 2)
            else:
                tp1 = round(lower_target, 2) if lower_target <= price - risk * tgt_r else round(price - risk * 2.0, 2)
                tp2 = round(min(tp1 - risk * 1.5, price - risk * 3.0), 2)
            reward_tp1 = round(price - tp1, 2)

        rr_tp1 = f"1 : {reward_tp1 / risk:.1f}"
        reward_tp2 = abs(tp2 - price)
        rr_tp2 = f"1 : {reward_tp2 / risk:.1f}"

        from position_sizer import PositionSizer
        sizing = PositionSizer().calculate(symbol=self.symbol, entry=price, sl=sl_price)
        curr_sym = sizing.get("currency", "₹")
        if "BTC" in sym_up:
            qty_label = f"{sizing['lots']} BTC"
        elif "ETH" in sym_up:
            qty_label = f"{sizing['lots']} ETH"
        else:
            qty_label = f"{sizing['lots']} Lots ({sizing['lots'] * sizing['lot_size']} Qty)"

        grade = f"A+ INSTITUTIONAL {rejection_side.replace('_', ' ')} SETUP"
        icon = "🎯"

        formatted_msg = (
            f"{icon} {grade} (Score: {score}/100)\n"
            f"Asset         : {self.symbol}\n"
            f"Trigger       : LVN Physical Tap & Rejection ({rejection_side})\n"
            f"LVN Zone      : {lvn.price_low:.2f} – {lvn.price_high:.2f} (Center: {lvn.center_price:.2f})\n"
            f"Profile Shape : {self.profile.profile_shape}\n"
            f"Direction     : {'CALL / LONG' if direction == 'LONG' else 'PUT / SHORT'}\n"
            f"Entry Price   : {price:.2f}\n"
            f"Stop-Loss     : {sl_price:.2f} (Tight outer LVN boundary | Risk: {risk:.1f} pts)\n"
            f"Target 1 (50%): {tp1:.2f} (R:R {rr_tp1}) [Exit 50% & Move SL -> CTC / Breakeven]\n"
            f"Target 2 (50%): {tp2:.2f} (R:R {rr_tp2}) [Hold runner while Cum Delta stays on trade side]\n"
            f"Position Size : {qty_label} | Risk: {curr_sym}{sizing['total_risk']:,} ({sizing['capital_pct']}%)\n\n"
            f"📋 SATYAM SHARMA PRE-TRADE CHECKLIST:\n"
            f"  1. [MANDATORY] Is Market on LVN?      : ✅ PASS (Inside/Near {lvn.price_low:.2f}–{lvn.price_high:.2f})\n"
            f"  2. [MANDATORY] Auction Finished?      : ✅ PASS ({'0 print on Ask extreme (Low)' if direction == 'LONG' else '0 print on Bid extreme (High)'})\n"
            f"  3. [MANDATORY] Stacked Imbalance?     : ✅ PASS (>=3 contiguous levels @ 300% ratio)\n"
            f"  4. [MANDATORY] Delta Direction?       : ✅ PASS ({'Positive (+ve)' if direction == 'LONG' else 'Negative (-ve)'} | Delta: {delta_val:+,.0f})\n"
            f"  5. [OPTIONAL]  Absorption?            : {'✅ CONFIRMED' if absorption_confirmed else '⚪ NONE'}\n\n"
            f"🔬 Verified Orderflow & Context Confirmations:\n" +
            "\n".join([f"  ✅ {c}" for c in confirmations]) +
            (f"\n\n📈 Trailing SOP (Steps 11-13): Cumulative Delta favorable — hold 50% runner to TP2 ({tp2:.2f})." if cvd_expanding else "") +
            f"\n\n⚠️ Invalidation Rule: >2 consecutive 3-min closes accepted beyond node flips role Support ↔ Resistance."
        )

        return {
            "symbol": self.symbol,
            "direction": direction,
            "setup_type": rejection_side,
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
            "checklist": checklist,
            "position_sizing": sizing,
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
    exchange: str = "NFO",
    token: str = "58875",
    bin_size: float = 2.5,
    anchor_time: str = "09:21",
) -> FRVPLVNEngine:
    """
    Fetches 3-minute candles from Angel One SmartAPI over a 7-day lookback and
    calibrates the FRVP engine accurately even across weekends or holidays.
    Anchors: Most recent prior session open -> current session `anchor_time` (e.g. 09:21 or 09:15).
    """
    engine = FRVPLVNEngine(symbol=symbol, bin_size=bin_size)
    now = datetime.now()
    lookback_start = (now - timedelta(days=7)).replace(hour=9, minute=0, second=0, microsecond=0)

    params = {
        "exchange": exchange,
        "symboltoken": token,
        "interval": "THREE_MINUTE",
        "fromdate": lookback_start.strftime("%Y-%m-%d %H:%M"),
        "todate": now.strftime("%Y-%m-%d %H:%M")
    }

    import time as _time
    raw_candles = []
    for attempt in range(3):
        try:
            if attempt > 0:
                _time.sleep(1.2 * attempt)
            else:
                _time.sleep(0.4)
            resp = smart_api.getCandleData(params) if smart_api else None
            raw_candles = resp.get("data", []) if (resp and resp.get("status") is True) else []
            if len(raw_candles) >= 15:
                break
        except Exception as e:
            logger.warning(f"SmartAPI getCandleData error for {symbol} (attempt {attempt+1}/3): {e}")
            if "exceeding access rate" not in str(e).lower():
                break

    try:
        if len(raw_candles) >= 15:
            # Group by trading date to anchor strictly Prev Trading Day -> Current 09:21 AM
            by_date: Dict[Any, List[Any]] = {}
            for c in raw_candles:
                dt = datetime.fromisoformat(c[0]).replace(tzinfo=None)
                by_date.setdefault(dt.date(), []).append((dt, c))

            sorted_dates = sorted(by_date.keys())
            today = now.date()

            anchor_h, anchor_m = (int(x) for x in anchor_time.split(":"))
            if today in by_date and len(sorted_dates) >= 2:
                prev_day = sorted_dates[-2]
                cutoff = now.replace(hour=anchor_h, minute=anchor_m, second=0, microsecond=0)
                anchor_pairs = by_date[prev_day] + [p for p in by_date[today] if p[0] <= cutoff]
            elif len(sorted_dates) >= 2:
                # Running after hours or weekend: anchor second-latest full day + latest opening
                prev_day = sorted_dates[-2]
                last_day = sorted_dates[-1]
                cutoff = datetime.combine(last_day, time(anchor_h, anchor_m))
                anchor_pairs = by_date[prev_day] + [p for p in by_date[last_day] if p[0] <= cutoff]
            else:
                anchor_pairs = by_date[sorted_dates[-1]]

            anchor_candles = [p[1] for p in anchor_pairs]
            if len(anchor_candles) >= 10:
                t_start = anchor_pairs[0][0]
                t_end = anchor_pairs[-1][0]
                engine.calibrate_profile(anchor_candles, anchor_start=t_start, anchor_end=t_end)
                logger.info(
                    f"Calibrated FRVP for {symbol} ({exchange}:{token}) using {len(anchor_candles)} SmartAPI candles "
                    f"[{t_start.strftime('%Y-%m-%d %H:%M')} -> {t_end.strftime('%Y-%m-%d %H:%M')}]."
                )
                return engine
        logger.warning(f"SmartAPI candle fetch empty or insufficient for {symbol}. Using offline fallback.")
    except Exception as e:
        logger.warning(f"SmartAPI getCandleData error for {symbol}: {e}")

    sym_up = symbol.upper()
    if "GOLD" in sym_up:
        default_price = 126000.0
    elif "SENSEX" in sym_up:
        default_price = 85000.0
    elif "FINNIFTY" in sym_up:
        default_price = 29000.0
    elif "CRUDE" in sym_up:
        default_price = 7800.0
    elif "BANKNIFTY" in sym_up:
        default_price = 64000.0
    else:
        default_price = 25800.0
    return create_default_calibrated_engine(symbol=symbol, current_price=default_price, bin_size=bin_size)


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

    # Scale cluster distances by bin_size so both micro (2.5) and macro (12.5) profiles yield ~30 bins
    # 1. Lower HVN cluster
    for i in range(12):
        t = base_t + timedelta(minutes=3 * i)
        candles.append([t.isoformat(), p_center - 18*bin_size, p_center - 12*bin_size, p_center - 20*bin_size, p_center - 14*bin_size, 20000])

    # 2. LVN Valley (Sharp transition, thin volume)
    for i in range(12, 15):
        t = base_t + timedelta(minutes=3 * i)
        candles.append([t.isoformat(), p_center - 10*bin_size, p_center - 4*bin_size, p_center - 11*bin_size, p_center - 5*bin_size, 2500])

    # 3. Upper HVN / POC cluster
    for i in range(15, 35):
        t = base_t + timedelta(minutes=3 * i)
        candles.append([t.isoformat(), p_center + 2*bin_size, p_center + 12*bin_size, p_center, p_center + 8*bin_size, 32000])

    engine.calibrate_profile(candles, anchor_start=base_t, anchor_end=now)
    return engine


def fetch_and_calibrate_btc(
    symbol: str = "BTCUSDT",
    bin_size: Optional[float] = None,
    footprint_bin_size: Optional[float] = None,
) -> FRVPLVNEngine:
    """
    Fetches 15-minute candles for crypto pairs (BTCUSDT / ETHUSDT) from zero-auth Binance CDN
    and calibrates FRVP per Master Guide Page 6: Prev Day 03:30 AM -> Current Day 03:30 AM IST.
    """
    specs = get_index_specs(symbol)
    resolved_bin = bin_size if bin_size is not None else specs["profile_bin"]
    resolved_fp_bin = footprint_bin_size if footprint_bin_size is not None else specs["footprint_bin"]
    engine = FRVPLVNEngine(symbol=symbol, bin_size=resolved_bin, footprint_bin_size=resolved_fp_bin)
    try:
        from btc_client import fetch_btc_klines
        bars = fetch_btc_klines(interval="15m", days=3, symbol=symbol)
        if len(bars) >= 40:
            by_crypto_day: Dict[Any, List[dict]] = {}
            for b in bars:
                crypto_day = (b["dt"] - timedelta(hours=3, minutes=30)).date()
                by_crypto_day.setdefault(crypto_day, []).append(b)
            sorted_days = sorted(by_crypto_day.keys())
            anchor_bars = by_crypto_day[sorted_days[-2]] if len(sorted_days) >= 2 else by_crypto_day[sorted_days[-1]]
            if len(anchor_bars) < 20 and len(sorted_days) >= 2:
                anchor_bars = by_crypto_day[sorted_days[-2]] + anchor_bars
            raw = [b["raw"] for b in anchor_bars]
            engine.calibrate_profile(raw, anchor_start=anchor_bars[0]["dt"], anchor_end=anchor_bars[-1]["dt"])
            logger.info(
                f"Calibrated FRVP for {symbol} (03:30 AM IST anchor, {len(raw)} 15m candles) "
                f"[{anchor_bars[0]['dt'].strftime('%Y-%m-%d %H:%M')} -> {anchor_bars[-1]['dt'].strftime('%Y-%m-%d %H:%M')}]."
            )
            return engine
    except Exception as e:
        logger.warning(f"{symbol} FRVP calibration error: {e}")

    default_price = 1500.0 if "ETH" in symbol.upper() else 58700.0
    return create_default_calibrated_engine(symbol=symbol, current_price=default_price, bin_size=resolved_bin)
