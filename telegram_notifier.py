import logging
import time
import requests
from requests.adapters import HTTPAdapter
import config

logger = logging.getLogger("TelegramNotifier")


class _IPv4HTTPAdapter(HTTPAdapter):
    """Forces IPv4 sockets so IPv4-only Docker containers don't hit [Errno 101] on Telegram IPv6."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["source_address"] = ("0.0.0.0", 0)
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


class TelegramNotifier:
    """
    Sends real-time trading alerts directly to a Telegram bot or channel.
    If credentials are not provided, it prints formatted banners to console.
    """

    def __init__(self, bot_token: str = None, chat_id: str = None, api_base: str = None):
        self.bot_token = bot_token or config.TELEGRAM_BOT_TOKEN
        raw_ids = str(chat_id or config.TELEGRAM_CHAT_ID or "")
        self.chat_ids = [cid.strip() for cid in raw_ids.split(",") if cid.strip()]
        self.chat_id = self.chat_ids[0] if self.chat_ids else ""
        self.api_base = (api_base or getattr(config, "TELEGRAM_API_BASE", "https://api.telegram.org")).rstrip("/")
        self.enabled = bool(self.bot_token and self.chat_ids)

        # Dedicated IPv4 session for first attempts + dual-stack fallback session
        self._ipv4_session = requests.Session()
        self._ipv4_session.mount("https://", _IPv4HTTPAdapter())
        self._ipv4_session.mount("http://", _IPv4HTTPAdapter())
        self._default_session = requests.Session()

        if not self.enabled:
            logger.info("Telegram notifications disabled (No Bot Token / Chat ID configured). Alerts will print directly to console.")

    def _redact(self, text: str) -> str:
        s = str(text)
        if self.bot_token:
            s = s.replace(self.bot_token, "***")
        return s

    def _post_with_retry(self, method: str, cid: str, timeout: int = 12, max_attempts: int = 3, **kwargs) -> bool:
        url = f"{self.api_base}/bot{self.bot_token}/{method}"
        last_err = None
        for attempt in range(max_attempts):
            # Prefer IPv4 on attempts 1-2 to bypass broken container IPv6; allow dual-stack fallback on final attempt
            session = self._ipv4_session if attempt < max_attempts - 1 else self._default_session
            if "files" in kwargs:
                for file_obj in kwargs["files"].values():
                    if hasattr(file_obj, "seek"):
                        file_obj.seek(0)
            try:
                res = session.post(url, timeout=timeout, **kwargs)
                if res.status_code == 200:
                    return True
                if res.status_code == 429 and attempt + 1 < max_attempts:
                    try:
                        retry_after = float(res.json().get("parameters", {}).get("retry_after", 1.5))
                    except Exception:
                        retry_after = 1.5
                    time.sleep(min(10.0, max(0.5, retry_after)))
                    continue
                logger.warning(
                    f"Telegram {method} to {cid} failed ({res.status_code}): {self._redact(res.text)}"
                )
                return False
            except requests.RequestException as e:
                last_err = e
                if attempt + 1 < max_attempts:
                    time.sleep(1.0 * (attempt + 1))
                    continue
        logger.error(f"Failed to deliver Telegram {method} to {cid}: {self._redact(last_err)}")
        return False

    def send_alert(self, title: str, message: str) -> bool:
        print(f"\n" + "-"*55)
        print(message)
        print("-"*55 + "\n", flush=True)

        if not self.enabled:
            return False

        ok = False
        for cid in self.chat_ids:
            if self._post_with_retry("sendMessage", cid, timeout=12, json={"chat_id": cid, "text": message}):
                ok = True
        return ok

    def send_document(self, file_path: str, caption: str = "") -> bool:
        if not self.enabled:
            return False

        ok = False
        for cid in self.chat_ids:
            try:
                with open(file_path, "rb") as f:
                    if self._post_with_retry(
                        "sendDocument",
                        cid,
                        timeout=30,
                        data={"chat_id": cid, "caption": caption},
                        files={"document": f},
                    ):
                        ok = True
            except OSError as e:
                logger.error(f"Failed to read document for Telegram {cid}: {self._redact(e)}")
        return ok
