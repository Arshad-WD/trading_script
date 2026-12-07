"""
instrument_manager.py
─────────────────────
Auto-detects near-month Nifty, BankNifty & MCX Crude Oil Futures tokens.
Uses Angel One OpenAPIScripMaster (24h local cache) for dynamic rollover,
with instant local instruments_cache.json and safe fallback tokens.
"""

import json
import logging
import urllib.request
from pathlib import Path
from datetime import datetime, date
from typing import Optional

logger = logging.getLogger("InstrumentManager")
try:
    import logzero
    logzero.logger.setLevel(logging.WARNING)
except Exception:
    pass

CACHE_FILE = Path(__file__).parent / "instruments_cache.json"
SCRIP_MASTER_CACHE = Path(__file__).parent / "logs" / "scrip_master.json"
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

# ─── Verified Active Fallback Tokens ──────────────────────────────────────────
FALLBACK_TOKEN           = "58875"
FALLBACK_SYMBOL          = "NIFTY29DEC26FUT"
FALLBACK_EXPIRY          = "2026-12-29"

FALLBACK_BN_TOKEN        = "58872"
FALLBACK_BN_SYMBOL       = "BANKNIFTY29DEC26FUT"
FALLBACK_BN_EXPIRY       = "2026-12-29"

FALLBACK_CRUDE_TOKEN     = "576264"
FALLBACK_CRUDE_SYMBOL    = "CRUDEOIL18DEC26FUT"
FALLBACK_CRUDE_EXPIRY    = "2026-12-18"


def _parse_expiry(expiry_str: str) -> Optional[date]:
    """Parse expiry date from Angel One format: '28NOV2026' or '2026-11-28'."""
    for fmt in ("%d%b%Y", "%Y-%m-%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(expiry_str.strip().upper(), fmt).date()
        except (ValueError, AttributeError):
            continue
    return None


def _load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_cache(data: dict):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
    except Exception as e:
        logger.debug(f"Failed to save instruments cache: {e}")


def _load_scrip_master(max_age_hours: int = 24) -> list:
    """Loads Angel One OpenAPIScripMaster from 24h cache or downloads fresh."""
    try:
        if SCRIP_MASTER_CACHE.exists():
            mtime = datetime.fromtimestamp(SCRIP_MASTER_CACHE.stat().st_mtime)
            if (datetime.now() - mtime).total_seconds() < max_age_hours * 3600:
                with open(SCRIP_MASTER_CACHE, "r", encoding="utf-8") as f:
                    return json.load(f)

        SCRIP_MASTER_CACHE.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(SCRIP_MASTER_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
        # Filter to only NFO/MCX futures to keep local cache tiny & fast
        filtered = [
            row for row in data
            if row.get("exch_seg") in ("NFO", "MCX")
            and row.get("instrumenttype") in ("FUTIDX", "FUTCOM")
            and row.get("name") in ("NIFTY", "BANKNIFTY", "CRUDEOIL")
        ]
        with open(SCRIP_MASTER_CACHE, "w", encoding="utf-8") as f:
            json.dump(filtered, f)
        return filtered
    except Exception as e:
        logger.debug(f"ScripMaster fetch skipped/failed: {e}")
        return []


def _find_near_month_from_master(name: str, exch_seg: str, inst_type: str) -> Optional[dict]:
    """Finds the nearest active futures contract >= today from ScripMaster."""
    today = date.today()
    master = _load_scrip_master()
    if not master:
        return None
    candidates = []
    for row in master:
        if row.get("name") == name and row.get("exch_seg") == exch_seg and row.get("instrumenttype") == inst_type:
            exp_dt = _parse_expiry(row.get("expiry", ""))
            if exp_dt and exp_dt >= today:
                candidates.append((exp_dt, row))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    best_exp, best_row = candidates[0]
    return {
        "token": str(best_row["token"]),
        "symbol": best_row["symbol"],
        "expiry": best_exp.isoformat(),
        "exchange": exch_seg,
    }


def fetch_near_month_nifty_fut(smart_api=None) -> dict:
    today = date.today()
    cache = _load_cache().get("NIFTY_FUT")
    if cache and cache.get("expiry"):
        cached_exp = _parse_expiry(cache["expiry"])
        if cached_exp and cached_exp >= today:
            return cache
    live = _find_near_month_from_master("NIFTY", "NFO", "FUTIDX")
    if live:
        return live
    return {"token": FALLBACK_TOKEN, "symbol": FALLBACK_SYMBOL, "expiry": FALLBACK_EXPIRY, "exchange": "NFO"}


def fetch_near_month_banknifty_fut(smart_api=None) -> dict:
    today = date.today()
    cache = _load_cache().get("BANKNIFTY_FUT")
    if cache and cache.get("expiry"):
        cached_exp = _parse_expiry(cache["expiry"])
        if cached_exp and cached_exp >= today:
            return cache
    live = _find_near_month_from_master("BANKNIFTY", "NFO", "FUTIDX")
    if live:
        return live
    return {"token": FALLBACK_BN_TOKEN, "symbol": FALLBACK_BN_SYMBOL, "expiry": FALLBACK_BN_EXPIRY, "exchange": "NFO"}


def fetch_near_month_crude_fut(smart_api=None) -> dict:
    today = date.today()
    cache = _load_cache().get("CRUDEOIL_FUT")
    if cache and cache.get("expiry"):
        cached_exp = _parse_expiry(cache["expiry"])
        if cached_exp and cached_exp >= today:
            return cache
    live = _find_near_month_from_master("CRUDEOIL", "MCX", "FUTCOM")
    if live:
        return live
    return {"token": FALLBACK_CRUDE_TOKEN, "symbol": FALLBACK_CRUDE_SYMBOL, "expiry": FALLBACK_CRUDE_EXPIRY, "exchange": "MCX"}


def update_config_tokens(smart_api=None) -> dict:
    """
    Fetches near-month Nifty, BankNifty & Crude Oil Futures tokens and hot-patches config.ANGEL_TOKENS.
    """
    import config

    resolved_nifty = fetch_near_month_nifty_fut(smart_api=smart_api)
    config.ANGEL_TOKENS["NIFTY_FUT"] = {
        "exchange": "NFO",
        "token":    resolved_nifty["token"],
        "symbol":   resolved_nifty["symbol"],
    }

    resolved_bn = fetch_near_month_banknifty_fut(smart_api=smart_api)
    config.ANGEL_TOKENS["BANKNIFTY_FUT"] = {
        "exchange": "NFO",
        "token":    resolved_bn["token"],
        "symbol":   resolved_bn["symbol"],
    }

    resolved_crude = fetch_near_month_crude_fut(smart_api=smart_api)
    config.ANGEL_TOKENS["CRUDEOIL_FUT"] = {
        "exchange": "MCX",
        "token":    resolved_crude["token"],
        "symbol":   resolved_crude["symbol"],
    }

    _save_cache({
        "NIFTY_FUT": resolved_nifty,
        "BANKNIFTY_FUT": resolved_bn,
        "CRUDEOIL_FUT": resolved_crude,
    })

    return {
        "NIFTY_FUT": resolved_nifty,
        "BANKNIFTY_FUT": resolved_bn,
        "CRUDEOIL_FUT": resolved_crude,
    }


if __name__ == "__main__":
    print(update_config_tokens())
