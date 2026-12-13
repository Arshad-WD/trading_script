"""
live_trade_tracker.py
─────────────────────
Tracks active live/simulated setups tick-by-tick and dispatches real-time
Satyam Sharma Steps 11–13 management alerts:
  - Step 12: 50% profit booking at TP1 (>= 1:2 R:R) + immediate SL shift to CTC (Breakeven)
  - Step 13: Runner management via Cumulative Delta (CVD) — exits runner if CVD flips
             against the trade before CTC is hit, or closes full at TP2 / SL.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional


@dataclass
class ActiveTrade:
    symbol: str
    direction: str          # "LONG" or "SHORT"
    entry: float
    sl: float
    tp1: float
    tp2: float
    opened_at: datetime
    initial_risk: float = 0.0
    be_armed: bool = False
    tp1_hit: bool = False
    runner_cum_delta: float = 0.0
    runner_vol_seen: float = 0.0


class LiveTradeTracker:
    """Monitors active trades per symbol and fires Telegram lifecycle alerts."""

    def __init__(self):
        self.active_trades: Dict[str, ActiveTrade] = {}

    def register_signal(self, signal: dict, timestamp: Optional[datetime] = None) -> None:
        """Registers a new triggered setup for live Step 12/13 trailing."""
        sym = signal["symbol"].upper()
        if sym in self.active_trades:
            return  # Already tracking an open position on this symbol

        entry_f = float(signal["entry"])
        sl_f = float(signal["stop_loss"])
        self.active_trades[sym] = ActiveTrade(
            symbol=sym,
            direction=signal["direction"],
            entry=entry_f,
            sl=sl_f,
            tp1=float(signal["target_1"]),
            tp2=float(signal["target_2"]),
            opened_at=timestamp or datetime.now(),
            initial_risk=abs(entry_f - sl_f),
        )

    def on_tick(
        self,
        symbol: str,
        price: float,
        timestamp: datetime,
        inc_vol: float = 0.0,
        side: str = "BUY",
        notifier=None,
    ) -> Optional[dict]:
        """Evaluates SL, pre-TP1 +0.85R Breakeven lock, TP1->CTC, TP2, and Step 13 CVD-flip runner exit."""
        sym = symbol.upper()
        trade = self.active_trades.get(sym)
        if not trade or price <= 0:
            return None

        signed_delta = inc_vol if side == "BUY" else -inc_vol
        risk = trade.initial_risk if trade.initial_risk > 0 else abs(trade.entry - trade.sl)

        if trade.direction == "LONG":
            if not trade.tp1_hit:
                if price <= trade.sl:
                    outcome = "BE_EXIT" if (trade.be_armed and price >= trade.entry) else "LOSS_SL"
                    pts = round(trade.sl - trade.entry, 2)
                    return self._close(sym, outcome, price, pts, timestamp, notifier)
                if price >= trade.tp1:
                    trade.tp1_hit = True
                    trade.sl = trade.entry  # Step 12: Shift SL to CTC
                    trade.runner_cum_delta = max(0.0, signed_delta)
                    trade.runner_vol_seen = max(0.0, inc_vol)
                    self._notify_tp1_ctc(trade, price, notifier)
                    if price >= trade.tp2:
                        pts = round(0.5 * (trade.tp1 - trade.entry) + 0.5 * (trade.tp2 - trade.entry), 2)
                        return self._close(sym, "WIN_TP2", price, pts, timestamp, notifier)
                elif not trade.be_armed and risk > 0 and price >= trade.entry + 0.85 * risk:
                    trade.be_armed = True
                    trade.sl = max(trade.sl, round(trade.entry + 0.05 * risk, 2))
                    self._notify_breakeven(trade, price, notifier)
            else:
                trade.runner_cum_delta += signed_delta
                trade.runner_vol_seen += max(0.0, inc_vol)
                if price >= trade.tp2:
                    pts = round(0.5 * (trade.tp1 - trade.entry) + 0.5 * (trade.tp2 - trade.entry), 2)
                    return self._close(sym, "WIN_TP2", price, pts, timestamp, notifier)
                if price <= trade.sl:
                    pts = round(0.5 * (trade.tp1 - trade.entry), 2)
                    return self._close(sym, "WIN_TP1_CTC", price, pts, timestamp, notifier)
                # Step 13: Exit runner if CVD flips sharply bearish below TP1
                if trade.runner_vol_seen > 0 and trade.runner_cum_delta < -0.25 * trade.runner_vol_seen and price < trade.tp1:
                    pts = round(0.5 * (trade.tp1 - trade.entry) + 0.5 * max(0.0, price - trade.entry), 2)
                    return self._close(sym, "WIN_CVD_EXIT", price, pts, timestamp, notifier)
        else:  # SHORT
            if not trade.tp1_hit:
                if price >= trade.sl:
                    outcome = "BE_EXIT" if (trade.be_armed and price <= trade.entry) else "LOSS_SL"
                    pts = round(trade.entry - trade.sl, 2)
                    return self._close(sym, outcome, price, pts, timestamp, notifier)
                if price <= trade.tp1:
                    trade.tp1_hit = True
                    trade.sl = trade.entry  # Step 12: Shift SL to CTC
                    trade.runner_cum_delta = min(0.0, signed_delta)
                    trade.runner_vol_seen = max(0.0, inc_vol)
                    self._notify_tp1_ctc(trade, price, notifier)
                    if price <= trade.tp2:
                        pts = round(0.5 * (trade.entry - trade.tp1) + 0.5 * (trade.entry - trade.tp2), 2)
                        return self._close(sym, "WIN_TP2", price, pts, timestamp, notifier)
                elif not trade.be_armed and risk > 0 and price <= trade.entry - 0.85 * risk:
                    trade.be_armed = True
                    trade.sl = min(trade.sl, round(trade.entry - 0.05 * risk, 2))
                    self._notify_breakeven(trade, price, notifier)
            else:
                trade.runner_cum_delta += signed_delta
                trade.runner_vol_seen += max(0.0, inc_vol)
                if price <= trade.tp2:
                    pts = round(0.5 * (trade.entry - trade.tp1) + 0.5 * (trade.entry - trade.tp2), 2)
                    return self._close(sym, "WIN_TP2", price, pts, timestamp, notifier)
                if price >= trade.sl:
                    pts = round(0.5 * (trade.entry - trade.tp1), 2)
                    return self._close(sym, "WIN_TP1_CTC", price, pts, timestamp, notifier)
                # Step 13: Exit runner if CVD flips sharply bullish above TP1
                if trade.runner_vol_seen > 0 and trade.runner_cum_delta > 0.25 * trade.runner_vol_seen and price > trade.tp1:
                    pts = round(0.5 * (trade.entry - trade.tp1) + 0.5 * max(0.0, trade.entry - price), 2)
                    return self._close(sym, "WIN_CVD_EXIT", price, pts, timestamp, notifier)

        return None

    def _notify_breakeven(self, trade: ActiveTrade, price: float, notifier) -> None:
        msg = (
            f"🛡️ BREAKEVEN ARMED (+0.85R) ({trade.symbol})\n"
            f"Direction : {trade.direction}\n"
            f"Entry     : {trade.entry:.2f} | Current: {price:.2f}\n"
            f"New SL    : {trade.sl:.2f} (Protected against reversal before TP1 {trade.tp1:.2f})"
        )
        if notifier:
            notifier.send_alert(f"BE LOCKED ({trade.symbol})", msg)

    def _notify_tp1_ctc(self, trade: ActiveTrade, price: float, notifier) -> None:
        msg = (
            f"🎯 STEP 12: TP1 HIT — BOOK 50% & MOVE SL TO CTC ({trade.symbol})\n"
            f"Direction : {trade.direction}\n"
            f"Entry     : {trade.entry:.2f}\n"
            f"TP1 Hit   : {price:.2f} (Target: {trade.tp1:.2f})\n"
            f"Action    : Book 50% profit NOW & shift SL to Cost-to-Cost ({trade.entry:.2f}).\n"
            f"Step 13   : Holding 50% runner toward TP2 ({trade.tp2:.2f}) while CVD stays favorable."
        )
        if notifier:
            notifier.send_alert(f"TP1 HIT -> CTC ({trade.symbol})", msg)

    def _close(
        self,
        sym: str,
        outcome: str,
        exit_price: float,
        pts: float,
        timestamp: datetime,
        notifier=None,
    ) -> dict:
        trade = self.active_trades.pop(sym)
        icon = "✅" if pts >= 0 else "❌"
        msg = (
            f"{icon} TRADE CLOSED — {outcome} ({sym})\n"
            f"Direction  : {trade.direction}\n"
            f"Entry      : {trade.entry:.2f}\n"
            f"Exit Price : {exit_price:.2f}\n"
            f"Net Points : {pts:+.2f} pts"
        )
        if notifier:
            notifier.send_alert(f"TRADE EXIT: {outcome} ({sym})", msg)
        return {
            "symbol": sym,
            "outcome": outcome,
            "exit_price": exit_price,
            "pts": round(pts, 2),
            "closed_at": timestamp,
        }
