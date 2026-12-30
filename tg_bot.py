import time
from datetime import datetime, timedelta
import requests

from config import KYIV_TZ, RANK_EMOJI, RANK_ORDER, TELEGRAM_BOT_KEY, TELEGRAM_USER_ID
from crypto_db import log, save_sessions


def send_message(text: str, disable_notification: bool = False) -> bool:
    if not TELEGRAM_BOT_KEY or not TELEGRAM_USER_ID:
        log("Telegram credentials missing, skipping message.", "WARN")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_KEY}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_USER_ID,
        "text": text[:4000],
        "disable_notification": disable_notification,
    }
    try:
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code != 200:
            log(f"Telegram sendMessage HTTP {r.status_code}: {r.text[:200]}", "WARN")
            return False
        return True
    except Exception as e:
        log(f"Telegram sendMessage error: {e}", "WARN")
        return False


def send_photo_bytes(png_bytes: bytes, caption: str = "") -> bool:
    if not TELEGRAM_BOT_KEY or not TELEGRAM_USER_ID or not png_bytes:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_KEY}/sendPhoto"
    try:
        files = {"photo": ("sso_diag.png", png_bytes, "image/png")}
        data = {"chat_id": TELEGRAM_USER_ID, "caption": caption[:950]}
        r = requests.post(url, data=data, files=files, timeout=20)
        return r.status_code == 200
    except Exception as e:
        log(f"Telegram sendPhoto error: {e}", "WARN")
        return False


def poll_commands(state: dict, sessions: dict | None = None) -> list[str]:
    """
    Polls Telegram updates from the owner only.
    - `/resume` clears outage pause.
    - `/status` sends a brief current status.
    - `/testfarm` enables full card-drop farming for today only (overrides Sunday pause for testing).
    - `/token <1..8> <access_token>` stores a verified access_token directly in encrypted sessions.enc.
    - Any plain text (without `/`) is queued as a Senkuro promo code.
    """
    if not TELEGRAM_BOT_KEY or not TELEGRAM_USER_ID:
        return []

    events = []
    offset = int(state.get("tg_last_update_id", 0)) + 1
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_KEY}/getUpdates"
    try:
        r = requests.get(url, params={"offset": offset, "timeout": 1}, timeout=10)
        if r.status_code != 200:
            return []
        data = r.json()
        for upd in data.get("result", []):
            upd_id = upd.get("update_id", 0)
            if upd_id >= state.get("tg_last_update_id", 0):
                state["tg_last_update_id"] = upd_id

            msg = upd.get("message") or {}
            sender_id = str(msg.get("from", {}).get("id", ""))
            if sender_id != str(TELEGRAM_USER_ID):
                continue

            text = (msg.get("text") or "").strip()
            if not text:
                continue

            low = text.lower()
            if low in ("/resume", "/start"):
                if state.get("paused"):
                    state["paused"] = False
                    state["pause_reason"] = ""
                    send_message("Ферма Deep Grind снята с паузы и продолжает работу.")
                    events.append("resumed")
                elif low == "/start":
                    send_message("Deep Grind активен. Просто отправь промокод текстом — я поставлю его в очередь на все 8 аккаунтов.")
            elif low == "/status":
                accs = state.get("accounts", {})
                status = "На паузе" if state.get("paused") else "Работает"
                send_message(f"Статус Deep Grind: {status}\nАккаунтов в базе: {len(accs)}/8\nПромокодов в очереди: {len(state.get('promo_queue', []))}")
            elif low == "/testfarm":
                today_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
                state["force_farm_date"] = today_str
                send_message(
                    f"Тестовый режим фарма включён на сегодня ({today_str}). "
                    "Запускаю полный цикл (включая чтение глав и дропы карт). Завтра расписание вернётся в обычный режим."
                )
                events.append("testfarm")
            elif low.startswith("/token "):
                parts = text.split(None, 2)
                if len(parts) == 3 and parts[1].isdigit() and sessions is not None:
                    acc_idx = int(parts[1])
                    tok = parts[2].strip()
                    if 1 <= acc_idx <= 8 and len(tok) > 15:
                        acc_key = f"acc_{acc_idx}"
                        sessions[acc_key] = {
                            "cookies": [
                                {
                                    "name": "access_token",
                                    "value": tok,
                                    "domain": dom,
                                    "path": "/",
                                    "httpOnly": False,
                                    "secure": True,
                                    "sameSite": "Lax",
                                }
                                for dom in ("senkuro.com", ".senkuro.com")
                            ],
                            "origins": [],
                        }
                        save_sessions(sessions)
                        log(f"[{acc_key}] Stored access_token via /token command (len={len(tok)}).")
                        send_message(f"Токен для аккаунта #{acc_idx} ({acc_key}) сохранён в зашифрованную базу.")
                        events.append(f"token:{acc_key}")
            elif not text.startswith("/") and 3 <= len(text) <= 40 and " " not in text:
                existing = {p["code"] for p in state.get("promo_queue", [])}
                if text not in existing:
                    state.setdefault("promo_queue", []).append({
                        "code": text,
                        "added_ts": time.time(),
                        "activated_by": [],
                    })
                    send_message(f"Промокод {text} принят в очередь. Активирую постепенно на всех аккаунтах в рабочее время.")
                    events.append(f"promo:{text}")
    except Exception as e:
        log(f"Telegram poll_commands error: {e}", "WARN")
    return events


def aggregate_cards(state: dict) -> dict[str, int]:
    totals = {r: 0 for r in RANK_ORDER}
    for acc in state.get("accounts", {}).values():
        cards = acc.get("cards", {})
        for r in RANK_ORDER:
            totals[r] += int(cards.get(r, 0))
    return totals


def aggregate_shards(state: dict) -> dict[str, int]:
    totals = {r: 0 for r in RANK_ORDER}
    for acc in state.get("accounts", {}).values():
        shards = acc.get("shards", {})
        for r in RANK_ORDER:
            totals[r] += int(shards.get(r, 0))
    return totals


def format_rank_lines(counts: dict[str, int], skip_zero: bool = True, prefix_plus: bool = False) -> str:
    parts = []
    for r in RANK_ORDER:
        val = int(counts.get(r, 0))
        if skip_zero and val == 0:
            continue
        num = f"+{val}" if (prefix_plus and val > 0) else str(val)
        parts.append(f"{RANK_EMOJI[r]} {num}")
    return "  ·  ".join(parts) if parts else "без изменений"


def _fmt_grid_cell(rank: str, total: int, delta: int) -> str:
    base = f"{RANK_EMOJI[rank]} {total}"
    return f"{base} (+{delta})" if delta > 0 else base


def format_rank_grid(counts: dict[str, int], deltas: dict[str, int] | None = None) -> str:
    deltas = deltas or {}
    row1 = "  |  ".join(_fmt_grid_cell(r, int(counts.get(r, 0)), int(deltas.get(r, 0))) for r in ("S", "A", "B"))
    row2 = "  |  ".join(_fmt_grid_cell(r, int(counts.get(r, 0)), int(deltas.get(r, 0))) for r in ("C", "D", "F"))
    return f"{row1}\n{row2}"


def format_shards_grid(counts: dict[str, int], deltas: dict[str, int] | None = None) -> str:
    deltas = deltas or {}
    row1 = "  |  ".join(_fmt_grid_cell(r, int(counts.get(r, 0)), int(deltas.get(r, 0))) for r in ("S", "A", "B"))
    row2 = "  |  ".join(_fmt_grid_cell(r, int(counts.get(r, 0)), int(deltas.get(r, 0))) for r in ("C", "D"))
    return f"{row1}\n{row2}"


def send_daily_report(state: dict):
    date_label = datetime.now(KYIV_TZ).strftime("%d.%m.%Y")
    totals = aggregate_cards(state)
    shards = aggregate_shards(state)
    bl = state.get("daily_baseline", {})
    baseline = bl.get("totals", {})
    shards_bl = bl.get("shards", {})
    added = {r: max(0, totals[r] - int(baseline.get(r, 0))) for r in RANK_ORDER}
    added_shards = {r: max(0, shards[r] - int(shards_bl.get(r, 0))) for r in RANK_ORDER}
    crafts_today = sum(int(acc.get("forge_crafts_today", 0)) for acc in state.get("accounts", {}).values())

    lines = [
        f"📊 Итоги дня · {date_label}",
        "",
        "🃏 Карточки (8 аккаунтов):",
        format_rank_grid(totals, added),
        "",
        "💎 Осколки (S–D):",
        format_shards_grid(shards, added_shards),
    ]
    if crafts_today > 0:
        lines.extend(["", f"⚒ Переплавок сегодня: {crafts_today}"])
    send_message("\n".join(lines))


def send_weekly_report(state: dict):
    now = datetime.now(KYIV_TZ)
    sun_label = now.strftime("%d.%m.%Y")
    wbl = state.get("weekly_baseline", {})
    mon_dt = now - timedelta(days=now.weekday())
    mon_short = (wbl.get("monday_date") or mon_dt.strftime("%d.%m.%Y"))[:5]
    totals = aggregate_cards(state)
    shards = aggregate_shards(state)
    baseline = wbl.get("totals", {})
    shards_bl = wbl.get("shards", {})
    added = {r: max(0, totals[r] - int(baseline.get(r, 0))) for r in RANK_ORDER}
    added_shards = {r: max(0, shards[r] - int(shards_bl.get(r, 0))) for r in RANK_ORDER}

    lines = [
        f"📊 Итоги недели · {mon_short}–{sun_label}",
        "",
        "🃏 Карточки (после паков и переплавок):",
        format_rank_grid(totals, added),
        "",
        "💎 Осколки (S–D):",
        format_shards_grid(shards, added_shards),
    ]
    send_message("\n".join(lines))
