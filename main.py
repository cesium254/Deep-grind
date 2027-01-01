import os
import shutil
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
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
    PARALLEL_WORKERS,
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
from senkuro_worker import SenkuroSiteError, ensure_account_session, run_account_cycle, run_sunday_s_trades
from tg_bot import (
    aggregate_cards,
    aggregate_shards,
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
        return True
    if rec.get("needs_live_reconcile"):
        return True

    if time.time() < float(rec.get("next_retry_ts", 0)):
        return False

    today_str = now.strftime("%Y-%m-%d")
    is_sunday = _is_sunday_mode(state, now)

    for item in state.get("promo_queue", []):
        if acc_key not in item.get("activated_by", []):
            return True

    if rec.get("quests_checked_date") != today_str:
        return True
    if float(rec.get("contest_retry_ts", 0)) > 0 and time.time() >= float(rec.get("contest_retry_ts", 0)):
        return True

    if is_sunday:
        if rec.get("sunday_pack_date") != today_str:
            return True
        if time.time() >= float(rec.get("forge_reset_ts", 0)) and int(rec.get("forge_used_today", 0)) < 5:
            return True
        return False

    if rec.get("drops_date") != today_str:
        return True
    cooldown_ok = (time.time() - float(rec.get("last_drop_ts", 0))) >= DROP_COOLDOWN_SECONDS
    if cooldown_ok and int(rec.get("drops_today", 0)) < int(rec.get("drops_target", 4)):
        return True
    return False


def _launch_browser(p):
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
    if chrome_bin:
        try:
            return p.chromium.launch(
                executable_path=chrome_bin,
                headless=not has_display,
                ignore_default_args=["--enable-automation"],
                args=launch_args,
            )
        except Exception as e:
            log(f"System Chrome unavailable ({e}), falling back to Chromium.", "WARN")
    return p.chromium.launch(
        headless=not has_display,
        ignore_default_args=["--enable-automation"],
        args=launch_args,
    )


def _handle_reports_and_milestones(state: dict, now: datetime):
    today_str = now.strftime("%Y-%m-%d")
    week_str = now.strftime("%Y-W%W")
    is_sunday = now.weekday() == 6

    if state.get("daily_baseline", {}).get("date") != today_str and now.hour < DAILY_REPORT_HOUR:
        state["daily_baseline"] = {
            "date": today_str,
            "totals": aggregate_cards(state),
            "shards": aggregate_shards(state),
        }
    if state.get("weekly_baseline", {}).get("week") != week_str:
        mon_dt = now - timedelta(days=now.weekday())
        state["weekly_baseline"] = {
            "week": week_str,
            "monday_date": mon_dt.strftime("%d.%m.%Y"),
            "totals": aggregate_cards(state),
            "shards": aggregate_shards(state),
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


def _run_parallel_worker(acc: dict, proxy_pool: OperaProxyPool, state: dict, sessions: dict, is_sunday: bool, diag_tracker: dict):
    """Runs a single account cycle in its own Playwright browser thread with its dedicated unique Opera VPN IP."""
    proxy_url = proxy_pool.ensure_proxy(acc["key"], acc["index"])
    for attempt in range(1, 3):
        with sync_playwright() as p:
            browser = _launch_browser(p)
            try:
                run_account_cycle(
                    browser=browser,
                    acc=acc,
                    proxy_url=proxy_url,
                    state=state,
                    sessions=sessions,
                    is_sunday=is_sunday,
                    proxy_pool=proxy_pool,
                    diag_tracker=diag_tracker,
                )
                return
            except Exception as e:
                err_s = str(e)
                if attempt == 1 and any(k in err_s for k in ("ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY_CONNECTION_FAILED", "ERR_CONNECTION_RESET")):
                    log(f"[{acc['key']}] Proxy tunnel dropped ({err_s[:90]}); rotating Opera VPN IP and retrying...", "WARN")
                    proxy_url = proxy_pool.rotate_proxy(acc["key"], acc["index"])
                    continue
                raise
            finally:
                try:
                    browser.close()
                except Exception:
                    pass


def _bootstrap_missing_sessions(accounts: list[dict], proxy_pool: OperaProxyPool, sessions: dict, diag_tracker: dict, start_ts: float):
    """
    Phase 1: Strictly sequential acc_1 -> acc_8 login bootstrap for any account missing a session in sessions.enc.
    Automatically retries with fresh unique Opera VPN IPs until all 8 accounts are logged in.
    """
    missing = [a for a in accounts if not sessions.get(a["key"])]
    if not missing:
        return

    log(f"Phase 1 (Bootstrap login): {len(missing)} account(s) need login in order 1->8: {[a['key'] for a in missing]}")
    with sync_playwright() as p:
        browser = _launch_browser(p)
        try:
            for acc in missing:
                if (time.time() - start_ts) >= MAX_SESSION_SECONDS:
                    break
                ok = ensure_account_session(
                    browser=browser,
                    acc=acc,
                    proxy_pool=proxy_pool,
                    sessions=sessions,
                    diag_tracker=diag_tracker,
                    max_attempts=4,
                )
                git_sync_db(f"login-{acc['key']}-{'ok' if ok else 'retry'}")
                time.sleep(3.0)
        finally:
            try:
                browser.close()
            except Exception:
                pass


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

    log(f"=== Deep Grind v{BOT_VERSION} started (event={EVENT_NAME}) | Accounts: {len(accounts)} | Saved sessions: {len(sessions)} | Parallel workers: {PARALLEL_WORKERS} ===")

    if EVENT_NAME == "push" or state.get("version") != BOT_VERSION:
        prev_ver = state.get("version", "")
        if prev_ver != BOT_VERSION:
            # Reset bad_titles to verified permanent bad titles so healthy titles banned during site outages are restored
            state["bad_titles"] = [
                "order_by",
                "apotheosis",
                "the-devil-butler",
                "wu-lian-dian-feng",
                "xing-wu-shen-jue",
            ]
            for acc_k, rec in state.get("accounts", {}).items():
                if not isinstance(rec, dict):
                    continue
                # Inventory count is independent from drops_today (forge/multi-day balances).
                rec["needs_live_reconcile"] = True
                rec["quests_checked_date"] = ""
                rec["contest_retry_ts"] = 0.0
                rec["next_retry_ts"] = 0.0
            log(f"Version upgrade {prev_ver} -> {BOT_VERSION}: reset bad_titles to 5 verified permanent titles & queued live reconciliation on all accounts.")
        state["version"] = BOT_VERSION
        save_state(state)
        git_sync_db(f"start-v{BOT_VERSION}")
        send_message(f"✅ Deep Grind v{BOT_VERSION} запущен и работает! Аккаунтов: {len(accounts)} (сохранённых сессий: {len(sessions)}).")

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

            # Phase 1: Ensure all missing accounts log in sequentially (acc_1 -> acc_8) first
            _bootstrap_missing_sessions(accounts, proxy_pool, sessions, diag_tracker, start_ts)

            # Phase 2: Run all due logged-in accounts in PARALLEL (strict 1->8 order, unique IP per account)
            due_accounts = [
                a for a in accounts
                if sessions.get(a["key"]) and _account_needs_work(a["key"], state, now)
            ]
            if not due_accounts:
                time.sleep(60)
                continue

            is_sunday = _is_sunday_mode(state, now)
            log(f"Phase 2 (Parallel work, workers={PARALLEL_WORKERS}, sunday={is_sunday}): {[a['key'] for a in due_accounts]}")

            # Pre-allocate guaranteed unique Opera VPN IPs in parallel (thread-safe collision lock) for fast startup
            with ThreadPoolExecutor(max_workers=len(due_accounts)) as pre_exec:
                pre_futs = [pre_exec.submit(proxy_pool.ensure_proxy, acc["key"], acc["index"]) for acc in due_accounts]
                for pf in pre_futs:
                    try:
                        pf.result()
                    except Exception as e:
                        log(f"Proxy pre-alloc warning: {e}", "WARN")

            with ThreadPoolExecutor(max_workers=min(PARALLEL_WORKERS, len(due_accounts))) as executor:
                future_map = {
                    executor.submit(_run_parallel_worker, acc, proxy_pool, state, sessions, is_sunday, diag_tracker): acc
                    for acc in due_accounts
                }
                for fut in as_completed(future_map):
                    acc = future_map[fut]
                    try:
                        fut.result()
                        consecutive_site_errors = 0
                    except SenkuroSiteError as e:
                        consecutive_site_errors += 1
                        log(f"[{acc['key']}] Site error #{consecutive_site_errors}: {e}", "ERROR")
                    except Exception as e:
                        log(f"[{acc['key']}] Parallel worker error: {e}", "ERROR")

            if consecutive_site_errors >= 3:
                _handle_site_error(state, "Multiple parallel SenkuroSiteError failures")
                consecutive_site_errors = 0

            cutoff = time.time() - 7 * 86400
            remaining_promos = []
            history = state.setdefault("promo_history", [])
            for item in state.get("promo_queue", []):
                if len(item.get("activated_by", [])) >= len(accounts):
                    if not any(h.get("code") == item.get("code") for h in history):
                        history.append({
                            "code": item.get("code"),
                            "added_ts": item.get("added_ts", 0),
                            "completed_ts": time.time(),
                            "activated_by": list(item.get("activated_by", [])),
                        })
                elif item.get("added_ts", 0) > cutoff:
                    remaining_promos.append(item)
            state["promo_history"] = history[-30:]
            state["promo_queue"] = remaining_promos
            save_state(state)

            # Phase 3 (Sunday ONLY, once per Sunday after all accounts finish packs & Forge)
            today_str = now.strftime("%Y-%m-%d")
            accs_state = state.get("accounts", {})
            all_packed = len(accs_state) >= len(accounts) and all(
                a.get("sunday_pack_date") == today_str for a in accs_state.values()
            )
            if is_sunday and state.get("last_sunday_trade_date") != today_str and (all_packed or now.hour >= 19):
                run_sunday_s_trades(accounts, proxy_pool, state, sessions, _launch_browser)
                git_sync_db("after-sunday-trades")
            else:
                git_sync_db("after-parallel-wave")

            # If any session was invalidated during Phase 2, immediately loop back to Phase 1 relogin
            if any(not sessions.get(a["key"]) for a in accounts):
                time.sleep(3)
            else:
                time.sleep(30)
    finally:
        proxy_pool.stop_all()
        sync_thread.stop()
        log(f"=== Deep Grind v{BOT_VERSION} session ended cleanly ===")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(f"FATAL UNHANDLED EXCEPTION:\n{traceback.format_exc()}", "ERROR")
        raise
