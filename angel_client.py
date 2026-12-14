import logging
import threading
import time
import pyotp
from SmartApi.smartConnect import SmartConnect
import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AngelClient")

# Re-authenticate every 7 hours (JWT expires at ~8h; refresh a bit early)
JWT_REFRESH_INTERVAL_SECONDS = 7 * 3600

# Shared SmartAPI historical candle rate limiter (prevents startup/MTF 429 bursts)
_CANDLE_LOCK = threading.Lock()
_LAST_CANDLE_CALL_TS = 0.0
_CANDLE_MIN_INTERVAL_SEC = 0.65


def smartapi_get_candles(
    smart_api,
    params: dict,
    symbol: str = "",
    max_attempts: int = 5,
    min_interval: float = _CANDLE_MIN_INTERVAL_SEC,
):
    """
    Thread-safe, rate-limited wrapper around SmartAPI getCandleData().
    Serializes request spacing across FRVP calibration & MTF background threads
    and backs off cleanly on 'exceeding access rate' or transient errors.
    """
    global _LAST_CANDLE_CALL_TS
    if not smart_api:
        return None

    label = symbol or params.get("symboltoken", "UNKNOWN")
    for attempt in range(max_attempts):
        with _CANDLE_LOCK:
            now_m = time.monotonic()
            wait_s = _LAST_CANDLE_CALL_TS + min_interval - now_m
            if wait_s > 0:
                time.sleep(wait_s)
            _LAST_CANDLE_CALL_TS = time.monotonic()

        try:
            resp = smart_api.getCandleData(params)
            if isinstance(resp, dict) and resp.get("status") is True:
                return resp
            msg = str((resp or {}).get("message", "")).lower()
            if "exceeding access rate" in msg or "rate" in msg:
                backoff = min(6.0, 1.2 * (attempt + 1))
                with _CANDLE_LOCK:
                    _LAST_CANDLE_CALL_TS = max(_LAST_CANDLE_CALL_TS, time.monotonic() + backoff)
                logger.warning(
                    f"SmartAPI getCandleData rate-limited for {label} "
                    f"(attempt {attempt + 1}/{max_attempts}), retrying in {backoff:.1f}s."
                )
                continue
            return resp
        except Exception as e:
            err_l = str(e).lower()
            is_rate = ("exceeding access rate" in err_l) or ("access denied" in err_l)
            backoff = min(6.0, 1.2 * (attempt + 1))
            if attempt + 1 < max_attempts and (is_rate or "json" in err_l or "timeout" in err_l or "connection" in err_l):
                with _CANDLE_LOCK:
                    _LAST_CANDLE_CALL_TS = max(_LAST_CANDLE_CALL_TS, time.monotonic() + backoff)
                logger.warning(
                    f"SmartAPI getCandleData error for {label} "
                    f"(attempt {attempt + 1}/{max_attempts}): {e} — backing off {backoff:.1f}s."
                )
                continue
            logger.warning(
                f"SmartAPI getCandleData error for {label} "
                f"(attempt {attempt + 1}/{max_attempts}): {e}"
            )
            return None
    return None


class AngelClientManager:
    """
    Manages Angel One SmartAPI connection with:
      - Automated TOTP 2FA login
      - Background JWT auto-refresh every 7 hours (fix for silent data loss)
      - Thread-safe re-authentication
    """

    def __init__(self):
        self.api_key      = config.ANGEL_API_KEY
        self.client_code  = config.ANGEL_CLIENT_CODE
        self.pin          = config.ANGEL_PIN
        self.totp_secret  = config.ANGEL_TOTP_SECRET

        self.smart_api    = None
        self.jwt_token    = None
        self.refresh_token = None
        self.feed_token   = None
        self.user_profile = None

        self._auth_lock   = threading.Lock()
        self._refresh_thread: threading.Thread | None = None

        if self.api_key and self.client_code and self.pin and self.totp_secret:
            self._authenticate()
            self._start_auto_refresh()
        else:
            logger.warning("Angel One credentials incomplete in .env.")

    # ─── Authentication ───────────────────────────────────────────────────────

    def _authenticate(self) -> bool:
        """Generates dynamic TOTP and logs in to SmartAPI. Thread-safe."""
        with self._auth_lock:
            try:
                self.smart_api = SmartConnect(api_key=self.api_key)
                totp    = pyotp.TOTP(self.totp_secret).now()
                session = self.smart_api.generateSession(self.client_code, self.pin, totp)

                if session.get("status") is True:
                    data = session.get("data", {})
                    self.jwt_token     = data.get("jwtToken")
                    self.refresh_token = data.get("refreshToken")
                    self.feed_token    = data.get("feedToken")
                    self.user_profile  = data
                    logger.info(
                        f"Authenticated with Angel One SmartAPI "
                        f"(User: {data.get('name')})"
                    )
                    return True
                else:
                    logger.error(
                        f"Angel One authentication failed: {session.get('message')}"
                    )
                    return False
            except Exception as e:
                logger.error(f"Error during Angel One login: {e}")
                return False

    def _start_auto_refresh(self):
        """Launches a daemon thread to refresh JWT before it expires."""
        self._refresh_thread = threading.Thread(
            target=self._refresh_loop,
            daemon=True,
            name="AngelJWTRefresh"
        )
        self._refresh_thread.start()
        logger.info(
            f"JWT auto-refresh scheduled every "
            f"{JWT_REFRESH_INTERVAL_SECONDS // 3600}h."
        )

    def _refresh_loop(self):
        """Sleeps for the refresh interval then re-authenticates silently."""
        while True:
            time.sleep(JWT_REFRESH_INTERVAL_SECONDS)
            logger.info("JWT refresh interval reached — re-authenticating…")
            success = self._authenticate()
            if success:
                logger.info("JWT refreshed successfully.")
            else:
                logger.warning(
                    "JWT refresh failed — will retry in 5 minutes."
                )
                time.sleep(300)   # Retry in 5 min on failure

    # ─── Status ───────────────────────────────────────────────────────────────

    def is_connected(self) -> bool:
        return bool(self.smart_api and self.jwt_token)

    # ─── Market data ──────────────────────────────────────────────────────────

    def get_market_data(self, mode: str = "FULL", exchange_tokens: dict = None) -> list:
        """Fetches live market data (OHLC, LTP, Volume, Depth)."""
        if not self.is_connected():
            if not self._authenticate():
                return []

        if exchange_tokens is None:
            exchange_tokens = {}
            for key in ("NIFTY_SPOT", "BANKNIFTY_SPOT", "FINNIFTY_SPOT", "SENSEX_SPOT",
                        "NIFTY_FUT", "BANKNIFTY_FUT", "FINNIFTY_FUT", "SENSEX_FUT",
                        "CRUDEOIL_FUT", "GOLD_FUT"):
                spec = config.ANGEL_TOKENS.get(key)
                if spec and spec.get("token"):
                    exchange_tokens.setdefault(spec["exchange"], []).append(spec["token"])

        try:
            data = self.smart_api.getMarketData(
                mode=mode, exchangeTokens=exchange_tokens
            )
            if data and data.get("status") is True:
                return data.get("data", {}).get("fetched", [])
            # Possible expired token — force re-auth next call
            if data and "token" in str(data.get("message", "")).lower():
                logger.warning("Token error detected — forcing re-auth.")
                self.jwt_token = None
            return []
        except Exception:
            return []

    def get_spot_and_futures(self) -> dict:
        """Returns processed data for Nifty Spot, BankNifty Spot, and Nifty Futures."""
        quotes = self.get_market_data()
        result = {}
        for q in quotes:
            token = q.get("symbolToken")
            result[token] = {
                "symbol":         q.get("tradingSymbol"),
                "token":          token,
                "exchange":       q.get("exchange"),
                "ltp":            float(q.get("ltp", 0.0)),
                "open":           float(q.get("open", 0.0)),
                "high":           float(q.get("high", 0.0)),
                "low":            float(q.get("low", 0.0)),
                "close":          float(q.get("close", 0.0)),
                "percent_change": float(q.get("percentChange", 0.0)),
                "volume":         int(q.get("tradeVolume", 0)),
                "oi":             int(q.get("opnInterest", 0)),
                "avg_price":      float(q.get("avgPrice", 0.0)),
                "depth":          q.get("depth", {}),
            }
        return result
