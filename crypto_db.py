import base64
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from config import KYIV_TZ, PASS_FOR_ACC, STATE_DIR, TELEGRAM_BOT_KEY

STATE_PATH = Path(STATE_DIR)
STATE_FILE = STATE_PATH / "state.json"
SESSIONS_FILE = STATE_PATH / "sessions.enc"
LOGS_DIR = STATE_PATH / "logs"
LATEST_LOG = LOGS_DIR / "latest.log"
ERROR_LOG = LOGS_DIR / "errors.log"

_db_lock = threading.RLock()
_secrets_to_redact: list[str] = []


def _init_redaction_list():
    global _secrets_to_redact
    items = []
    if TELEGRAM_BOT_KEY:
        items.append(TELEGRAM_BOT_KEY)
    for line in PASS_FOR_ACC.splitlines():
        line = line.strip()
        if ":" in line:
            e, p = line.split(":", 1)
            if e.strip():
                items.append(e.strip())
            if p.strip():
                items.append(p.strip())
    _secrets_to_redact = sorted(set(items), key=len, reverse=True)


def sanitize_text(text: str) -> str:
    """Strip any emails, passwords, bot keys, or JWT tokens before writing to public db branch."""
    if not _secrets_to_redact:
        _init_redaction_list()
    out = str(text)
    for secret in _secrets_to_redact:
        if len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    # Redact JWT-like tokens and email addresses
    out = re.sub(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", "[JWT_REDACTED]", out)
    out = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[EMAIL_REDACTED]", out)
    return out


def log(msg: str, level: str = "INFO"):
    ts = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S")
    clean = sanitize_text(msg)
    line = f"[{ts}] [{level}] {clean}"
    print(line, flush=True)
    with _db_lock:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(LATEST_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if level in ("ERROR", "WARN", "CRITICAL"):
            with open(ERROR_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        _trim_log(LATEST_LOG, max_lines=1500)
        _trim_log(ERROR_LOG, max_lines=500)


def _trim_log(path: Path, max_lines: int):
    try:
        if path.exists() and path.stat().st_size > 250_000:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            path.write_text("\n".join(lines[-max_lines:]) + "\n", encoding="utf-8")
    except Exception:
        pass


def _get_fernet() -> Fernet:
    seed = (PASS_FOR_ACC or "fallback_seed") + "::deep_grind_v1"
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def default_state() -> dict:
    return {
        "version": "1.0",
        "paused": False,
        "pause_reason": "",
        "tg_last_update_id": 0,
        "last_daily_report_date": "",
        "last_weekly_report_week": "",
        "level5_notified": False,
        "trade_last_sunday": "",
        "bad_titles": [],
        "promo_queue": [],  # [{"code": str, "added_ts": float, "activated_by": [acc_key]}]
        "accounts": {},
        "daily_baseline": {},  # {"date": "YYYY-MM-DD", "totals": {"S": 0, ...}}
    }


def load_state() -> dict:
    with _db_lock:
        STATE_PATH.mkdir(parents=True, exist_ok=True)
        if not STATE_FILE.exists():
            return default_state()
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            base = default_state()
            base.update(data)
            return base
        except Exception as e:
            log(f"Failed to parse state.json, using default: {e}", "WARN")
            return default_state()


def save_state(state: dict):
    with _db_lock:
        STATE_PATH.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)


def load_sessions() -> dict:
    with _db_lock:
        if not SESSIONS_FILE.exists():
            return {}
        try:
            token = SESSIONS_FILE.read_bytes()
            raw = _get_fernet().decrypt(token)
            return json.loads(raw.decode("utf-8"))
        except (InvalidToken, Exception) as e:
            log(f"Could not decrypt sessions.enc (starting fresh): {e}", "WARN")
            return {}


def save_sessions(sessions: dict):
    with _db_lock:
        STATE_PATH.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(sessions, ensure_ascii=False).encode("utf-8")
        enc = _get_fernet().encrypt(raw)
        tmp = SESSIONS_FILE.with_suffix(".tmp")
        tmp.write_bytes(enc)
        tmp.replace(SESSIONS_FILE)


def git_sync_db(reason: str = "auto-sync") -> bool:
    """Commit and push state_db to the `db` branch safely without losing history."""
    with _db_lock:
        if not (STATE_PATH / ".git").exists():
            return False
        try:
            subprocess.run(["git", "add", "-A"], cwd=STATE_PATH, check=False, capture_output=True)
            diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=STATE_PATH)
            if diff.returncode == 0:
                return True  # Nothing to commit
            ts = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S")
            subprocess.run(
                ["git", "commit", "-m", f"db: {reason} ({ts})"],
                cwd=STATE_PATH,
                check=False,
                capture_output=True,
            )
            push = subprocess.run(
                ["git", "push", "origin", "db"],
                cwd=STATE_PATH,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if push.returncode != 0:
                subprocess.run(["git", "pull", "--rebase", "origin", "db"], cwd=STATE_PATH, capture_output=True, timeout=30)
                subprocess.run(["git", "push", "origin", "db"], cwd=STATE_PATH, capture_output=True, timeout=30)
            return True
        except Exception as e:
            print(f"[WARN] git_sync_db failed: {e}", flush=True)
            return False


class PeriodicSyncThread(threading.Thread):
    def __init__(self, interval: int = 120):
        super().__init__(daemon=True)
        self.interval = interval
        self.stop_event = threading.Event()

    def run(self):
        while not self.stop_event.wait(self.interval):
            git_sync_db("periodic-2min")

    def stop(self):
        self.stop_event.set()
        git_sync_db("final-flush")
