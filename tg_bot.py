import time
from datetime import datetime
import requests

from config import KYIV_TZ, RANK_EMOJI, RANK_ORDER, TELEGRAM_BOT_KEY, TELEGRAM_USER_ID
from crypto_db import log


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


def poll_commands(state: dict) -> list[str]:
    """
    Polls Telegram updates from the owner only.
    - `/resume` clears outage pause.
    - `/status` sends a brief current status.
    - `/testfarm` enables full card-drop farming for today only (overrides Sunday pause for testing).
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


def format_rank_lines(counts: dict[str, int], skip_zero: bool = True) -> str:
    lines = []
    for r in RANK_ORDER:
        val = int(counts.get(r, 0))
        if skip_zero and val == 0:
            continue
        lines.append(f"{RANK_EMOJI[r]}: {val}")
    return "\n".join(lines) if lines else "нет"


def send_daily_report(state: dict):
    totals = aggregate_cards(state)
    baseline = state.get("daily_baseline", {}).get("totals", {})
    added = {r: max(0, totals[r] - int(baseline.get(r, 0))) for r in RANK_ORDER}
    total_sum = sum(totals.values())
    added_sum = sum(added.values())

    msg = (
        f"Итоги дня (все 8 аккаунтов, после переплавки)\n\n"
        f"Добавилось за сегодня (+{added_sum}):\n{format_rank_lines(added, skip_zero=True)}\n\n"
        f"Всего сейчас на ферме ({total_sum}):\n{format_rank_lines(totals, skip_zero=True)}"
    )
    send_message(msg)


def send_weekly_report(state: dict):
    totals = aggregate_cards(state)
    total_sum = sum(totals.values())
    msg = (
        f"Недельный отчёт (воскресенье, после Хардкор-паков и переплавки)\n\n"
        f"Всего сейчас на ферме ({total_sum}):\n{format_rank_lines(totals, skip_zero=True)}"
    )
    send_message(msg)
