# Institutional Order Flow & Volume Profile Trading Engine

A production-grade Python algorithmic trading intelligence and tape-reading system designed for **Nifty 50**, **Bank Nifty**, and **MCX Crude Oil Futures**.

Built on **Auction Market Theory (AMT)** and the **Institutional Orderflow Playbook SOP (by Satyam Sharma)**, integrating real-time tick-by-tick feeds via **Angel One SmartAPI (Free WebSocket Feed)** with automated TOTP login, auto-expiring futures rollover, and instant Telegram alerts.

---

## Core Trading Philosophy: Context Precedes Orderflow

> **"Volume Profile provides location context; Footprint provides execution timing. Orderflow without location context is purely random noise."**

### Strict Operating Discipline (The Waiting Rule)
Retail traders often stare at footprint charts all day and take delta divergence trades in the middle of value areas, getting chopped up. This engine enforces the **Strict Waiting Rule**:
1. **Morning Calibration (09:15 – 09:21 AM):** Anchors Fixed Range Volume Profile (FRVP) from the previous trading day's start to 09:21 AM on 3-minute candles.
2. **Mark Low Volume Nodes (LVNs):** Identifies unfair price zones, structural depressions (volume $\le 45\%$ of surrounding peaks), and profile shape (`B-Shape`, `P-Shape`, `b-Shape`, `D-Shape`).
3. **Passive Monitoring:** Outside marked LVNs, footprint and orderflow evaluations are strictly **STANDBY / OFF**. Zero spurious alerts.
4. **Physical LVN Tap & Rejection:** When price reaches a marked LVN line, the engine activates micro-structural orderflow inspection to confirm the trade.

---

## Strategy Pillars & Modules

### 1. Fixed Range Volume Profile & LVN Engine (`frvp_lvn_engine.py`)
- **Calibration Settings:**
  - Nifty Block Size: 2.5 pts (Row layout: Tick Per Row, Row size: 40).
  - MCX Crude Oil Block Size: 2.0 pts.
- **Micro-Structure Rejection Criteria at LVN Tap:**
  - **Absorption:** Aggressive market orders failing to push through passive limit block orders at the LVN.
  - **Delta Divergence / Confirmation:** Contrasting delta slope at new price extremes, or $+ve$ delta on bounce / $-ve$ delta on rejection.
  - **Diagonal Imbalance:** $\ge 300\%$ (3.0x) diagonal cross-ratio bid/ask imbalance away from the node.
  - **Finished Auction:** Zero print on extreme ask (Buy rejection) or extreme bid (Sell rejection) confirming complete buyer/seller exhaustion.
- **Asymmetric Risk Management:**
  - **Stop-Loss:** Strictly 1–2 ticks beyond the outer boundary of the LVN zone.
  - **Target 1 (Primary Magnet):** Point of Control (POC) of the profile anchor range.
  - **Target 2 (Macro Target):** Opposing High Volume Node (HVN) or Value Area boundary (VAH/VAL).
  - **Typical R:R:** 1:3 to 1:6+.

### 2. Multi-Asset Live WebSocket Feed (`websocket_feed.py`)
- Real-time tick-by-tick streaming via Angel One SmartWebSocket v2 (`MODE_SNAP_QUOTE`).
- Subscribes simultaneously to:
  - `99926000`: Nifty 50 Spot (NSE)
  - `99926009`: BankNifty Spot (NSE)
  - Near-Month Nifty Futures (NFO) — dynamically resolved
  - MCX Crude Oil Futures (MCX) — dynamically resolved
- Automatic reconnect watchdog with zero-latency heartbeat monitoring.

### 3. Multi-Asset Market Hours Engine (`market_hours.py`)
- **NSE Equity & F&O:** 09:15 AM – 03:30 PM IST (Flags Opening Noise 09:15–09:20 and Lunch Chop 11:30–01:30).
- **MCX Commodities:** 09:00 AM – 11:30 PM IST (Allows full evening trading on Crude Oil).

### 4. Dynamic Instrument Manager & Local Cache (`instrument_manager.py`)
- Auto-resolves near-month active contract tokens on Angel One SmartAPI.
- Implements sub-50ms local caching in `instruments_cache.json` with fallback tokens to prevent API startup delays.

### 5. Institutional Confluence & Scoring Engine (`confluence_engine.py`)
- Evaluates setups across 6 weighted institutional factors (0 to 100 points):
  - LVN / Key Wall Proximity: 25 Pts
  - Orderflow Whale Absorption: 25 Pts
  - VWAP Band Stretch / Mean Reversion: 25 Pts
  - BankNifty Lead-Lag Alignment: 25 Pts
  - Higher Timeframe (15M) Macro Trend Alignment: +15 Bonus / -20 Penalty
  - Time-of-Day Filter: -15 Penalty during low-volume chop
- Only triggers alerts when Score $\ge 75$ (**A+ Grade Institutional Setup**).

### 6. Intraday VWAP & Lead-Lag Monitor (`vwap_tracker.py`, `lead_lag_monitor.py`)
- Multi-asset intraday VWAP with $\pm 1\sigma$ and $\pm 2\sigma$ standard deviation bands.
- Detects BankNifty momentum leading Nifty 50 for early breakout and reversal confirmation.

### 7. Instant Telegram Dispatcher (`telegram_notifier.py`)
- Formatted institutional alerts with exact Entry, SL, TP1 (POC), TP2 (HVN), Risk/Reward ratio, and verified orderflow confirmations sent directly to Telegram bot `@JenixYtBot`.

---

## How to Run

### 1-Click Launch (For Windows / Non-Coders)
Simply double-click:
```
start.bat
```
The script will automatically verify Python, set up the virtual environment, install dependencies, and connect to live market data.

### Manual Commands
```powershell
# 1. Live Multi-Asset Feed (Angel One SmartAPI)
.\venv\Scripts\python.exe main.py --broker angel

# 2. High-Fidelity Simulation Mode
.\venv\Scripts\python.exe main.py --simulate

# 3. Backtest Historical Signals
.\venv\Scripts\python.exe main.py --backtest --last 20 --show-trades
```
