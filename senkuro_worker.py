import random
import re
import time
from datetime import datetime
from playwright.sync_api import Browser, BrowserContext, Page, TimeoutError as PWTimeout

from config import (
    APP_ID,
    APP_VERSION,
    BASE_URL,
    CHAPTERS_PER_DROP,
    CRAFTABLE_RANKS,
    DROP_COOLDOWN_SECONDS,
    FIRST_LOGIN_TIMEOUT_MS,
    FORGE_DAILY_LIMIT,
    GRAPHQL_URL,
    HARDCORE_PACK_COST,
    KYIV_TZ,
    RANK_ORDER,
    TITLE_FINISHED_COOLDOWN_SECONDS,
    URLS,
)
from crypto_db import log, save_sessions, save_state
from native_auth import convert_cdp_cookies_to_playwright, login_via_native_chrome
from tg_bot import send_photo_bytes


class SenkuroSiteError(Exception):
    """Raised when Senkuro appears down or unreachable (triggers outage check)."""


def _human_pause(a: float = 0.8, b: float = 2.2):
    time.sleep(random.uniform(a, b))


def _ensure_acc_record(state: dict, acc_key: str) -> dict:
    accs = state.setdefault("accounts", {})
    rec = accs.setdefault(acc_key, {
        "slug": "",
        "level": 0,
        "coins": 0,
        "cards": {r: 0 for r in RANK_ORDER},
        "last_drop_ts": 0.0,
        "drops_today": 0,
        "drops_target": random.randint(4, 5),
        "drops_date": "",
        "forge_used_today": 0,
        "forge_reset_ts": 0.0,
        "quests_checked_date": "",
        "contest_retry_ts": 0.0,
        "sunday_pack_date": "",
        "title_cooldowns": {},  # {slug: unlock_ts}
        "last_active_ts": 0.0,
    })
    rec.setdefault("title_cooldowns", {})
    return rec


def classify_quests(modal_text: str) -> dict[str, bool]:
    """
    Parses the Personal ('Личные') quests modal text and returns flags for allowed quests only.
    Strictly ignores: writing comments, getting comment replies/likes, anime episodes/titles,
    avatar/banner/frame edits, card merge, and adding friends.
    """
    lines = [ln.strip().lower() for ln in modal_text.splitlines() if ln.strip()]
    flags = {
        "rate_titles": False,
        "share_titles": False,
        "like_comments": False,
        "subscribe_team": False,
        "contest_votes": False,
        "forge_split": False,
        "add_bookmark": False,
    }
    for i, ln in enumerate(lines):
        # Skip already completed quests
        window = " ".join(lines[i:i + 3])
        if "выполнено" in ln or ("выполнено" in window and "из" not in window):
            continue
        # Strictly skip forbidden quest types
        if any(bad in ln for bad in ("аниме", "эпизод", "аватар", "баннер", "рамк", "объедин", "друз", "получить ответ", "лайков на комментар", "оставить", "написать")):
            continue
        if "оценить" in ln and "комментар" in ln:
            flags["like_comments"] = True
        elif "оценить" in ln and "тайтл" in ln:
            flags["rate_titles"] = True
        elif "поделиться" in ln and "тайтл" in ln:
            flags["share_titles"] = True
        elif "подписаться на команду" in ln:
            flags["subscribe_team"] = True
        elif "проголосовать за" in ln and "карт" in ln:
            flags["contest_votes"] = True
        elif "расколоть" in ln:
            flags["forge_split"] = True
        elif "добавить" in ln and "заклад" in ln:
            flags["add_bookmark"] = True
    return flags


def _create_context(browser: Browser, proxy_url: str | None, stored_state: dict | None) -> BrowserContext:
    # No fake Windows UA and no add_init_script overriding navigator.webdriver (Chrome handles it natively)
    kwargs = {
        "viewport": {"width": 1280, "height": 900},
        "locale": "ru-RU",
        "timezone_id": "Europe/Kyiv",
    }
    if proxy_url:
        kwargs["proxy"] = {"server": proxy_url}
    if stored_state:
        kwargs["storage_state"] = stored_state
    return browser.new_context(**kwargs)


def _dismiss_age_gate(page: Page):
    """Auto-dismisses Senkuro age confirmation modal if shown on a manga page."""
    try:
        dont_ask = page.locator("text=Больше не спрашивать").first
        if dont_ask.is_visible(timeout=500):
            dont_ask.click()
            time.sleep(0.3)
        confirm = page.locator("button:has-text('Мне есть 18')").first
        if confirm.is_visible(timeout=500):
            confirm.click()
            time.sleep(0.5)
    except Exception:
        pass


def _is_logged_in(page: Page) -> bool:
    try:
        has_token = page.evaluate(
            """() => {
                const ls = window.localStorage;
                for (let i = 0; i < ls.length; i++) {
                    const k = ls.key(i) || '';
                    if (k.toLowerCase().includes('token') || k.toLowerCase().includes('auth')) {
                        const v = ls.getItem(k);
                        if (v && v.length > 20) return true;
                    }
                }
                return document.cookie.includes('accessToken') || document.cookie.includes('token');
            }"""
        )
        if has_token:
            return True
        login_btn = page.locator("header a:has-text('Войти'), header button:has-text('Войти')").first
        return not login_btn.is_visible(timeout=2000)
    except Exception:
        return False


def _login_account(page: Page, acc: dict) -> bool:
    acc_key = acc["key"]
    log(f"[{acc_key}] Performing initial login (up to 2 min timeout)...")
    auth_responses = []
    console_errs = []

    def _on_auth_resp(resp):
        try:
            if resp.request.method == "POST" and ("senkuro" in resp.url or "sso" in resp.url or "turnstile" in resp.url):
                body = ""
                try:
                    body = resp.text()[:250].replace("\n", " ")
                except Exception:
                    pass
                auth_responses.append(f"{resp.status} {resp.url.split('?')[0]} -> {body}")
        except Exception:
            pass

    def _on_console(msg):
        if msg.type in ("error", "warning"):
            console_errs.append(f"[{msg.type}] {msg.text[:140]}")

    page.on("response", _on_auth_resp)
    page.on("console", _on_console)
    try:
        page.goto(URLS["home"], wait_until="domcontentloaded", timeout=FIRST_LOGIN_TIMEOUT_MS)
        _human_pause(1.8, 3.0)

        # Click header "Войти" button if visible, else navigate to /login
        login_trigger = page.locator("header a:has-text('Войти'), header button:has-text('Войти')").first
        if login_trigger.is_visible(timeout=4000):
            login_trigger.click()
            _human_pause(2.0, 3.0)
        else:
            page.goto(f"{BASE_URL}/login", wait_until="domcontentloaded", timeout=FIRST_LOGIN_TIMEOUT_MS)
            _human_pause(2.0, 3.0)

        email_input = page.locator(
            "input[type='email'], input[placeholder*='Почт' i], input[name='email'], input[name='login']"
        ).first
        pass_input = page.locator("input[type='password']").first

        email_input.wait_for(state="visible", timeout=30_000)
        email_input.click()
        email_input.fill("")
        email_input.press_sequentially(acc["email"], delay=random.randint(25, 55))
        _human_pause(0.5, 1.1)

        pass_input.click()
        pass_input.fill("")
        pass_input.press_sequentially(acc["password"], delay=random.randint(25, 55))
        _human_pause(0.8, 1.5)

        # On sso.senkuro.org, "Войти" is <button type="button"> and starts disabled until inputs + Turnstile are ready
        submit_btn = page.locator("button:has-text('Войти'), button[type='submit']").first
        submit_btn.wait_for(state="visible", timeout=15_000)

        # Wait up to 20s for button to become enabled (and Turnstile token if present)
        enable_deadline = time.time() + 20.0
        while time.time() < enable_deadline:
            try:
                is_disabled = submit_btn.is_disabled()
                cls = (submit_btn.get_attribute("class") or "").lower()
                if not is_disabled and "disabled" not in cls:
                    break
            except Exception:
                pass
            time.sleep(1.0)

        # Also wait briefly for Cloudflare Turnstile token if hidden input exists
        ts_deadline = time.time() + 12.0
        while time.time() < ts_deadline:
            try:
                ts_val = page.evaluate(
                    '''() => { const el = document.querySelector("input[name='cf-turnstile-response']"); return el ? el.value : 'NO_WIDGET'; }'''
                )
                if ts_val == "NO_WIDGET" or (isinstance(ts_val, str) and len(ts_val) > 10):
                    break
            except Exception:
                break
            time.sleep(1.0)

        if not submit_btn.is_disabled():
            submit_btn.click()
        else:
            log(f"[{acc_key}] Login button still disabled before click; pressing Enter.", "WARN")
            pass_input.press("Enter")

        deadline = time.time() + (FIRST_LOGIN_TIMEOUT_MS / 1000.0)
        reclicked = False
        while time.time() < deadline:
            time.sleep(3)
            if "/login" not in page.url and "sso.senkuro.org" not in page.url and _is_logged_in(page):
                log(f"[{acc_key}] Login succeeded.")
                return True
            # If still on SSO after 20s and button is enabled, retry click once
            if not reclicked and (deadline - time.time()) < (FIRST_LOGIN_TIMEOUT_MS / 1000.0 - 20):
                reclicked = True
                try:
                    if submit_btn.is_visible(timeout=1000) and not submit_btn.is_disabled():
                        submit_btn.click()
                except Exception:
                    pass

        # Collect safe diagnostic info on timeout (never log credentials)
        try:
            diag = page.evaluate(
                """() => {
                    const btn = Array.from(document.querySelectorAll('button')).find(b => (b.innerText || '').includes('Войти'));
                    const ts = document.querySelector("input[name='cf-turnstile-response']");
                    const iframes = Array.from(document.querySelectorAll('iframe')).map(f => f.src || '').filter(Boolean);
                    const errs = Array.from(document.querySelectorAll('[class*="error" i], [class*="alert" i], [class*="toast" i], [role="alert"]'))
                        .map(e => (e.innerText || '').trim()).filter(Boolean).slice(0, 3);
                    const bodyText = (document.body.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 280);
                    return {
                        btn_disabled: btn ? btn.disabled : null,
                        turnstile_len: ts ? (ts.value || '').length : -1,
                        iframes: iframes.slice(0, 3),
                        errors: errs,
                        body: bodyText,
                    };
                }"""
            )
            log(f"[{acc_key}] Login diag: {diag} | POSTs: {auth_responses[-4:]} | Console: {console_errs[-3:]}", "ERROR")
        except Exception:
            pass
        log(f"[{acc_key}] Login timed out after 2 minutes (URL: {page.url})", "ERROR")
        return False
    except Exception as e:
        log(f"[{acc_key}] Login error: {e}", "ERROR")
        return False
    finally:
        try:
            page.remove_listener("response", _on_auth_resp)
            page.remove_listener("console", _on_console)
        except Exception:
            pass


def _open_profile_menu(page: Page) -> bool:
    selectors = [
        "header img[alt]",
        "header button:has(img)",
        "header [class*='avatar' i]",
        "[data-testid='user-menu']",
    ]
    for sel in selectors:
        try:
            el = page.locator(sel).last
            if el.is_visible(timeout=1500):
                el.click()
                _human_pause(0.8, 1.5)
                if page.locator("text=Задания").first.is_visible(timeout=2000):
                    return True
        except Exception:
            continue
    return False


def _fetch_all_user_cards(page: Page, slug: str, acc_key: str) -> dict[str, int] | None:
    """
    Captures the initial fetchUserCards GraphQL response and paginates via endCursor
    with clean Accept: application/json + App-Id/App-Version headers so >20 cards are never truncated.
    """
    counts = {r: 0 for r in RANK_ORDER}
    captured_payload = {"query": None, "variables": None, "edges": [], "pageInfo": {}}

    def _on_resp(resp):
        try:
            if "api.senkuro.com/graphql" in resp.url and resp.status == 200:
                ct = (resp.headers.get("content-type") or "").lower()
                if "json" not in ct:
                    return
                data = resp.json()
                uc = data.get("data", {}).get("fetchUserCards")
                if uc and isinstance(uc.get("edges"), list):
                    captured_payload["edges"].extend(uc["edges"])
                    captured_payload["pageInfo"] = uc.get("pageInfo") or {}
                    try:
                        req_json = resp.request.post_data_json
                        if isinstance(req_json, dict):
                            captured_payload["query"] = req_json.get("query")
                            captured_payload["variables"] = req_json.get("variables")
                    except Exception:
                        pass
        except Exception:
            pass

    page.on("response", _on_resp)
    try:
        page.goto(f"{BASE_URL}/users/{slug}/cards", wait_until="domcontentloaded", timeout=30_000)
        _human_pause(2.5, 4.0)
    except Exception as e:
        log(f"[{acc_key}] Cards page load warning: {e}", "WARN")
    finally:
        page.remove_listener("response", _on_resp)

    # Paginate remaining pages directly via fetch() if hasNextPage is True
    page_info = captured_payload.get("pageInfo") or {}
    if page_info.get("hasNextPage") and captured_payload.get("query") and page_info.get("endCursor"):
        cursor = page_info["endCursor"]
        for _ in range(30):  # Up to ~600 cards safely
            variables = dict(captured_payload["variables"] or {})
            variables["after"] = cursor
            result = page.evaluate(
                """async ({ url, appId, appVer, query, variables }) => {
                    try {
                        const r = await fetch(url, {
                            method: 'POST',
                            credentials: 'include',
                            headers: {
                                'Content-Type': 'application/json',
                                'Accept': 'application/json',
                                'App-Id': appId,
                                'App-Version': appVer
                            },
                            body: JSON.stringify({ query, variables })
                        });
                        return await r.json();
                    } catch (e) {
                        return null;
                    }
                }""",
                {
                    "url": GRAPHQL_URL,
                    "appId": APP_ID,
                    "appVer": APP_VERSION,
                    "query": captured_payload["query"],
                    "variables": variables,
                },
            )
            uc = (result or {}).get("data", {}).get("fetchUserCards")
            if not uc:
                break
            captured_payload["edges"].extend(uc.get("edges") or [])
            pi = uc.get("pageInfo") or {}
            if not pi.get("hasNextPage") or not pi.get("endCursor"):
                break
            cursor = pi["endCursor"]

    if captured_payload["edges"]:
        seen_ids = set()
        for edge in captured_payload["edges"]:
            node = edge.get("node") or {}
            cid = node.get("id")
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            rank = (node.get("rank") or "").upper()
            if rank in counts:
                counts[rank] += 1
        return counts
    return None


def _sync_profile_and_cards(page: Page, acc_key: str, rec: dict):
    try:
        if _open_profile_menu(page):
            menu_text = page.locator("body").inner_text(timeout=3000)
            m_lvl = re.search(r"(\d+)\s*ур\.", menu_text, re.I)
            if m_lvl:
                rec["level"] = int(m_lvl.group(1))
            if not rec.get("slug"):
                href = page.evaluate(
                    """() => {
                        const a = document.querySelector("a[href^='/users/']");
                        return a ? a.getAttribute('href') : '';
                    }"""
                )
                if href:
                    m_slug = re.match(r"^/users/([^/?#]+)", href)
                    if m_slug:
                        rec["slug"] = m_slug.group(1)
            page.keyboard.press("Escape")
            _human_pause(0.4, 0.8)
    except Exception as e:
        log(f"[{acc_key}] Profile menu parse warning: {e}", "WARN")

    try:
        page.goto(URLS["hardcore_pack"], wait_until="domcontentloaded", timeout=30_000)
        _human_pause(1.2, 2.0)
        body_txt = page.locator("body").inner_text(timeout=3000)
        m_bal = re.search(r"Баланс:\s*(\d+)", body_txt)
        if m_bal:
            rec["coins"] = int(m_bal.group(1))
    except Exception:
        pass

    if rec.get("slug"):
        cards_counts = _fetch_all_user_cards(page, rec["slug"], acc_key)
        if cards_counts is not None:
            rec["cards"] = cards_counts
            log(
                f"[{acc_key}] ({rec['slug']}) Lv.{rec['level']} | Coins: {rec['coins']} | "
                f"Cards: {sum(cards_counts.values())} (S:{cards_counts['S']} A:{cards_counts['A']} B:{cards_counts['B']})"
            )


def _normalize_manga_slug(href: str) -> str | None:
    if not href:
        return None
    m = re.search(r"/manga/([^/?#]+)", href)
    return m.group(1) if m else None


def _check_title_valid(page: Page, slug: str, state: dict) -> bool:
    if slug in state.get("bad_titles", []):
        return False
    try:
        page.goto(f"{BASE_URL}/manga/{slug}", wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.2, 2.0)
        _dismiss_age_gate(page)
        txt = page.locator("body").inner_text(timeout=3000)
        if (
            "Как ты обнаружил" in txt
            or "страницу, которой нет" in txt
            or "Главы удалены по требованию правообладателя" in txt
        ):
            if slug not in state.setdefault("bad_titles", []):
                state["bad_titles"].append(slug)
            return False
        return True
    except Exception:
        return False


def _ensure_manhua_bookmarks(page: Page, acc_key: str, rec: dict, state: dict, min_count: int = 3):
    slug = rec.get("slug")
    if not slug:
        return
    try:
        page.goto(f"{BASE_URL}/users/{slug}/bookmarks", wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        raw_links = page.eval_on_selector_all(
            "a[href*='/manga/']",
            "els => [...new Set(els.map(e => e.getAttribute('href')))]",
        )
        existing_slugs = {s for s in (_normalize_manga_slug(h) for h in raw_links) if s}
        if len(existing_slugs) >= min_count:
            return

        log(f"[{acc_key}] Populating manhua bookmarks ({len(existing_slugs)}/{min_count})...")
        page.goto(URLS["manhua_chapters"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        catalog_links = page.eval_on_selector_all(
            "a[href*='/manga/']",
            "els => [...new Set(els.map(e => e.getAttribute('href')))].slice(0, 25)",
        )
        added = len(existing_slugs)
        for href in catalog_links:
            if added >= min_count:
                break
            t_slug = _normalize_manga_slug(href)
            if not t_slug or t_slug in existing_slugs:
                continue
            if not _check_title_valid(page, t_slug, state):
                continue
            try:
                add_btn = page.locator("button:has-text('Добавить в список'), button.bookmark-collection__ellipsis").first
                if add_btn.is_visible(timeout=2500):
                    add_btn.click()
                    _human_pause(0.6, 1.2)
                    opt = page.locator(".dropdown-menu button:has-text('Читаю'), [role='menuitem']:has-text('Читаю'), text=Читаю").first
                    if opt.is_visible(timeout=2000):
                        opt.click()
                        _human_pause(1.2, 2.0)
                        existing_slugs.add(t_slug)
                        added += 1
                        log(f"[{acc_key}] Added manhua bookmark: {t_slug}")
            except Exception:
                continue
    except Exception as e:
        log(f"[{acc_key}] Bookmark setup warning: {e}", "WARN")


def _try_collect_card_drop(page: Page, acc_key: str) -> bool:
    """
    Verified 2-stage Senkuro card drop collection:
    Stage 1: Click visible `.cards-drop` element.
    Stage 2: Wait ~0.8s and click 'Нажми, чтобы продолжить' to dismiss reward overlay.
    """
    selectors = [
        ".cards-drop",
        "[class*='cards-drop']",
        "[class*='card-drop' i]",
        "[data-testid*='card-drop' i]",
    ]
    for sel in selectors:
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=400):
                el.click()
                time.sleep(0.8)
                # Stage 2: close reward modal
                for _ in range(5):
                    cont = page.locator("text=Нажми, чтобы продолжить").first
                    if cont.is_visible(timeout=600):
                        cont.click()
                        _human_pause(0.6, 1.2)
                        break
                    time.sleep(0.4)
                log(f"[{acc_key}] Collected card drop (2-stage verified)!")
                return True
        except Exception:
            continue
    return False


def _pick_available_bookmark(slugs: list[str], rec: dict) -> str | None:
    now = time.time()
    cooldowns = rec.setdefault("title_cooldowns", {})
    # Prune expired 12h cooldowns
    for s in list(cooldowns.keys()):
        if now >= float(cooldowns[s]):
            cooldowns.pop(s, None)
    available = [s for s in slugs if s not in cooldowns]
    if not available and slugs:
        # Protection against stalling if all bookmarks are on cooldown
        cooldowns.clear()
        available = list(slugs)
    return random.choice(available[:6]) if available else None


def _farm_one_card_drop(page: Page, acc_key: str, rec: dict, state: dict) -> bool:
    slug = rec.get("slug")
    if not slug:
        return False

    _ensure_manhua_bookmarks(page, acc_key, rec, state)
    try:
        page.goto(f"{BASE_URL}/users/{slug}/bookmarks", wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        raw_links = page.eval_on_selector_all(
            "a[href*='/manga/']",
            "els => [...new Set(els.map(e => e.getAttribute('href')))]",
        )
        manga_slugs = [s for s in (_normalize_manga_slug(h) for h in raw_links) if s]
        target_slug = _pick_available_bookmark(manga_slugs, rec)
        if not target_slug or not _check_title_valid(page, target_slug, state):
            return False

        read_btn = page.locator("a:has-text('Читать'), button:has-text('Читать'), a:has-text('Продолжить')").first
        if not read_btn.is_visible(timeout=4000):
            return False
        read_btn.click()
        _human_pause(2.0, 3.5)

        chapters_read = 0
        card_dropped = False

        while chapters_read < CHAPTERS_PER_DROP and not card_dropped:
            # Try native auto-scroll button first, else smooth-scroll
            try:
                auto_btn = page.locator("button[title*='авто' i], button[aria-label*='scroll' i], button[aria-label*='play' i]").first
                if auto_btn.is_visible(timeout=800):
                    auto_btn.click()
            except Exception:
                pass

            for _ in range(18):
                page.mouse.wheel(0, random.randint(650, 950))
                time.sleep(random.uniform(0.9, 1.5))
                if _try_collect_card_drop(page, acc_key):
                    card_dropped = True
                    break

            if card_dropped:
                break

            chapters_read += 1
            # Check if reached end of manga ('Перейти к тайтлу')
            end_btn = page.locator("a:has-text('Перейти к тайтлу'), button:has-text('Перейти к тайтлу')").first
            try:
                if end_btn.is_visible(timeout=800):
                    rec["title_cooldowns"][target_slug] = time.time() + TITLE_FINISHED_COOLDOWN_SECONDS
                    log(f"[{acc_key}] Finished {target_slug}; set 12h cooldown.")
                    break
            except Exception:
                pass

            next_btn = page.locator("a:has-text('Следующая глава'), button:has-text('Следующая глава'), a[aria-label*='Next' i]").first
            try:
                if next_btn.is_visible(timeout=2500):
                    next_btn.click()
                    _human_pause(1.8, 3.0)
                else:
                    break
            except Exception:
                break

        rec["last_drop_ts"] = time.time()
        rec["drops_today"] = int(rec.get("drops_today", 0)) + 1
        log(f"[{acc_key}] Farming cycle done (chapters={chapters_read}, drop_clicked={card_dropped}, drops_today={rec['drops_today']}/{rec['drops_target']}).")
        return True
    except Exception as e:
        log(f"[{acc_key}] Card drop farming error: {e}", "WARN")
        return False


def _do_quest_subscribe_team(page: Page, acc_key: str):
    try:
        page.goto(URLS["team_sub"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        sub_btn = page.locator("button:has-text('Подписаться')").first
        if sub_btn.is_visible(timeout=3000):
            sub_btn.click()
            _human_pause(1.5, 2.5)
        unsub_menu = page.locator("button:has-text('Вы подписаны')").first
        if unsub_menu.is_visible(timeout=3000):
            unsub_menu.click()
            _human_pause(0.8, 1.5)
            unsub_confirm = page.locator("text=Отписаться").first
            if unsub_confirm.is_visible(timeout=2000):
                unsub_confirm.click()
                _human_pause(0.8, 1.2)
        log(f"[{acc_key}] Quest done: subscribe/unsubscribe team.")
    except Exception as e:
        log(f"[{acc_key}] Team subscribe quest warning: {e}", "WARN")


def _do_quest_rate_and_share(page: Page, acc_key: str, state: dict, do_rate: bool, do_share: bool):
    try:
        page.goto(URLS["latest_manga"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        links = page.eval_on_selector_all(
            "a[href*='/manga/']",
            "els => [...new Set(els.map(e => e.getAttribute('href')))].slice(0, 10)",
        )
        done = 0
        for href in links:
            if done >= 3:
                break
            t_slug = _normalize_manga_slug(href)
            if not t_slug or not _check_title_valid(page, t_slug, state):
                continue
            if do_share:
                try:
                    share_btn = page.locator("button:has-text('Поделиться')").first
                    if share_btn.is_visible(timeout=2000):
                        share_btn.click()
                        _human_pause(1.5, 2.2)
                        page.keyboard.press("Escape")
                        _human_pause(0.6, 1.0)
                except Exception:
                    pass
            if do_rate:
                try:
                    rate_btn = page.locator("button:has-text('Оценить'), button:has-text('Оценка')").first
                    if rate_btn.is_visible(timeout=2000):
                        rate_btn.click()
                        _human_pause(0.8, 1.4)
                        star = str(random.choice([7, 8, 9]))
                        page.locator(f"button:has-text('{star}')").first.click()
                        _human_pause(0.5, 1.0)
                        confirm = page.locator("div[role='dialog'] button:has-text('Оценить')").first
                        if confirm.is_visible(timeout=2000):
                            confirm.click()
                            _human_pause(1.0, 1.5)
                except Exception:
                    pass
            done += 1
        log(f"[{acc_key}] Quest done: rate={do_rate}, share={do_share} on {done} titles.")
    except Exception as e:
        log(f"[{acc_key}] Rate/share quest warning: {e}", "WARN")


def _do_quest_like_comments(page: Page, acc_key: str, state: dict, target: int = 10):
    try:
        page.goto(URLS["manhua_chapters"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.2)
        first_href = page.eval_on_selector("a[href*='/manga/']", "el => el ? el.getAttribute('href') : ''")
        t_slug = _normalize_manga_slug(first_href or "")
        if not t_slug or not _check_title_valid(page, t_slug, state):
            return
        comm_tab = page.locator("button:has-text('Комментарии'), a:has-text('Комментарии')").first
        if comm_tab.is_visible(timeout=3000):
            comm_tab.click()
            _human_pause(1.5, 2.5)
        liked = 0
        for _ in range(4):
            if liked >= target:
                break
            like_btns = page.locator("button[aria-label*='лайк' i], button[aria-label*='like' i], button:has(svg[class*='thumb' i])")
            count = like_btns.count()
            for i in range(count):
                if liked >= target:
                    break
                try:
                    btn = like_btns.nth(i)
                    parent_text = btn.locator("xpath=ancestor::div[3]").inner_text(timeout=500)
                    if "Комментарий удалён" in parent_text:
                        continue
                    btn.click()
                    liked += 1
                    _human_pause(0.5, 1.2)
                except Exception:
                    continue
            page.mouse.wheel(0, 800)
            _human_pause(1.0, 1.6)
        log(f"[{acc_key}] Quest done: liked {liked} comments.")
    except Exception as e:
        log(f"[{acc_key}] Like comments quest warning: {e}", "WARN")


def _do_quest_contest_votes(page: Page, acc_key: str, rec: dict, target: int = 10):
    """
    Votes randomly on /contests/pending-cards using the verified vertical-proportion filter
    (width 80..380px, height > width, top > 120) so wide wrapper containers are never clicked.
    """
    try:
        page.goto(URLS["contest"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        votes = 0
        while votes < target:
            body = page.locator("body").inner_text(timeout=2000)
            if "Нет активных турниров карточек" in body:
                rec["contest_retry_ts"] = time.time() + 3600
                log(f"[{acc_key}] Contest empty after {votes} votes; will retry in 1h.")
                return
            clicked = page.evaluate(
                """() => {
                    const candidates = [...document.querySelectorAll("[class*='card' i], main button:has(img)")].filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.top > 120 && r.width >= 80 && r.width <= 380 && r.height > r.width;
                    });
                    if (candidates.length < 2) return false;
                    const pick = candidates[Math.floor(Math.random() * Math.min(2, candidates.length))];
                    pick.click();
                    return true;
                }"""
            )
            if not clicked:
                break
            votes += 1
            _human_pause(1.2, 2.2)
        log(f"[{acc_key}] Quest done: voted {votes} times in card contest.")
    except Exception as e:
        log(f"[{acc_key}] Contest quest warning: {e}", "WARN")


def _run_forge_craft(page: Page, acc_key: str, rec: dict, max_crafts: int = FORGE_DAILY_LIMIT):
    now = time.time()
    if now >= float(rec.get("forge_reset_ts", 0)):
        rec["forge_used_today"] = 0
    remaining = max(0, max_crafts - int(rec.get("forge_used_today", 0)))
    if remaining <= 0:
        return

    try:
        page.goto(URLS["forge_craft"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        body = page.locator("body").inner_text(timeout=3000)
        m_lim = re.search(r"Осталось попыток:\s*(\d+)\s*из\s*\d+", body)
        if m_lim:
            site_left = int(m_lim.group(1))
            remaining = min(remaining, site_left)
            if site_left == 0:
                rec["forge_used_today"] = FORGE_DAILY_LIMIT
                return

        crafts_done = 0
        for _ in range(remaining):
            select_btn = page.locator("button:has-text('Выбрать карты')").first
            if not select_btn.is_visible(timeout=2500):
                break
            select_btn.click()
            _human_pause(1.2, 2.0)

            picked = page.evaluate(
                """(allowedRanks) => {
                    const items = [...document.querySelectorAll("[role='dialog'] [class*='card' i], [role='dialog'] button:has(img)")];
                    const byRank = {};
                    for (const el of items) {
                        const txt = (el.innerText || '').trim();
                        const m = txt.match(/\\b([FDCBA])\\b/);
                        const rank = m ? m[1] : null;
                        if (!rank || !allowedRanks.includes(rank)) continue;
                        const name = txt.replace(/\\s+/g, ' ');
                        byRank[rank] = byRank[rank] || [];
                        if (!byRank[rank].some(x => x.name === name)) {
                            byRank[rank].push({ el, name });
                        }
                    }
                    for (const r of allowedRanks) {
                        if ((byRank[r] || []).length >= 3) {
                            byRank[r].slice(0, 3).forEach(x => x.el.click());
                            return r;
                        }
                    }
                    return null;
                }""",
                CRAFTABLE_RANKS,
            )
            if not picked:
                page.keyboard.press("Escape")
                break
            _human_pause(0.8, 1.5)
            confirm_btn = page.locator("button:has-text('Переплавить'), button:has-text('Подтвердить')").first
            if confirm_btn.is_visible(timeout=2500):
                confirm_btn.click()
                _human_pause(2.0, 3.0)
                crafts_done += 1
                rec["forge_used_today"] = int(rec.get("forge_used_today", 0)) + 1
                if rec["forge_used_today"] == 1:
                    rec["forge_reset_ts"] = time.time() + 24 * 3600 + 300
            else:
                break
        if crafts_done:
            log(f"[{acc_key}] Forged {crafts_done} upgrades.")
    except Exception as e:
        log(f"[{acc_key}] Forge craft warning: {e}", "WARN")


def _run_forge_split_once(page: Page, acc_key: str):
    try:
        page.goto(URLS["forge_split"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.2)
        select_btn = page.locator("button:has-text('Выбрать карты')").first
        if not select_btn.is_visible(timeout=2500):
            return
        select_btn.click()
        _human_pause(1.0, 1.8)
        picked = page.evaluate(
            """() => {
                const items = [...document.querySelectorAll("[role='dialog'] [class*='card' i], [role='dialog'] button:has(img)")];
                for (const rank of ['D', 'C']) {
                    const hit = items.find(el => (el.innerText || '').includes(rank));
                    if (hit) { hit.click(); return rank; }
                }
                return null;
            }"""
        )
        if not picked:
            page.keyboard.press("Escape")
            return
        _human_pause(0.8, 1.4)
        split_btn = page.locator("button:has-text('Расколоть')").first
        if split_btn.is_visible(timeout=2500):
            split_btn.click()
            _human_pause(2.0, 3.0)
            log(f"[{acc_key}] Split 1 {picked}-rank card for quest.")
    except Exception as e:
        log(f"[{acc_key}] Forge split warning: {e}", "WARN")


def _process_personal_quests(page: Page, acc_key: str, rec: dict, state: dict):
    try:
        page.goto(URLS["home"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.2, 2.0)
        if not _open_profile_menu(page):
            return
        page.locator("text=Задания").first.click()
        _human_pause(1.5, 2.5)

        personal_tab = page.locator("button:has-text('Личные'), [role='tab']:has-text('Личные')").first
        if personal_tab.is_visible(timeout=2000):
            personal_tab.click()
            _human_pause(0.8, 1.4)

        modal_text = page.locator("[role='dialog'], main").first.inner_text(timeout=3000)
        page.keyboard.press("Escape")
        _human_pause(0.5, 1.0)

        flags = classify_quests(modal_text)
        if flags["subscribe_team"]:
            _do_quest_subscribe_team(page, acc_key)
        if flags["rate_titles"] or flags["share_titles"]:
            _do_quest_rate_and_share(page, acc_key, state, do_rate=flags["rate_titles"], do_share=flags["share_titles"])
        if flags["like_comments"]:
            _do_quest_like_comments(page, acc_key, state, target=10)
        if flags["contest_votes"] and time.time() >= float(rec.get("contest_retry_ts", 0)):
            _do_quest_contest_votes(page, acc_key, rec, target=10)
        if flags["forge_split"]:
            _run_forge_split_once(page, acc_key)
        if flags["add_bookmark"]:
            _ensure_manhua_bookmarks(page, acc_key, rec, state, min_count=6)

        rec["quests_checked_date"] = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
    except Exception as e:
        log(f"[{acc_key}] Quests processing warning: {e}", "WARN")


def _roll_hardcore_packs(page: Page, acc_key: str, rec: dict):
    try:
        page.goto(URLS["hardcore_pack"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        rolls = 0
        while rolls < 20:
            body = page.locator("body").inner_text(timeout=2500)
            m_bal = re.search(r"Баланс:\s*(\d+)", body)
            if not m_bal:
                break
            bal = int(m_bal.group(1))
            rec["coins"] = bal
            if bal < HARDCORE_PACK_COST:
                break

            roll_btn = page.locator("button:has-text('480')").first
            if not roll_btn.is_visible(timeout=2500):
                break
            roll_btn.click()
            _human_pause(2.5, 4.0)

            page.evaluate(
                """(rankOrder) => {
                    const choices = [...document.querySelectorAll("[role='dialog'] button:has(img), [class*='pack' i] button:has(img)")];
                    if (choices.length < 2) return;
                    let bestIdx = 0;
                    let bestScore = 999;
                    choices.slice(0, 2).forEach((el, idx) => {
                        const txt = (el.innerText || '');
                        for (let i = 0; i < rankOrder.length; i++) {
                            if (new RegExp('\\\\b' + rankOrder[i] + '\\\\b').test(txt)) {
                                if (i < bestScore) { bestScore = i; bestIdx = idx; }
                                break;
                            }
                        }
                    });
                    choices[bestIdx].click();
                }""",
                RANK_ORDER,
            )
            _human_pause(1.8, 2.8)
            rolls += 1
        if rolls:
            log(f"[{acc_key}] Sunday Hardcore packs opened: {rolls} (coins left: {rec['coins']}).")
        rec["sunday_pack_date"] = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
    except Exception as e:
        log(f"[{acc_key}] Hardcore pack warning: {e}", "WARN")


def _activate_pending_promos(page: Page, acc_key: str, state: dict):
    queue = state.get("promo_queue", [])
    if not queue:
        return
    for item in queue:
        if acc_key in item.get("activated_by", []):
            continue
        code = item["code"]
        try:
            page.goto(URLS["home"], wait_until="domcontentloaded", timeout=25_000)
            _human_pause(1.0, 2.0)
            if not _open_profile_menu(page):
                continue
            page.locator("text=Активировать промокод").first.click()
            _human_pause(1.0, 1.8)
            inp = page.locator("input[placeholder*='код' i], [role='dialog'] input").first
            inp.fill(code)
            _human_pause(0.6, 1.2)
            page.locator("button:has-text('Окей')").first.click()
            _human_pause(1.8, 2.5)
            item.setdefault("activated_by", []).append(acc_key)
            log(f"[{acc_key}] Submitted promo code: {code}")
            page.keyboard.press("Escape")
        except Exception as e:
            log(f"[{acc_key}] Promo activation warning for {code}: {e}", "WARN")


def run_account_cycle(
    browser: Browser,
    acc: dict,
    proxy_url: str | None,
    state: dict,
    sessions: dict,
    is_sunday: bool,
    proxy_pool=None,
    diag_tracker: dict | None = None,
):
    acc_key = acc["key"]
    rec = _ensure_acc_record(state, acc_key)
    today_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")

    if rec.get("drops_date") != today_str:
        rec["drops_date"] = today_str
        rec["drops_today"] = 0
        rec["drops_target"] = random.randint(4, 5)

    ctx = _create_context(browser, proxy_url, sessions.get(acc_key))
    page = ctx.new_page()
    try:
        try:
            resp = page.goto(URLS["home"], wait_until="domcontentloaded", timeout=35_000)
            if resp and resp.status >= 500:
                raise SenkuroSiteError(f"HTTP {resp.status} on senkuro.com")
        except PWTimeout:
            raise SenkuroSiteError("Timeout opening senkuro.com")

        _human_pause(1.5, 2.5)
        if not _is_logged_in(page):
            token_val, native_cookies, err_png, last_diag = None, [], None, ""
            active_proxy = proxy_url
            for attempt in range(1, 3):
                token_val, native_cookies, err_png, last_diag = login_via_native_chrome(acc, active_proxy)
                if token_val or any(c.get("name") == "access_token" and c.get("value") for c in (native_cookies or [])):
                    break
                if attempt == 1:
                    if proxy_pool is not None:
                        log(f"[{acc_key}] Rotating to fresh Opera VPN IP for attempt 2/2...", "WARN")
                        new_proxy = proxy_pool.rotate_proxy(acc_key, acc["index"])
                        if new_proxy:
                            active_proxy = new_proxy
                    else:
                        log(f"[{acc_key}] Retrying native Chrome login (attempt 2/2)...", "WARN")

            pw_cookies = convert_cdp_cookies_to_playwright(token_val, native_cookies)
            if pw_cookies:
                ctx.add_cookies(pw_cookies)
                page.goto(URLS["home"], wait_until="domcontentloaded", timeout=35_000)
                _human_pause(2.0, 3.0)

            if not _is_logged_in(page):
                log(f"[{acc_key}] Login failed after native Chrome attempts. Diag: {last_diag[:240]}", "ERROR")
                if err_png and diag_tracker is not None and not diag_tracker.get("sent_login_png"):
                    diag_tracker["sent_login_png"] = True
                    send_photo_bytes(
                        err_png,
                        f"Диагностика входа ({acc_key}): {last_diag[:260]}",
                    )
                return
            log(f"[{acc_key}] Session verified on senkuro.com and saved.")
            sessions[acc_key] = ctx.storage_state()
            save_sessions(sessions)

        _sync_profile_and_cards(page, acc_key, rec)
        _activate_pending_promos(page, acc_key, state)

        # Populate manhua bookmarks if empty, and run Personal quests every day (including Sunday)
        _ensure_manhua_bookmarks(page, acc_key, rec, state)
        if rec.get("quests_checked_date") != today_str or (
            float(rec.get("contest_retry_ts", 0)) > 0
            and time.time() >= float(rec.get("contest_retry_ts", 0))
        ):
            _process_personal_quests(page, acc_key, rec, state)

        if is_sunday:
            # Sunday: no card-drop reading farm; Hardcore packs + Forge
            if rec.get("sunday_pack_date") != today_str:
                _roll_hardcore_packs(page, acc_key, rec)
            _run_forge_craft(page, acc_key, rec)
        else:
            cooldown_ok = (time.time() - float(rec.get("last_drop_ts", 0))) >= DROP_COOLDOWN_SECONDS
            if cooldown_ok and rec["drops_today"] < rec["drops_target"]:
                _farm_one_card_drop(page, acc_key, rec, state)
            _run_forge_craft(page, acc_key, rec)

        _sync_profile_and_cards(page, acc_key, rec)

        rec["last_active_ts"] = time.time()
        sessions[acc_key] = ctx.storage_state()
        save_sessions(sessions)
        save_state(state)
    finally:
        try:
            ctx.close()
        except Exception:
            pass
