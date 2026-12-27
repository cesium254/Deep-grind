import re
from datetime import datetime, timedelta, timezone
import requests

from config import URLS
from crypto_db import log

OUTAGE_KEYWORDS = [
    "техработ",
    "техническ",
    "не работает",
    "лежит",
    "упал",
    "проблем",
    "ошибк",
    "исправляем",
    "чиним",
    "недоступ",
    "maintenance",
    "ddos",
    "сбой",
]


def check_senkuro_outage(hours_back: int = 6) -> tuple[bool, str]:
    """
    Inspects https://t.me/s/senkuro public channel preview for recent outage posts.
    Returns (is_outage, summary_snippet).
    """
    try:
        r = requests.get(
            URLS["tg_channel"],
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
            timeout=15,
        )
        if r.status_code != 200:
            return False, ""

        html = r.text
        # Extract message blocks with datetime and text
        blocks = re.findall(
            r'datetime="([^"]+)"[^>]*>.*?<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
            html,
            flags=re.DOTALL,
        )
        # Also match reverse order (text before time)
        if not blocks:
            texts = re.findall(
                r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
                html,
                flags=re.DOTALL,
            )
            times = re.findall(r'datetime="([^"]+)"', html)
            blocks = list(zip(times[-len(texts):], texts))

        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours_back)
        for dt_str, raw_text in reversed(blocks[-8:]):
            try:
                post_dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
            except Exception:
                continue
            if post_dt < cutoff:
                continue
            clean = re.sub(r"<[^>]+>", " ", raw_text)
            clean = re.sub(r"\s+", " ", clean).strip()
            low = clean.lower()
            if any(kw in low for kw in OUTAGE_KEYWORDS):
                log(f"Detected Senkuro outage announcement in t.me/senkuro: {clean[:200]}", "WARN")
                return True, clean[:350]
        return False, ""
    except Exception as e:
        log(f"Failed to check t.me/senkuro: {e}", "WARN")
        return False, ""
