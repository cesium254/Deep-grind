import os
import shutil
import random
import time
from datetime import datetime
from playwright.sync_api import sync_playwright

from config import (
    ACTIVE_END_HOUR,
    ACTIVE_START_HOUR,
    BOT_VERSION,
    DAILY_REPORT_HOUR,
    DAILY_REPORT_MINUTE,
    DB_SYNC_INTERVAL_SECONDS,
    DROP_COOLDOWN_SECONDS,
    EVENT_NAME,
    KYIV_TZ,
    MAX_SESSION_SECONDS,
    TRADE_MIN_LEVEL,
    parse_accounts,
)
from crypto_db import (
    PeriodicSyncThread,
    git_sync_db,
    load_sessions,
    load_state,
    log,
    save_state,
)
from outage_monitor import check_senkuro_outage
from proxy_manager import OperaProxyPool
from senkuro_worker import SenkuroSiteError, run_account_cycle
from tg_bot import (
    aggregate_cards,
    poll_commands,
    send_daily_report,
    send_message,
    send_weekly_report,
)


def _is_active_window(now: datetime) -> bool:
    return ACTIVE_START_HOUR <= now.hour < ACTIVE_END_HOUR


def _is_sunday_mode(state: dict, now: datetime) -> bool:
    today_str = now.strftime("%Y-%m-%d")
    if state.get("force_farm_date") == today_str:
        return False
    return now.weekday() == 6


def _account_needs_work(acc_key: str, state: dict, now: datetime) -> bool:
    rec = state.get("accounts", {}).get(acc_key)
    if not rec:
        return True  # Never initialized yet

    today_str = now.strftime("%Y-%m-%d")
    is_sunday = _is_sunday_mode(state, now)

    # Pending promo code?
    for item in state.get("promo_queue", []):
        if acc_key not in item.get("activated_by", []):
            return True

    # Personal quests run every day (including Sunday)
    if rec.get("quests_checked_date") != today_str:
        return True
    if float(rec.get("contest_retry_ts", 0)) > 0 and time.time() >= float(rec.get("contest_retry_ts", 0)):
        return True

    if is_sunday:
        # Sunday: no card-drop reading farm; Hardcore packs + Forge + Quests
        if rec.get("sunday_pack_date") != today_str:
            return True
        if time.time() >= float(rec.get("forge_reset_ts", 0)) and int(rec.get("forge_used_today", 0)) < 5:
            return True
        return False

    # Mon-Sat (or /testfarm) card-drop farming checks
    if rec.get("drops_date") != today_str:
        return True
    cooldown_ok = (time.time() - float(rec.get("last_drop_ts", 0))) >= DROP_COOLDOWN_SECONDS
    if cooldown_ok and int(rec.get("drops_today", 0)) < int(rec.get("drops_target", 4)):
        return True
    return False


def _handle_reports_and_milestones(state: dict, now: datetime):
    today_str = now.strftime("%Y-%m-%d")
    week_str = now.strftime("%Y-W%W")
    is_sunday = now.weekday() == 6

    if state.get("daily_baseline", {}).get("date") != today_str and now.hour < DAILY_REPORT_HOUR:
        state["daily_baseline"] = {
            "date": today_str,
            "totals": aggregate_cards(state),
        }

    accs = state.get("accounts", {})
    if not state.get("level5_notified") and len(accs) >= 8:
        if all(int(a.get("level", 0)) >= TRADE_MIN_LEVEL for a in accs.values()):
            state["level5_notified"] = True
            send_message(
                f"Все 8 аккаунтов достигли {TRADE_MIN_LEVEL}+ уровня! "
                "Можно включать воскресные трейды S-карт на cesium254."
            )

    if not is_sunday:
        if (
            (now.hour > DAILY_REPORT_HOUR or (now.hour == DAILY_REPORT_HOUR and now.minute >= DAILY_REPORT_MINUTE))
            and state.get("last_daily_report_date") != today_str
        ):
            send_daily_report(state)
            state["last_daily_report_date"] = today_str
            save_state(state)
    else:
        all_packed = len(accs) >= 8 and all(a.get("sunday_pack_date") == today_str for a in accs.values())
        if (all_packed or now.hour >= 20) and state.get("last_weekly_report_week") != week_str:
            send_weekly_report(state)
            state["last_weekly_report_week"] = week_str
            save_state(state)


def _handle_site_error(state: dict, err_text: str):
    log(f"Site error triggered outage check protocol: {err_text}", "ERROR")
    time.sleep(30 * 60)
    is_outage, snippet = check_senkuro_outage(hours_back=6)
    if is_outage:
        state["paused"] = True
        state["pause_reason"] = f"Senkuro outage: {snippet}"
        save_state(state)
        git_sync_db("outage-pause")
        send_message(
            f"На Senkuro зафиксирована проблема (t.me/senkuro):\n\n{snippet}\n\n"
            "Ферма автоматически остановлена. Когда всё починят, отправь /resume."
        )
    else:
        log("No outage announcement on t.me/senkuro after 30 min; resuming normal checks.")


def main():
    start_ts = time.time()
    accounts = parse_accounts()
    if not accounts:
        log("PASS_FOR_ACC is empty or malformed (expected email:password lines).", "CRITICAL")
        send_message("Ошибка запуска Deep Grind: секрет PASS_FOR_ACC пуст или неверного формата (нужно email:password построчно).")
        return

    state = load_state()
    sessions = load_sessions()
    sync_thread = PeriodicSyncThread(interval=DB_SYNC_INTERVAL_SECONDS)
    sync_thread.start()

    proxy_pool = OperaProxyPool(base_port=18081)
    consecutive_site_errors = 0
    diag_tracker = {"sent_login_png": False}

    log(f"=== Deep Grind v{BOT_VERSION} started (event={EVENT_NAME}) | Accounts: {len(accounts)} | Paused: {state.get('paused')} ===")

    # Notify Telegram on new version push or version change
    if EVENT_NAME == "push" or state.get("version") != BOT_VERSION:
        state["version"] = BOT_VERSION
        save_state(state)
        git_sync_db(f"start-v{BOT_VERSION}")
        send_message(f"✅ Deep Grind v{BOT_VERSION} запущен и работает! Аккаунтов: {len(accounts)}.")

    try:
        with sync_playwright() as p:
            has_display = bool(os.environ.get("DISPLAY"))
            launch_args = [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--test-type",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--password-store=basic",
                "--disable-save-password-bubble",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--window-size=1280,900",
            ]
            chrome_bin = next(
                (c for c in ("/usr/bin/google-chrome-stable", "/usr/bin/google-chrome", shutil.which("google-chrome-stable"), shutil.which("google-chrome")) if c and os.path.exists(c)),
                None,
            )
            try:
                if chrome_bin:
                    browser = p.chromium.launch(
                        executable_path=chrome_bin,
                        headless=not has_display,
                        ignore_default_args=["--enable-automation"],
                        args=launch_args,
                    )
                    log(f"Launched real Google Chrome ({chrome_bin}, headless={not has_display}).")
                else:
                    raise RuntimeError("google-chrome binary not found")
            except Exception as e:
                log(f"System Chrome unavailable ({e}), falling back to Chromium.", "WARN")
                browser = p.chromium.launch(
                    headless=not has_display,
                    ignore_default_args=["--enable-automation"],
                    args=launch_args,
                )
            try:
                while (time.time() - start_ts) < MAX_SESSION_SECONDS:
                    poll_commands(state, sessions)
                    save_state(state)

                    if state.get("paused"):
                        time.sleep(60)
                        continue

                    now = datetime.now(KYIV_TZ)
                    _handle_reports_and_milestones(state, now)

                    if not _is_active_window(now):
                        time.sleep(60)
                        continue

                    due_accounts = [a for a in accounts if _account_needs_work(a["key"], state, now)]
                    random.shuffle(due_accounts)

                    if not due_accounts:
                        time.sleep(60)
                        continue

                    for acc in due_accounts:
                        if (time.time() - start_ts) >= MAX_SESSION_SECONDS:
                            break
                        poll_commands(state, sessions)
                        if state.get("paused"):
                            break

                        proxy_url = proxy_pool.ensure_proxy(acc["key"], acc["index"])
                        try:
                            run_account_cycle(
                                browser=browser,
                                acc=acc,
                                proxy_url=proxy_url,
                                state=state,
                                sessions=sessions,
                                is_sunday=_is_sunday_mode(state, now),
                                proxy_pool=proxy_pool,
                                diag_tracker=diag_tracker,
                            )
                            consecutive_site_errors = 0
                        except SenkuroSiteError as e:
                            consecutive_site_errors += 1
                            log(f"[{acc['key']}] Site error #{consecutive_site_errors}: {e}", "ERROR")
                            if consecutive_site_errors >= 3:
                                _handle_site_error(state, str(e))
                                consecutive_site_errors = 0
                                break
                        except Exception as e:
                            log(f"[{acc['key']}] Unexpected error: {e}", "ERROR")

                        # Immediate checkpoint after each account in case runner is interrupted
                        git_sync_db(f"after-{acc['key']}")
                        time.sleep(random.uniform(8, 18))

                    cutoff = time.time() - 7 * 86400
                    state["promo_queue"] = [
                        item for item in state.get("promo_queue", [])
                        if item.get("added_ts", 0) > cutoff and len(item.get("activated_by", [])) < len(accounts)
                    ]
                    save_state(state)
                    time.sleep(30)
            finally:
                browser.close()
    finally:
        proxy_pool.stop_all()
        sync_thread.stop()
        log(f"=== Deep Grind v{BOT_VERSION} session ended cleanly ===")


if __name__ == "__main__":
    main()
