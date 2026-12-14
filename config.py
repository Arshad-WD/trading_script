import os
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Angel One SmartAPI Credentials (100% Free Live Feed)
ANGEL_API_KEY = os.getenv("ANGEL_API_KEY", "")
ANGEL_CLIENT_CODE = os.getenv("ANGEL_CLIENT_CODE", "")
ANGEL_PIN = os.getenv("ANGEL_PIN", "")
ANGEL_TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET", "")

# DhanHQ Credentials (Backup)
DHAN_CLIENT_ID = os.getenv("DHAN_CLIENT_ID", "")
DHAN_ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN", "")

# Telegram Alerts Configuration
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TELEGRAM_API_BASE = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")

# Whale & Iceberg detection thresholds
WHALE_VOLUME_THRESHOLD = int(os.getenv("WHALE_VOLUME_THRESHOLD", 50000))
ABSORPTION_PRICE_POINTS = float(os.getenv("ABSORPTION_PRICE_POINTS", 5.0))
EVALUATION_WINDOW_SECONDS = int(os.getenv("EVALUATION_WINDOW_SECONDS", 20))

# Angel One Instrument Tokens
# Spot indices & Futures
ANGEL_TOKENS = {
    "NIFTY_SPOT":    {"exchange": "NSE", "token": "99926000", "symbol": "Nifty 50"},
    "BANKNIFTY_SPOT": {"exchange": "NSE", "token": "99926009", "symbol": "Nifty Bank"},
    "FINNIFTY_SPOT": {"exchange": "NSE", "token": "99926037", "symbol": "Nifty Fin Service"},
    "SENSEX_SPOT":   {"exchange": "BSE", "token": "99919000", "symbol": "SENSEX"},
    # Near-month Futures with real Volume and Open Interest (auto-rolled by instrument_manager)
    "NIFTY_FUT":     {"exchange": "NFO", "token": "58875",   "symbol": "NIFTY29DEC26FUT"},
    "BANKNIFTY_FUT": {"exchange": "NFO", "token": "58872",   "symbol": "BANKNIFTY29DEC26FUT"},
    "FINNIFTY_FUT":  {"exchange": "NFO", "token": "58873",   "symbol": "FINNIFTY29DEC26FUT"},
    "SENSEX_FUT":    {"exchange": "BFO", "token": "1145756", "symbol": "SENSEX26DECFUT"},
    # MCX Commodity Futures (active 09:00 AM - 11:30 PM IST)
    "CRUDEOIL_FUT":  {"exchange": "MCX", "token": "576264",  "symbol": "CRUDEOIL18DEC26FUT"},
    "GOLD_FUT":      {"exchange": "MCX", "token": "578779",  "symbol": "GOLDM05JAN27FUT"},
}

# Asset specific whale thresholds
ASSET_CONFIGS = {
    "NIFTY": {
        "whale_volume": 50000,
        "absorption_points": 5.0,
        "sl_points": 8.0,
        "lot_size": 25,
        "exchange": "NFO"
    },
    "BANKNIFTY": {
        "whale_volume": 30000,
        "absorption_points": 25.0,
        "sl_points": 40.0,
        "lot_size": 15,
        "exchange": "NFO"
    },
    "FINNIFTY": {
        "whale_volume": 10000,
        "absorption_points": 12.5,
        "sl_points": 20.0,
        "lot_size": 60,
        "exchange": "NFO"
    },
    "SENSEX": {
        "whale_volume": 15000,
        "absorption_points": 32.5,
        "sl_points": 50.0,
        "lot_size": 20,
        "exchange": "BFO"
    },
    "CRUDEOIL": {
        "whale_volume": 100,       # Institutional volume in MCX contracts
        "absorption_points": 4.0,   # 4 points absorption on Crude (₹400/lot)
        "sl_points": 15.0,          # Standard intraday SL: 15 points
        "lot_size": 100,            # 100 barrels per lot
        "exchange": "MCX"
    },
    "GOLD": {
        "whale_volume": 250,       # Institutional volume in MCX GoldM (100g)
        "absorption_points": 250.0,
        "sl_points": 375.0,
        "lot_size": 10,             # 100g GOLDM = ₹10 profit/loss per 1 pt move
        "exchange": "MCX"
    },
    "BTCUSDT": {
        "whale_volume": 15,         # 15 BTC (~$880k+ sweep/block)
        "absorption_points": 120.0, # ~$120 tight range during absorption
        "sl_points": 450.0,         # Structural SL (~0.75% of price / outer LVN)
        "lot_size": 1,              # 1 BTC spot / futures unit
        "exchange": "BINANCE"
    },
    "ETHUSDT": {
        "whale_volume": 150,        # 150 ETH sweep/block
        "absorption_points": 6.0,   # $6 range during absorption
        "sl_points": 15.0,
        "lot_size": 1,
        "exchange": "BINANCE"
    }
}
