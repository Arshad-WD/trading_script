import requests
import logging
import config

logger = logging.getLogger("TelegramNotifier")

class TelegramNotifier:
    """
    Sends real-time trading alerts directly to a Telegram bot or channel.
    If credentials are not provided, it prints formatted banners to console.
    """

    def __init__(self, bot_token: str = None, chat_id: str = None):
        self.bot_token = bot_token or config.TELEGRAM_BOT_TOKEN
        raw_ids = str(chat_id or config.TELEGRAM_CHAT_ID or "")
        self.chat_ids = [cid.strip() for cid in raw_ids.split(",") if cid.strip()]
        self.chat_id = self.chat_ids[0] if self.chat_ids else ""
        self.enabled = bool(self.bot_token and self.chat_ids)

        if not self.enabled:
            logger.info("Telegram notifications disabled (No Bot Token / Chat ID configured). Alerts will print directly to console.")

    def send_alert(self, title: str, message: str) -> bool:
        print(f"\n" + "-"*55)
        print(message)
        print("-"*55 + "\n", flush=True)

        if not self.enabled:
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        ok = False
        for cid in self.chat_ids:
            try:
                res = requests.post(url, json={"chat_id": cid, "text": message}, timeout=5)
                if res.status_code == 200:
                    ok = True
                else:
                    logger.warning(f"Telegram alert to {cid} failed ({res.status_code}): {res.text}")
            except Exception as e:
                logger.error(f"Failed to deliver Telegram alert to {cid}: {e}")
        return ok

    def send_document(self, file_path: str, caption: str = "") -> bool:
        if not self.enabled:
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendDocument"
        ok = False
        for cid in self.chat_ids:
            try:
                with open(file_path, "rb") as f:
                    res = requests.post(
                        url,
                        data={"chat_id": cid, "caption": caption},
                        files={"document": f},
                        timeout=30,
                    )
                    if res.status_code == 200:
                        ok = True
                    else:
                        logger.warning(f"Telegram document to {cid} failed ({res.status_code}): {res.text}")
            except Exception as e:
                logger.error(f"Failed to send Telegram document to {cid}: {e}")
        return ok
