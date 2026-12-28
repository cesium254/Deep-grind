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

from config import BOT_VERSION, KYIV_TZ, PASS_FOR_ACC, STATE_DIR, TELEGRAM_BOT_KEY

STATE_PATH = Path(STATE_DIR)
STATE_FILE = STATE_PATH / "state.json"
SESSIONS_FILE = STATE_PATH / "sessions.enc"
LOGS_DIR = STATE_PATH / "logs"
LATEST_LOG = LOGS_DIR / "latest.log"
ERROR_LOG = LOGS_DIR / "errors.log"
DEBUG_TRACE_LOG = LOGS_DIR / "debug_trace.jsonl"
ACC_SUMMARY_FILE = LOGS_DIR / "acc_summary.json"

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
    out = re.sub(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", "[JWT_REDACTED]", out)
    out = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[EMAIL_REDACTED]", out)
    return out


def _sanitize_obj(obj):
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, dict):
        return {str(k): _sanitize_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_obj(v) for v in obj]
    return obj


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
        _trim_log(LATEST_LOG, max_lines=3000, max_bytes=500_000)
        _trim_log(ERROR_LOG, max_lines=1000, max_bytes=250_000)


def trace_event(acc_key: str, step: str, ok: bool, url: str = "", detail: dict | str | None = None):
    """
    Writes a sanitized structured JSONL diagnostic record to logs/debug_trace.jsonl
    and updates per-account step status in logs/acc_summary.json on the `db` branch.
    """
    ts = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S")
    entry = {
        "ts": ts,
        "v": BOT_VERSION,
        "acc": acc_key,
        "step": step,
        "ok": bool(ok),
        "url": sanitize_text(url)[:220],
        "detail": _sanitize_obj(detail) if detail is not None else {},
    }
    with _db_lock:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(DEBUG_TRACE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _trim_log(DEBUG_TRACE_LOG, max_lines=1200, max_bytes=600_000)

        # Update compact per-account summary for instant inspection
        summary = {}
        if ACC_SUMMARY_FILE.exists():
            try:
                summary = json.loads(ACC_SUMMARY_FILE.read_text(encoding="utf-8"))
            except Exception:
                summary = {}
        summary["version"] = BOT_VERSION
        summary["updated_at"] = ts
        accs = summary.setdefault("accounts", {})
        rec = accs.setdefault(acc_key, {"steps": {}, "last_error": None})
        rec.setdefault("steps", {})[step] = {
            "ts": ts,
            "ok": bool(ok),
            "url": entry["url"],
            "detail": entry["detail"],
        }
        if not ok:
            rec["last_error"] = {
                "ts": ts,
                "step": step,
                "url": entry["url"],
                "detail": entry["detail"],
            }
        tmp = ACC_SUMMARY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(ACC_SUMMARY_FILE)




def save_acc_quests(acc_key: str, data: dict):
    """Stores per-account quest snapshot & progress in state_db/logs/quests_<acc_key>.json."""
    ts = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S")
    payload = _sanitize_obj(data)
    payload["updated_at"] = ts
    payload["version"] = BOT_VERSION
    with _db_lock:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        q_file = LOGS_DIR / f"quests_{acc_key}.json"
        tmp = q_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(q_file)

def update_acc_summary_meta(acc_key: str, meta: dict):
    """Stores live account metrics (slug, level, coins, ip, session_ok) in logs/acc_summary.json."""
    ts = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        summary = {}
        if ACC_SUMMARY_FILE.exists():
            try:
                summary = json.loads(ACC_SUMMARY_FILE.read_text(encoding="utf-8"))
            except Exception:
                summary = {}
        summary["version"] = BOT_VERSION
        summary["updated_at"] = ts
        accs = summary.setdefault("accounts", {})
        rec = accs.setdefault(acc_key, {"steps": {}, "last_error": None})
        rec["meta"] = _sanitize_obj(meta)
        tmp = ACC_SUMMARY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(ACC_SUMMARY_FILE)


def _trim_log(path: Path, max_lines: int, max_bytes: int = 350_000):
    try:
        if path.exists() and path.stat().st_size > max_bytes:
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
        "version": BOT_VERSION,
        "paused": False,
        "pause_reason": "",
        "tg_last_update_id": 0,
        "last_daily_report_date": "",
        "last_weekly_report_week": "",
        "level5_notified": False,
        "trade_last_sunday": "",
        "bad_titles": [],
        "promo_queue": [],
        "accounts": {},
        "daily_baseline": {},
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
                return True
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
