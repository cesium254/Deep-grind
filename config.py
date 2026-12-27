import os
from zoneinfo import ZoneInfo

BOT_VERSION = "1.8"
KYIV_TZ = ZoneInfo("Europe/Kyiv")

BASE_URL = "https://senkuro.com"
GRAPHQL_URL = "https://api.senkuro.com/graphql"
APP_ID = "4026531840100"
APP_VERSION = "261226"
MAIN_USER = "cesium254"

URLS = {
    "home": f"{BASE_URL}/",
    "main_profile": f"{BASE_URL}/users/{MAIN_USER}",
    "contest": f"{BASE_URL}/contests/pending-cards",
    "forge_craft": f"{BASE_URL}/forge",
    "forge_split": f"{BASE_URL}/forge/split",
    "hardcore_pack": f"{BASE_URL}/packs/for-hardcore-gamers",
    "cards_settings": f"{BASE_URL}/settings/cards",
    "manhua": f"{BASE_URL}/browse/manga/types/manhua",
    "manhua_latest": f"{BASE_URL}/browse/manga/order_by/last_chapter_at/types/manhua",
    "manhua_chapters": f"{BASE_URL}/browse/manga/order_by/chapters/types/manhua",
    "latest_manga": f"{BASE_URL}/browse/manga/order_by/last_chapter_at",
    "team_sub": f"{BASE_URL}/teams/unnamed_manga",
    "tg_channel": "https://t.me/s/senkuro",
}

# Active window (Kyiv time)
ACTIVE_START_HOUR = 7
ACTIVE_END_HOUR = 21
DAILY_REPORT_HOUR = 20
DAILY_REPORT_MINUTE = 30

# Session & sync limits
MAX_SESSION_SECONDS = 4 * 3600 + 10 * 60  # 4h 10m graceful shutdown before 4.5h cap
DB_SYNC_INTERVAL_SECONDS = 120  # Commit & push DB every 2 minutes
FIRST_LOGIN_TIMEOUT_MS = 120_000  # 2 minutes for initial login

# Farming rules
DROP_COOLDOWN_SECONDS = 3 * 3600 + 120  # 3h 02m (handles site 58->59m rounding quirk)
TITLE_FINISHED_COOLDOWN_SECONDS = 12 * 3600  # 12h cooldown on finished manga
CHAPTERS_PER_DROP = 16  # Read 15-16 chapters so card reliably drops on ch. 16
DAILY_DROPS_MIN = 4
DAILY_DROPS_MAX = 5
FORGE_DAILY_LIMIT = 5
HARDCORE_PACK_COST = 480

# Trading rules
TRADE_MIN_LEVEL = 5
TRADE_MAX_ACCOUNTS_PER_SUNDAY = 2

# Ranks ordered highest to lowest
RANK_ORDER = ["R", "S", "A", "B", "C", "D", "F"]
RANK_EMOJI = {
    "R": "💎 R",
    "S": "🟥 S",
    "A": "🟧 A",
    "B": "🟪 B",
    "C": "🟦 C",
    "D": "🟩 D",
    "F": "⬜ F",
}
CRAFTABLE_RANKS = ["F", "D", "C", "B", "A"]  # Craft up to S, never craft S

# Environment variables
TELEGRAM_BOT_KEY = os.environ.get("TELEGRAM_BOT_KEY", "").strip()
TELEGRAM_USER_ID = os.environ.get("TELEGRAM_USER_ID", "").strip()
PASS_FOR_ACC = os.environ.get("PASS_FOR_ACC", "").strip()
STATE_DIR = os.environ.get("STATE_DIR", "state_db")
EVENT_NAME = os.environ.get("EVENT_NAME", "").strip()


def parse_accounts(raw_secret: str | None = None) -> list[dict]:
    """Parse PASS_FOR_ACC lines formatted as email:password."""
    source = PASS_FOR_ACC if raw_secret is None else raw_secret
    accounts = []
    for raw_line in source.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        email, password = line.split(":", 1)
        email = email.strip()
        password = password.strip()
        if email and password:
            idx = len(accounts) + 1
            accounts.append({
                "index": idx,
                "key": f"acc_{idx}",
                "email": email,
                "password": password,
            })
    return accounts
