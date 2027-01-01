import calendar
import math
import json
import random
import re
import time
from collections import Counter
from datetime import datetime
from playwright.sync_api import Browser, BrowserContext, Page, TimeoutError as PWTimeout

from config import (
    ACCOUNT_SLUGS,
    APP_ID,
    APP_VERSION,
    BASE_URL,
    CHAPTERS_PER_DROP,
    CRAFTABLE_RANKS,
    DROP_COOLDOWN_SECONDS,
    FORGE_DAILY_LIMIT,
    GRAPHQL_URL,
    HARDCORE_PACK_COST,
    HARDCORE_PACK_SLUG,
    KYIV_TZ,
    MAIN_USER,
    RANK_ORDER,
    RANK_PRIORITY,
    TITLE_FINISHED_COOLDOWN_SECONDS,
    TRADE_MIN_LEVEL,
    URLS,
)
import traceback
from crypto_db import log, save_acc_quests, save_sessions, save_state, trace_event, update_acc_summary_meta
from native_auth import convert_cdp_cookies_to_playwright, login_via_camoufox
from tg_bot import send_message, send_photo_bytes


class SenkuroSiteError(Exception):
    """Raised when Senkuro appears down or unreachable (triggers outage check)."""


# ==============================================================================
# VERIFIED SENKURO GRAPHQL QUERIES & MUTATIONS (ported from working Senkuro API)
# ==============================================================================

GQL_FETCH_VIEWER = """
query fetchViewer {
  viewer {
    sessionId
    user {
      id
      slug
      name
      points
      credits
      level
      subscriptionTier
    }
  }
}
"""

GQL_FETCH_USER_BY_SLUG = """
query fetchUserBySlug($slug: String!) {
  user(slug: $slug) {
    id
    slug
    name
    points
    credits
    level
  }
}
"""

GQL_FETCH_USER_CARDS_FULL = """
query fetchUserCards($userId: ID!, $after: String, $modifier: UserCardModifierFilter) {
  userCards(
    first: 20
    after: $after
    userId: $userId
    modifier: $modifier
    orderBy: { field: CREATED_AT, direction: DESC }
  ) {
    edges {
      node {
        userId
        cardId
        quantity
        modifier
        shard
        locked
        card {
          id
          slug
          rank
          animated
          titles {
            lang
            content
          }
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

GQL_FETCH_FORGE_SLOTS = """
query fetchForgeCardsSlots($mode: ForgeCardMode!) {
  forgeCardsSlots(mode: $mode) {
    baseSlots
    subscriptionSlots
    used
    available
    resetAt
  }
}
"""

GQL_FORGE_CARDS = """
mutation forgeCards($input: ForgeCardInput!) {
  forgeCards(input: $input) {
    userId
    newCards {
      quantity
      modifier
      shard
      card {
        id
        slug
        rank
      }
    }
  }
}
"""

GQL_FETCH_PACK_AND_PENDING = """
query fetchPackAndPending($slug: String!) {
  cardPack(slug: $slug) {
    id
    slug
    points
    credits
    pickCount
    pickLimit
    subscriptionPick
  }
  viewerPendingCardPackOpens {
    id
    completedAt
    pack {
      id
      subscriptionPick
      pickLimit
    }
    resultCards {
      id
      slug
      rank
      animated
      titles {
        lang
        content
      }
    }
  }
}
"""

GQL_OPEN_CARD_PACK = """
mutation openCardPack($input: OpenCardPackInput!) {
  openCardPack(input: $input) {
    opens {
      id
      completedAt
      pack {
        id
        subscriptionPick
        pickLimit
      }
      resultCards {
        id
        slug
        rank
        animated
        titles {
          lang
          content
        }
      }
    }
  }
}
"""

GQL_BULK_CHOOSE_PACK_OPEN = """
mutation bulkChooseCardPackOpen($input: BulkChooseCardPackOpenInput!) {
  bulkChooseCardPackOpen(input: $input) {
    success
  }
}
"""

GQL_REDEEM_PROMO = """
mutation redeemRedemption($input: RedeemRedemptionInput!) {
  redeemRedemption(input: $input) {
    points
    experience
  }
}
"""

NON_IDEMPOTENT_OPS = {"openCardPack", "forgeCards", "redeemRedemption"}


def _human_pause(a: float = 0.8, b: float = 2.0):
    time.sleep(random.uniform(a, b))

def _dom_snapshot(page: Page) -> dict:
    """Captures compact sanitized DOM context (title, buttons, links, alerts) whenever a step fails."""
    try:
        return page.evaluate(
            """() => {
                const btns = Array.from(document.querySelectorAll('button, [role="button"], a.button--accent'))
                    .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                    .map(el => (el.innerText || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim())
                    .filter(Boolean).slice(0, 20);
                const hdr = Array.from(document.querySelectorAll('header button, header a, header [role="button"]'))
                    .map(el => {
                        const r = el.getBoundingClientRect();
                        return {
                            t: (el.innerText || el.getAttribute('aria-label') || el.className || '').toString().replace(/\s+/g, ' ').trim().slice(0, 40),
                            x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height)
                        };
                    }).slice(0, 12);
                const body = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim().slice(0, 260);
                return { title: document.title || '', buttons: btns, header: hdr, body_snippet: body };
            }"""
        )
    except Exception as e:
        return {"snapshot_err": str(e)}


def _strip_bad_gql_field(query_str: str, bad_field: str) -> str:
    # Remove either a nested block or a scalar field line safely
    pat_block = re.compile(r"\b" + re.escape(bad_field) + r"\s*\{")
    m = pat_block.search(query_str)
    if m:
        start_idx = m.start()
        brace_open = query_str.find("{", start_idx)
        depth = 0
        for i in range(brace_open, len(query_str)):
            if query_str[i] == "{":
                depth += 1
            elif query_str[i] == "}":
                depth -= 1
                if depth == 0:
                    return query_str[:start_idx] + query_str[i + 1:]
    return re.sub(r"(?m)^\s*" + re.escape(bad_field) + r"\s*$", "", query_str)


def gql_call(page: Page, query: str, variables: dict | None = None, operation_name: str | None = None) -> dict:
    """
    Verified 2-tier GraphQL caller with automatic Bearer token extraction,
    Playwright ContextAPI fallback (CORS-immune), and auto-healing for unknown fields.
    """
    cur_query = query
    is_mutation_once = str(operation_name or "") in NON_IDEMPOTENT_OPS
    max_attempts = 1 if is_mutation_once else 3

    for attempt in range(max_attempts):
        payload: dict = {"query": cur_query, "variables": variables or {}}
        if operation_name:
            payload["operationName"] = operation_name

        eval_out = {"res": {}, "token": ""}
        try:
            eval_out = page.evaluate(
                """async ({ apiUrl, appVersion, appId, bodyPayload }) => {
                    function getCookie(name) {
                        const m = document.cookie.match(new RegExp('(?:^|; )' + name.replace(/([.$?*|{}()\\[\\]\\\\/+^])/g, '\\\\$1') + '=([^;]*)'));
                        return m ? decodeURIComponent(m[1]) : '';
                    }
                    let token = getCookie('access_token') || getCookie('token') || '';
                    if (!token) {
                        try {
                            for (let i = 0; i < localStorage.length; i++) {
                                const k = localStorage.key(i) || '';
                                const v = localStorage.getItem(k) || '';
                                if (k.toLowerCase().includes('token') && v.length > 20 && !v.startsWith('{')) {
                                    token = v.replace(/^"|"$/g, '');
                                    break;
                                }
                            }
                        } catch (e) {}
                    }
                    const headers = {
                        'Content-Type': 'application/json',
                        'Accept': 'application/json',
                        'App-Version': appVersion,
                        'App-Id': appId
                    };
                    if (token) {
                        headers['Authorization'] = token.startsWith('Bearer ') ? token : ('Bearer ' + token);
                    }
                    try {
                        const resp = await fetch(apiUrl, {
                            method: 'POST',
                            headers: headers,
                            credentials: 'include',
                            cache: 'no-store',
                            body: JSON.stringify(bodyPayload)
                        });
                        const json = await resp.json();
                        return { res: json, token: token };
                    } catch (err) {
                        return { res: { errors: [{ message: String(err) }] }, token: token };
                    }
                }""",
                {"apiUrl": GRAPHQL_URL, "appVersion": APP_VERSION, "appId": APP_ID, "bodyPayload": payload},
            )
        except Exception as e_eval:
            eval_out = {"res": {"errors": [{"message": str(e_eval)}]}, "token": ""}

        res = (eval_out or {}).get("res") or {}
        extracted_token = str((eval_out or {}).get("token") or "")
        errs = res.get("errors") or []
        err_msgs = " | ".join(str(e.get("message") or "") for e in errs if isinstance(e, dict))

        # Tier 2 fallback: Playwright context.request.post (immune to CORS)
        if errs and any(w in err_msgs for w in ("Failed to fetch", "NetworkError", "Load failed", "Target closed", "Execution context")):
            try:
                pw_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "App-Version": APP_VERSION,
                    "App-Id": APP_ID,
                    "Origin": "https://senkuro.com",
                    "Referer": "https://senkuro.com/",
                }
                if extracted_token:
                    pw_headers["Authorization"] = extracted_token if extracted_token.startswith("Bearer ") else f"Bearer {extracted_token}"
                pw_resp = page.context.request.post(
                    GRAPHQL_URL,
                    headers=pw_headers,
                    data=json.dumps(payload),
                    timeout=15000,
                )
                if pw_resp.ok:
                    pw_json = pw_resp.json()
                    if isinstance(pw_json, dict):
                        res = pw_json
                        errs = res.get("errors") or []
                        err_msgs = " | ".join(str(e.get("message") or "") for e in errs if isinstance(e, dict))
            except Exception:
                pass

        if not errs:
            return res

        m_bad = re.search(r'(?:Cannot query field|Unknown field) "([A-Za-z0-9_]+)"', err_msgs)
        if m_bad:
            bad_f = m_bad.group(1)
            new_q = _strip_bad_gql_field(cur_query, bad_f)
            if new_q != cur_query:
                cur_query = new_q
                continue

        if any(w in err_msgs for w in ("502", "503", "504", "upstream", "Failed to fetch", "NetworkError")) and attempt < max_attempts - 1:
            time.sleep(1.5)
            continue
        break
    return res


def _ensure_acc_record(state: dict, acc_key: str, slug_hint: str = "") -> dict:
    accs = state.setdefault("accounts", {})
    rec = accs.setdefault(acc_key, {
        "slug": slug_hint,
        "user_id": "",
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
        "title_cooldowns": {},
        "last_active_ts": 0.0,
        "last_ip": "",
    })
    rec.setdefault("title_cooldowns", {})
    rec.setdefault("user_id", "")
    rec.setdefault("last_ip", "")
    if not rec.get("slug") and slug_hint:
        rec["slug"] = slug_hint
    return rec


_QUEST_IGNORE_KEYWORDS = (
    "аниме", "эпизод", "аватар", "баннер", "рамк", "объедин",
    "друз", "получить ответ", "лайков на комментар", "оставить", "написать",
)

_QUEST_DAILY_MAX = {
    "share_titles": 10,
    "rate_titles": 10,
    "like_comments": 20,
    "contest_votes": 25,
    "subscribe_team": 1,
    "forge_split": 1,
    "add_bookmark": 3,
}
_QUEST_MONTHLY_FEASIBLE_PER_DAY = {
    "share_titles": 15,
    "rate_titles": 15,
    "like_comments": 25,
    "contest_votes": 25,
    "subscribe_team": 1,
    "forge_split": 5,
    "add_bookmark": 3,
}


def _map_quest_action(title_lower: str) -> str:
    if any(bad in title_lower for bad in _QUEST_IGNORE_KEYWORDS):
        return "ignored"
    if "оценить" in title_lower and "комментар" in title_lower:
        return "ignored"
    if "оценить" in title_lower and "тайтл" in title_lower:
        return "rate_titles"
    if "поделиться" in title_lower and "тайтл" in title_lower:
        return "share_titles"
    if "подписаться на команду" in title_lower:
        return "subscribe_team"
    if "проголосовать за" in title_lower and "карт" in title_lower:
        return "contest_votes"
    if "расколоть" in title_lower:
        return "forge_split"
    if "добавить" in title_lower and "заклад" in title_lower:
        return "add_bookmark"
    return "passive_or_other"


def extract_quests_slice(body_text: str) -> str:
    """Strips profile/footer noise and keeps only the 'Задания' modal section."""
    idx = body_text.rfind("Задания")
    if idx != -1:
        return body_text[idx:].strip()
    return body_text.strip()


def parse_quests_structured(modal_text: str) -> dict:
    """
    Parses the Personal ('Личные') quests modal text into structured Daily, Weekly, and Monthly lists
    with exact done/target progress and mapped action.
    """
    clean = extract_quests_slice(modal_text)
    raw_lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    sections = {"daily": [], "weekly": [], "monthly": []}
    current_sec = "daily"
    seen_titles = set()

    i = 0
    while i < len(raw_lines):
        ln = raw_lines[i]
        low = ln.lower()
        if low.startswith("ежедневн"):
            current_sec = "daily"
            i += 1
            continue
        if low.startswith("еженедельн"):
            current_sec = "weekly"
            i += 1
            continue
        if low.startswith("ежемесячн"):
            current_sec = "monthly"
            i += 1
            continue

        # Look ahead up to 5 lines for "X из Y" or "Выполнено"
        is_quest_header = (
            len(ln) >= 8
            and not low.startswith(("задания", "личные", "гильдийские", "сбросятся", "награда", "из", "посетить", "версия"))
            and not re.fullmatch(r"\d+", ln)
        )
        if is_quest_header:
            window = raw_lines[i + 1 : i + 6]
            joined = " ".join(window)
            m_prog = re.search(r"(\d+)\s+из\s+(\d+)", joined, re.IGNORECASE)
            is_done_label = any("выполнено" in w.lower() for w in window[:2])
            if m_prog or is_done_label:
                done = int(m_prog.group(1)) if m_prog else 1
                target = int(m_prog.group(2)) if m_prog else 1
                completed = is_done_label or (done >= target and target > 0)
                key = (current_sec, low)
                if key not in seen_titles:
                    seen_titles.add(key)
                    sections[current_sec].append({
                        "title": ln,
                        "done": done,
                        "target": target,
                        "completed": completed,
                        "action": _map_quest_action(low),
                    })
        i += 1

    return {
        "daily": sections["daily"],
        "weekly": sections["weekly"],
        "monthly": sections["monthly"],
        "raw_quests_text": clean[:4000],
    }


def compute_daily_quest_plan(parsed: dict, now: datetime | None = None) -> dict[str, int]:
    """
    Computes exact target counts to execute today by combining:
    - Daily quests: full remaining (target - done)
    - Weekly quests: paced evenly over remaining days in week (Mon=7 .. Sun=1)
    - Monthly quests: paced evenly over remaining days in month
    Capped per action to natural human daily limits so nothing is brute-forced in 1 day.
    """
    now = now or datetime.now(KYIV_TZ)
    days_left_week = max(1, 7 - now.weekday())
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    days_left_month = max(1, days_in_month - now.day + 1)

    plan = {k: 0 for k in _QUEST_DAILY_MAX}
    for sec_name, divisor in (("daily", 1), ("weekly", days_left_week), ("monthly", days_left_month)):
        for q in parsed.get(sec_name, []):
            action = q.get("action")
            if action not in plan or q.get("completed"):
                continue
            rem = max(0, int(q.get("target", 1)) - int(q.get("done", 0)))
            if rem <= 0:
                continue
            if sec_name == "monthly":
                # Skip monthly quests that are mathematically infeasible in the remaining days of the month
                max_feasible = days_left_month * _QUEST_MONTHLY_FEASIBLE_PER_DAY.get(action, 10)
                if rem > max_feasible:
                    continue
            need = rem if divisor == 1 else max(1, math.ceil(rem / divisor))
            cap = _QUEST_DAILY_MAX[action]
            plan[action] = max(plan[action], min(need, cap))
    return plan


def classify_quests(modal_text: str) -> dict[str, bool]:
    """Backwards-compatible boolean wrapper around parse_quests_structured."""
    parsed = parse_quests_structured(modal_text)
    plan = compute_daily_quest_plan(parsed)
    return {k: (v > 0) for k, v in plan.items()}

_ACCOUNT_FINGERPRINTS = [
    {"viewport": {"width": 1280, "height": 800}, "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1366, "height": 768}, "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1440, "height": 900}, "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1536, "height": 864}, "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1600, "height": 900}, "ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1360, "height": 768}, "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1280, "height": 900}, "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"},
    {"viewport": {"width": 1440, "height": 810}, "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.6723.92 Safari/537.36"},
]


def _create_context(browser: Browser, proxy_url: str | None, stored_state: dict | None, acc_index: int = 1) -> BrowserContext:
    fp = _ACCOUNT_FINGERPRINTS[(max(1, int(acc_index)) - 1) % len(_ACCOUNT_FINGERPRINTS)]
    kwargs: dict = {
        "viewport": fp["viewport"],
        "user_agent": fp["ua"],
        "locale": "ru-RU",
        "timezone_id": "Europe/Kyiv",
    }
    if proxy_url:
        kwargs["proxy"] = {"server": proxy_url}
    if stored_state:
        kwargs["storage_state"] = stored_state
    ctx = browser.new_context(**kwargs)
    ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")
    return ctx


def _dismiss_age_gate(page: Page):
    """Auto-dismisses Senkuro 18+ age confirmation modal ('Больше не спрашивать' + 'Мне есть 18')."""
    try:
        dont_ask = page.locator("text=Больше не спрашивать").first
        if dont_ask.is_visible(timeout=500):
            dont_ask.click()
            time.sleep(0.25)
        confirm = page.locator("button:has-text('Мне есть 18'), button:has-text('Мне исполнилось 18')").first
        if confirm.is_visible(timeout=500):
            confirm.click()
            time.sleep(0.5)
    except Exception:
        pass


def _is_logged_in(page: Page) -> bool:
    """
    Strictly verifies active Senkuro session before every task:
    1. If header 'Войти' button is visible -> definitely logged out (even if expired access_token cookie remains).
    2. Verifies live GraphQL fetchViewer returns an authenticated viewer.user.id.
    """
    try:
        login_btn = page.locator("header a:has-text('Войти'), header button:has-text('Войти')").first
        if login_btn.is_visible(timeout=1800):
            return False
    except Exception:
        pass
    try:
        v_res = gql_call(page, GQL_FETCH_VIEWER, {}, "fetchViewer")
        v_user = ((v_res.get("data") or {}).get("viewer") or {}).get("user")
        if isinstance(v_user, dict) and v_user.get("id"):
            return True
        return False
    except Exception:
        return False


def _try_quick_relogin_click(page: Page, acc_key: str) -> bool:
    """
    Clicks header 'Войти' once in case Senkuro SSO auto-restores the session without password entry.
    Polls up to ~10 seconds (every ~2s) so slow proxy/SSO redirects finish cleanly while fast logins proceed right away.
    """
    try:
        login_btn = page.locator("header a:has-text('Войти'), header button:has-text('Войти')").first
        if login_btn.is_visible(timeout=2000):
            login_btn.click()
            deadline = time.time() + 10.0
            while time.time() < deadline:
                time.sleep(2.0)
                if _is_logged_in(page):
                    log(f"[{acc_key}] Session restored automatically via header 'Войти' click.")
                    return True
    except Exception:
        pass
    return False


def _open_profile_menu(page: Page, acc_key: str) -> bool:
    """
    Opens the top-right user profile dropdown (.nav-avatar) so 'Задания' / 'Активировать промокод' are visible.
    Waits for Nuxt hydration, clears any overlay with Escape, and clicks .nav-avatar once (no double-toggle).
    """
    quest_loc = page.locator(":text-is('Задания'), a:has-text('Задания'), button:has-text('Задания'), div:text-is('Задания')").first
    if quest_loc.is_visible(timeout=600):
        return True

    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    try:
        page.keyboard.press("Escape")
        time.sleep(0.3)
    except Exception:
        pass

    avatar_selectors = [
        "header .nav-avatar",
        ".nav-avatar",
        "header [class*='nav-avatar' i]",
    ]
    for attempt in range(2):
        for sel in avatar_selectors:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=2000):
                    if attempt == 0:
                        el.click(force=True)
                    else:
                        box = el.bounding_box()
                        if box and box["width"] > 0:
                            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    _human_pause(1.0, 1.6)
                    if quest_loc.is_visible(timeout=2500):
                        return True
                    break
            except Exception:
                continue
        if attempt == 0:
            # Wait a moment for late Nuxt hydration and try once more
            time.sleep(1.5)

    snap = _dom_snapshot(page)
    try:
        snap["popovers"] = page.evaluate(
            """() => Array.from(document.querySelectorAll('[role="menu"], [class*="popover" i], [class*="dropdown" i], [class*="menu" i], [class*="modal" i]'))
                .filter(el => { const r = el.getBoundingClientRect(); return r.width > 40 && r.height > 40; })
                .map(el => (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 180))
                .filter(Boolean).slice(0, 6)"""
        )
    except Exception:
        pass
    trace_event(acc_key, "open_profile_menu", False, page.url, snap)
    return False


def _fetch_user_cards_gql(page: Page, user_id: str, modifier_val: int | None = None) -> list[dict]:
    all_nodes: list[dict] = []
    after_cursor = None
    seen_cursors: set[str] = set()

    for _ in range(40):
        vars_dict: dict = {"userId": user_id}
        if modifier_val is not None:
            vars_dict["modifier"] = {"include": [modifier_val]}
        if after_cursor:
            vars_dict["after"] = after_cursor

        res = gql_call(page, GQL_FETCH_USER_CARDS_FULL, vars_dict, "fetchUserCards")
        uc = (res.get("data") or {}).get("userCards")
        if not uc:
            break
        for edge in (uc.get("edges") or []):
            node = edge.get("node")
            if node:
                all_nodes.append(node)

        pinfo = uc.get("pageInfo") or {}
        end_cur = pinfo.get("endCursor")
        if pinfo.get("hasNextPage") and end_cur and end_cur not in seen_cursors:
            seen_cursors.add(end_cur)
            after_cursor = end_cur
        else:
            break
    return all_nodes


def _sync_profile_and_cards(page: Page, acc: dict, rec: dict):
    acc_key = acc["key"]
    slug_hint = acc.get("slug_hint") or ACCOUNT_SLUGS.get(acc["index"], "")

    # 1. Direct GraphQL fetchViewer (fast, exact, never depends on UI avatar selectors)
    v_res = gql_call(page, GQL_FETCH_VIEWER, {}, "fetchViewer")
    v_data = (v_res.get("data") or {}).get("viewer") or {}
    v_user = v_data.get("user") if isinstance(v_data.get("user"), dict) else {}

    if v_user.get("slug"):
        rec["slug"] = str(v_user["slug"])
    elif not rec.get("slug") and slug_hint:
        rec["slug"] = slug_hint

    if v_user.get("id"):
        rec["user_id"] = str(v_user["id"])
    if v_user.get("points") is not None:
        rec["coins"] = int(v_user["points"])
    if v_user.get("level") is not None:
        rec["level"] = int(v_user["level"])

    # 2. Fallback: fetchUserBySlug if user_id or points still missing
    if rec.get("slug") and (not rec.get("user_id") or not rec.get("level")):
        u_res = gql_call(page, GQL_FETCH_USER_BY_SLUG, {"slug": rec["slug"]}, "fetchUserBySlug")
        u_obj = (u_res.get("data") or {}).get("user") or {}
        if u_obj.get("id"):
            rec["user_id"] = str(u_obj["id"])
        if u_obj.get("points") is not None:
            rec["coins"] = int(u_obj["points"])
        if u_obj.get("level") is not None:
            rec["level"] = int(u_obj["level"])

    # 3. Fallback for level from profile page DOM if GraphQL stripped level field
    if rec.get("slug") and not rec.get("level"):
        try:
            page.goto(f"{BASE_URL}/users/{rec['slug']}", wait_until="domcontentloaded", timeout=25_000)
            _human_pause(1.0, 1.8)
            txt = page.locator("body").inner_text(timeout=3000)
            m_lvl = re.search(r"(\d+)\s*(?:Уровень|ур\.)", txt, re.I)
            if m_lvl:
                rec["level"] = int(m_lvl.group(1))
        except Exception:
            pass

    # 4. Full card inventory via verified GraphQL userCards
    if rec.get("user_id"):
        nodes = _fetch_user_cards_gql(page, rec["user_id"])
        counts = {r: 0 for r in RANK_ORDER}
        shards = {r: 0 for r in RANK_ORDER}
        for n in nodes:
            rank = str((n.get("card") or {}).get("rank") or "").upper()
            qty = max(1, int(n.get("quantity") or 1))
            if rank not in counts:
                continue
            if n.get("shard"):
                shards[rank] += qty
            else:
                counts[rank] += qty
        prev_cards_total = sum(int(v) for v in (rec.get("cards") or {}).values())
        prev_shards_total = sum(int(v) for v in (rec.get("shards") or {}).values())
        if len(nodes) == 0 and (prev_cards_total > 0 or prev_shards_total > 0):
            log(
                f"[{acc_key}] fetchUserCards returned 0 nodes (site lag/outage); preserving existing inventory "
                f"(cards={prev_cards_total}, shards={prev_shards_total}).",
                "WARN",
            )
            counts = rec.get("cards") or counts
            shards = rec.get("shards") or shards
        else:
            rec["cards"] = counts
            rec["shards"] = shards
        shards_sum = sum(shards.values())
        shards_note = f" | Shards: {shards_sum}" if shards_sum else ""
        log(
            f"[{acc_key}] ({rec['slug']}) Lv.{rec['level']} | Coins: {rec['coins']} | "
            f"Cards: {sum(counts.values())} (S:{counts['S']} A:{counts['A']} B:{counts['B']} C:{counts['C']} D:{counts['D']} F:{counts['F']}){shards_note}"
        )
        trace_event(acc_key, "profile_sync", True, page.url, {
            "slug": rec["slug"], "user_id": rec["user_id"], "level": rec["level"],
            "coins": rec["coins"], "cards_total": sum(counts.values()), "cards": counts,
            "shards_total": shards_sum, "shards": shards,
            "viewer_errs": v_res.get("errors") or []
        })
    else:
        trace_event(acc_key, "profile_sync", False, page.url, {
            "slug": rec.get("slug"), "user_id": rec.get("user_id"), "coins": rec.get("coins"),
            "viewer_errs": v_res.get("errors") or [], "dom": _dom_snapshot(page)
        })


def _normalize_manga_slug(href: str) -> str | None:
    if not href:
        return None
    m = re.search(r"/manga/([^/?#]+)", href)
    return m.group(1) if m else None


def _check_title_valid(page: Page, slug: str, state: dict) -> str:
    """Returns 'ok' (ready), 'bad' (confirmed permanent 404/DMCA), or 'lag' (site outage/slow load — NEVER blacklist)."""
    if slug in state.get("bad_titles", []):
        return "bad"
    try:
        resp = page.goto(f"{BASE_URL}/manga/{slug}", wait_until="domcontentloaded", timeout=25_000)
        if resp is not None and (resp.status >= 500 or resp.status == 429):
            return "lag"
        _human_pause(1.2, 2.0)
        _dismiss_age_gate(page)
        txt = page.locator("body").inner_text(timeout=4000)
        txt_lower = txt.lower()
        if (
            "как ты обнаружил" in txt_lower
            or "страницу, которой нет" in txt_lower
            or "главы удалены по требованию правообладателя" in txt_lower
        ):
            if slug not in state.setdefault("bad_titles", []):
                state["bad_titles"].append(slug)
            return "bad"
        if (
            len(txt.strip()) < 80
            or "502 bad gateway" in txt_lower
            or "503 service" in txt_lower
            or "504 gateway" in txt_lower
            or "bad gateway" in txt_lower
            or "service unavailable" in txt_lower
            or "cloudflare" in txt_lower
            or "checking your browser" in txt_lower
        ):
            return "lag"
        read_check = page.locator(
            "button.button--accent:has-text('Продолжить'), a.button--accent:has-text('Продолжить'), "
            "button.button--accent:has-text('Читать'), a.button--accent:has-text('Читать'), "
            "button:has-text('Начать читать'), a:has-text('Начать читать'), "
            "a:has-text('Продолжить'), a:has-text('Читать'), button:has-text('Читать')"
        ).first
        if not read_check.is_visible(timeout=6000):
            # Never blacklist on missing read button alone — site lag/slow hydration causes false bans
            return "lag"
        return "ok"
    except Exception:
        return "lag"


def _collect_manga_slugs_from_url(page: Page, url: str, limit: int = 60) -> list[str]:
    """Loads a Senkuro page, dismisses overlays, waits for Nuxt manga links to hydrate, and returns unique slugs."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        try:
            page.wait_for_selector("a[href*='/manga/']", timeout=12_000)
        except Exception:
            pass
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        _human_pause(1.0, 1.8)
        raw_links = page.eval_on_selector_all(
            "a[href*='/manga/']",
            f"els => [...new Set(els.map(e => e.getAttribute('href')))].slice(0, {limit})",
        )
        return [s for s in (_normalize_manga_slug(h) for h in raw_links) if s]
    except Exception:
        return []


def _fetch_bookmark_slugs(page: Page, rec: dict) -> list[str]:
    """Tries /users/<slug>/bookmarks, then /bookmarks, updating rec['cached_bookmarks'] on success."""
    slug = rec.get("slug") or ""
    urls_to_try = []
    if slug:
        urls_to_try.append(f"{BASE_URL}/users/{slug}/bookmarks")
    urls_to_try.append(f"{BASE_URL}/bookmarks")
    for u in urls_to_try:
        found = _collect_manga_slugs_from_url(page, u, limit=80)
        if found:
            rec["cached_bookmarks"] = found[:40]
            return found
    return list(rec.get("cached_bookmarks") or [])


def _ensure_manhua_bookmarks(page: Page, acc_key: str, rec: dict, state: dict, min_count: int = 5, add_new_count: int = 0):
    slug = rec.get("slug")
    if not slug:
        return
    try:
        existing_list = _fetch_bookmark_slugs(page, rec)
        existing_slugs = set(existing_list)
        target_total = max(min_count, len(existing_slugs) + add_new_count)
        if len(existing_slugs) >= target_total:
            return

        log(f"[{acc_key}] Growing MANHUA bookmarks ({len(existing_slugs)} -> {target_total})...")
        catalog_slugs = _collect_manga_slugs_from_url(page, URLS["manhua_chapters"], limit=40)
        if not catalog_slugs:
            catalog_slugs = _collect_manga_slugs_from_url(page, f"{BASE_URL}/browse/manga", limit=40)
        catalog_links = [f"/manga/{s}/chapters" for s in catalog_slugs]
        added = len(existing_slugs)
        consecutive_misses = 0
        for href in catalog_links:
            if added >= target_total or consecutive_misses >= 3:
                break
            t_slug = _normalize_manga_slug(href)
            if not t_slug or t_slug in existing_slugs:
                continue
            t_status = _check_title_valid(page, t_slug, state)
            if t_status == "lag":
                log(f"[{acc_key}] Site lag while checking catalog title {t_slug}; pausing bookmark growth.", "WARN")
                break
            if t_status != "ok":
                continue
            try:
                # If already in 'Читаю', count it and move on
                if page.locator("button:has-text('Читаю')").first.is_visible(timeout=800):
                    existing_slugs.add(t_slug)
                    added += 1
                    consecutive_misses = 0
                    continue

                add_btn = page.locator(
                    "button:has-text('Добавить в закладки'), "
                    "button:has-text('Добавить в список'), "
                    "button:has-text('В закладки'), "
                    "button:has-text('В список'), "
                    "button.bookmark-collection__ellipsis, "
                    "button[class*='bookmark' i]"
                ).first
                clicked_add = False
                if add_btn.is_visible(timeout=2200):
                    add_btn.click()
                    clicked_add = True
                else:
                    # Geometric fallback: dark button directly below red 'Читать'/'Начать читать'/'Продолжить' in left sidebar
                    pt = page.evaluate(
                        """() => {
                            const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
                            const readBtn = btns.find(b => {
                                const t = (b.innerText || '').trim();
                                const r = b.getBoundingClientRect();
                                return r.left < 450 && r.width > 120 && /(Читать|Начать|Продолжить)/i.test(t);
                            });
                            if (!readBtn) return null;
                            const rr = readBtn.getBoundingClientRect();
                            const below = btns.find(b => {
                                if (b === readBtn) return false;
                                const r = b.getBoundingClientRect();
                                return Math.abs(r.left - rr.left) < 40 && r.top >= rr.bottom - 4 && r.top <= rr.bottom + 80 && r.width > 100;
                            });
                            if (!below) return null;
                            const br = below.getBoundingClientRect();
                            return { x: br.left + br.width / 2, y: br.top + br.height / 2, text: (below.innerText || '').trim() };
                        }"""
                    )
                    if pt:
                        page.mouse.click(pt["x"], pt["y"])
                        clicked_add = True

                if not clicked_add:
                    consecutive_misses += 1
                    if consecutive_misses == 1:
                        trace_event(acc_key, "bookmarks_btn_miss", False, page.url, _dom_snapshot(page))
                    continue

                _human_pause(0.7, 1.3)
                opt = page.locator(
                    "button:has-text('Читаю'), [role='menuitem']:has-text('Читаю'), "
                    "[role='option']:has-text('Читаю'), li:has-text('Читаю'), "
                    "div:text-is('Читаю'), span:text-is('Читаю')"
                ).first
                if opt.is_visible(timeout=2200):
                    opt.click()
                    _human_pause(1.2, 2.0)
                    existing_slugs.add(t_slug)
                    added += 1
                    consecutive_misses = 0
                    log(f"[{acc_key}] Added MANHUA bookmark: {t_slug}")
                else:
                    consecutive_misses += 1
                    if consecutive_misses == 1:
                        trace_event(acc_key, "bookmarks_opt_miss", False, page.url, _dom_snapshot(page))
            except Exception as bm_err:
                consecutive_misses += 1
                if consecutive_misses == 1:
                    log(f"[{acc_key}] Bookmark click error on {t_slug}: {bm_err}", "WARN")
                    trace_event(acc_key, "bookmarks_exc", False, page.url, {"slug": t_slug, "error": str(bm_err)[:300], "dom": _dom_snapshot(page)})
                continue
        trace_event(acc_key, "bookmarks", added >= min_count or added > 0, page.url, {"count": added, "slugs": sorted(existing_slugs)[:10]})
    except Exception as e:
        log(f"[{acc_key}] Bookmark setup warning: {e}", "WARN")
        trace_event(acc_key, "bookmarks", False, page.url, {"error": str(e), "dom": _dom_snapshot(page)})


def _try_collect_card_drop(page: Page, acc_key: str) -> bool:
    """
    Verified 2-stage Senkuro card drop collection (selectors from working v9 userscript):
    Stage 1: Click visible `.cards-drop` / card-back element.
    Stage 2: Wait ~0.7s and click `.modal-drop__info` / 'Нажми, чтобы продолжить'.
    """
    selectors = [
        ".cards-drop",
        "[class*='cards-drop']",
        "img[alt='card-drop']",
        "img[src*='card-back']",
        "[class*='card-drop' i]",
    ]
    for sel in selectors:
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=350):
                el.click()
                time.sleep(0.75)
                for _ in range(5):
                    cont = page.locator(".modal-drop__info, [class*='modal-drop__info'], :text('Нажми, чтобы продолжить')").first
                    if cont.is_visible(timeout=600):
                        cont.click()
                        _human_pause(0.6, 1.1)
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
    for s in list(cooldowns.keys()):
        if now >= float(cooldowns[s]):
            cooldowns.pop(s, None)
    available = [s for s in slugs if s not in cooldowns]
    if not available and slugs:
        cooldowns.clear()
        available = list(slugs)
    # Pick from bottom of bookmarks list (matches verified v9 farm behavior)
    return available[-1] if available else None


def _farm_one_card_drop(page: Page, acc_key: str, rec: dict, state: dict) -> bool:
    slug = rec.get("slug")
    if not slug:
        return False

    _ensure_manhua_bookmarks(page, acc_key, rec, state)
    try:
        manga_slugs = _fetch_bookmark_slugs(page, rec)
        if not manga_slugs:
            log(f"[{acc_key}] Bookmarks page returned 0 titles; falling back directly to /browse/manga catalog.", "WARN")
            manga_slugs = _collect_manga_slugs_from_url(page, f"{BASE_URL}/browse/manga", limit=30)
        now_ts = time.time()
        cooldowns = rec.setdefault("title_cooldowns", {})
        for s in list(cooldowns.keys()):
            if now_ts >= float(cooldowns[s]):
                cooldowns.pop(s, None)
        bad_set = set(state.get("bad_titles", []))
        stale_bad = [s for s in manga_slugs if s in bad_set]
        for bad_slug in stale_bad[:2]:
            try:
                page.goto(f"{BASE_URL}/manga/{bad_slug}", wait_until="domcontentloaded", timeout=20_000)
                _human_pause(1.0, 1.6)
                bm_btn = page.locator("button:has-text('Читаю')").first
                if bm_btn.is_visible(timeout=1200):
                    bm_btn.click()
                    _human_pause(0.5, 0.9)
                    rm_opt = page.locator(
                        "button:has-text('Удалить'), [role='menuitem']:has-text('Удалить'), "
                        "li:has-text('Удалить'), div:text-is('Удалить из списка'), span:text-is('Удалить')"
                    ).first
                    if rm_opt.is_visible(timeout=1500):
                        rm_opt.click()
                        _human_pause(0.8, 1.2)
                        log(f"[{acc_key}] Cleaned blacklisted bookmark from DB: {bad_slug}")
            except Exception:
                pass
        candidates = [s for s in reversed(manga_slugs) if s not in cooldowns and s not in bad_set]
        if not candidates:
            candidates = [s for s in reversed(manga_slugs) if s not in state.get("bad_titles", [])]

        def _chapter_key(url: str) -> str:
            return re.sub(r"/pages/\d+.*$", "", url.split("?")[0]).rstrip("/")

        def _blacklist_and_remove(bad_slug: str, reason: str):
            if bad_slug not in state.setdefault("bad_titles", []):
                state["bad_titles"].append(bad_slug)
            try:
                page.goto(f"{BASE_URL}/manga/{bad_slug}", wait_until="domcontentloaded", timeout=20_000)
                _human_pause(1.0, 1.5)
                bm_btn = page.locator("button:has-text('Читаю')").first
                if bm_btn.is_visible(timeout=1500):
                    bm_btn.click()
                    _human_pause(0.5, 0.9)
                    rm_opt = page.locator(
                        "button:has-text('Удалить'), [role='menuitem']:has-text('Удалить'), "
                        "li:has-text('Удалить'), div:text-is('Удалить из списка'), span:text-is('Удалить')"
                    ).first
                    if rm_opt.is_visible(timeout=1500):
                        rm_opt.click()
                        _human_pause(0.8, 1.2)
                log(f"[{acc_key}] Blacklisted & removed bookmark ({reason}): {bad_slug}")
            except Exception:
                log(f"[{acc_key}] Blacklisted title ({reason}): {bad_slug}")

        target_slug = None
        chapters_read = 0
        card_dropped = False
        max_chapters = max(CHAPTERS_PER_DROP, 25)  # Hard cap in REAL chapters; cooldown starts ONLY on actual drop

        for cand in candidates:
            t_status = _check_title_valid(page, cand, state)
            if t_status == "bad":
                _blacklist_and_remove(cand, "DMCA/404")
                continue
            if t_status == "lag":
                log(f"[{acc_key}] Site lag/slow load on {cand} — keeping bookmark intact, backing off 30 min.", "WARN")
                rec["next_retry_ts"] = max(float(rec.get("next_retry_ts", 0)), time.time() + 1800)
                return False
            btn_loc = page.locator(
                "button.button--accent:has-text('Продолжить'), a.button--accent:has-text('Продолжить'), "
                "button.button--accent:has-text('Читать'), a.button--accent:has-text('Читать'), "
                "button:has-text('Начать читать'), a:has-text('Начать читать'), "
                "a:has-text('Продолжить'), a:has-text('Читать'), button:has-text('Читать')"
            ).first
            if not btn_loc.is_visible(timeout=6000):
                log(f"[{acc_key}] Read button did not render on {cand} (possible site lag) — keeping bookmark intact, backing off 30 min.", "WARN")
                rec["next_retry_ts"] = max(float(rec.get("next_retry_ts", 0)), time.time() + 1800)
                return False

            btn_loc.click()
            _human_pause(2.2, 3.2)
            _dismiss_age_gate(page)

            # STRICT RULE: Official Senkuro native autoscroll button ONLY (zero mouse.wheel!)
            # Wait up to 8s for reader page & right-hand toolbar to fully mount so slow loads never false-blacklist
            native_autoscroll = False
            toolbar_mounted = False
            for _wait in range(8):
                try:
                    res_as = page.evaluate(
                        """() => {
                            const p = document.querySelector('svg path[d^="M380-337"]');
                            let btn = p ? (p.closest('button') || p.parentElement) : null;
                            const rightBtns = [...document.querySelectorAll('button')].filter(b => {
                                const r = b.getBoundingClientRect();
                                return r.width >= 24 && r.width <= 64 && r.height >= 24 && r.height <= 64
                                    && r.right >= window.innerWidth - 110 && r.top > 150 && b.querySelector('svg');
                            });
                            const mounted = rightBtns.length >= 3 || document.querySelectorAll('img').length >= 2;
                            if (!btn && rightBtns.length >= 4) {
                                rightBtns.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                                btn = rightBtns[rightBtns.length - 1];
                            }
                            if (btn) {
                                if (!btn.classList.contains('button--accent') && !btn.classList.contains('active')) {
                                    btn.click();
                                }
                                return { found: true, mounted: true };
                            }
                            return { found: false, mounted: mounted && rightBtns.length >= 3 };
                        }"""
                    )
                    if res_as and res_as.get("found"):
                        native_autoscroll = True
                        break
                    if res_as and res_as.get("mounted"):
                        toolbar_mounted = True
                except Exception:
                    pass
                time.sleep(1.0)

            if not native_autoscroll:
                miss_map = rec.setdefault("toolbar_miss_counts", {})
                if toolbar_mounted and "/chapters/" in page.url:
                    _blacklist_and_remove(cand, "no_native_autoscroll")
                    miss_map.pop(cand, None)
                else:
                    miss_map[cand] = int(miss_map.get(cand, 0)) + 1
                    if miss_map[cand] >= 3:
                        _blacklist_and_remove(cand, "repeated_no_autoscroll_3x")
                        miss_map.pop(cand, None)
                    else:
                        log(f"[{acc_key}] Reader toolbar did not finish loading on {cand} ({miss_map[cand]}/3); skipping without blacklisting.", "WARN")
                continue
            else:
                rec.setdefault("toolbar_miss_counts", {}).pop(cand, None)

            target_slug = cand
            break

        if not target_slug:
            log(f"[{acc_key}] No readable bookmark with native autoscroll found among {len(manga_slugs)} bookmarks.", "WARN")
            trace_event(acc_key, "farm_drop", False, page.url, {"reason": "no_autoscroll_bookmark", "slugs": manga_slugs[:8], "dom": _dom_snapshot(page)})
            return False

        next_btn = page.locator("a:has-text('Следующая глава'), button:has-text('Следующая глава'), a[aria-label*='Next' i]").first
        end_btn = page.locator("a:has-text('Перейти к тайтлу'), button:has-text('Перейти к тайтлу')").first

        current_chap = _chapter_key(page.url)
        stagnant_ticks = 0
        last_y = -1
        deadline = time.time() + max_chapters * 45
        while chapters_read < max_chapters and not card_dropped and time.time() < deadline:
            time.sleep(1.0)
            if _try_collect_card_drop(page, acc_key):
                card_dropped = True
                break
            new_chap = _chapter_key(page.url)
            if new_chap != current_chap:
                current_chap = new_chap
                chapters_read += 1
                stagnant_ticks = 0
                last_y = -1
                if chapters_read % 8 == 0:
                    log(f"[{acc_key}] Autoscroll {target_slug}: {chapters_read}/{max_chapters} chapters...")
                continue
            try:
                if end_btn.is_visible(timeout=120) and not next_btn.is_visible(timeout=120):
                    rec["title_cooldowns"][target_slug] = time.time() + TITLE_FINISHED_COOLDOWN_SECONDS
                    log(f"[{acc_key}] Finished {target_slug}; set 12h cooldown.")
                    chapters_read += 1
                    break
                pos = page.evaluate("() => ({ y: Math.round(window.scrollY), h: document.body.scrollHeight, vh: window.innerHeight })")
                if pos["y"] == last_y:
                    stagnant_ticks += 1
                    if stagnant_ticks >= 6:
                        if next_btn.is_visible(timeout=300):
                            next_btn.click()
                            _human_pause(1.5, 2.2)
                            stagnant_ticks = 0
                        elif stagnant_ticks >= 12:
                            # Re-enable native autoscroll button if paused (never mouse.wheel)
                            page.evaluate(
                                """() => {
                                    const p = document.querySelector('svg path[d^="M380-337"]');
                                    const btn = p ? (p.closest('button') || p.parentElement) : null;
                                    if (btn && !btn.classList.contains('button--accent') && !btn.classList.contains('active')) {
                                        btn.click();
                                    }
                                }"""
                            )
                            stagnant_ticks = 0
                else:
                    stagnant_ticks = 0
                    last_y = pos["y"]
            except Exception:
                pass

        if card_dropped:
            rec["last_drop_ts"] = time.time()
            rec["drops_today"] = int(rec.get("drops_today", 0)) + 1
        log(
            f"[{acc_key}] Farming cycle done (title={target_slug}, chapters={chapters_read}, "
            f"drop_clicked={card_dropped}, drops_today={rec['drops_today']}/{rec['drops_target']})."
        )
        trace_event(
            acc_key,
            "farm_drop",
            card_dropped,
            page.url,
            {
                "title": target_slug,
                "chapters": chapters_read,
                "drop_clicked": card_dropped,
                "drops_today": rec["drops_today"],
            },
        )
        return card_dropped
    except Exception as e:
        log(f"[{acc_key}] Card drop farming error: {e}", "WARN")
        trace_event(acc_key, "farm_drop", False, page.url, {"error": str(e), "dom": _dom_snapshot(page)})
        return False


def _do_quest_subscribe_team(page: Page, acc_key: str):
    """Verified against screenshots brave_Sy2AXWLTZV / brave_6oC2ytjD58 / brave_9BfBfUDr0H."""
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
            unsub_confirm = page.locator("button:has-text('Отписаться'), :text-is('Отписаться')").first
            if unsub_confirm.is_visible(timeout=2000):
                unsub_confirm.click()
                _human_pause(0.8, 1.2)
        log(f"[{acc_key}] Quest done: subscribe/unsubscribe unnamed_manga.")
    except Exception as e:
        log(f"[{acc_key}] Team subscribe quest warning: {e}", "WARN")


def _do_quest_rate_and_share(page: Page, acc_key: str, state: dict, do_rate: bool, do_share: bool, target: int = 3):
    """Verified against screenshots brave_GfStskeiT1 / brave_fU50G8tgEx / brave_EW9r8UmDEk / brave_hGzkjHZ5ar."""
    try:
        page.goto(URLS["latest_manga"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        links = page.eval_on_selector_all(
            "a[href*='/manga/']",
            "els => [...new Set(els.map(e => e.getAttribute('href')))].slice(0, 12)",
        )
        done = 0
        for href in links:
            if done >= max(1, target):
                break
            t_slug = _normalize_manga_slug(href)
            if not t_slug:
                continue
            q_status = _check_title_valid(page, t_slug, state)
            if q_status == "lag":
                break
            if q_status != "ok":
                continue
            if do_share:
                try:
                    share_btn = page.locator("button:has-text('Поделиться'), a:has-text('Поделиться')").first
                    if share_btn.is_visible(timeout=2500):
                        share_btn.click()
                        _human_pause(2.0, 3.5)
                        page.keyboard.press("Escape")
                        _human_pause(0.6, 1.0)
                except Exception:
                    pass
            if do_rate:
                try:
                    rate_btn = page.locator("button:has-text('Оценить'), button:has-text('Оценка')").first
                    if rate_btn.is_visible(timeout=2500):
                        rate_btn.click()
                        _human_pause(0.8, 1.4)
                        star = str(random.choice([7, 8, 9]))
                        page.locator(f"button:has-text('{star}')").first.click()
                        _human_pause(0.5, 1.0)
                        confirm = page.locator("[role='dialog'] button:has-text('Оценить'), button:has-text('Оценить')").last
                        if confirm.is_visible(timeout=2000):
                            confirm.click()
                            _human_pause(1.0, 1.5)
                except Exception:
                    pass
            done += 1
        log(f"[{acc_key}] Quest done: rate={do_rate}, share={do_share} on {done} titles.")
    except Exception as e:
        log(f"[{acc_key}] Rate/share quest warning: {e}", "WARN")


def _do_quest_like_comments(page: Page, acc_key: str, state: dict, target: int = 10) -> int:
    """Likes up to `target` non-deleted comments on popular manhua title page. Returns actual liked count."""
    liked = 0
    try:
        page.goto(f"{BASE_URL}/manga/quanzhi-fashi", wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.2)
        comm_tab = page.locator("button:has-text('Комментарии'), a:has-text('Комментарии'), [role='tab']:has-text('Комментарии')").first
        if comm_tab.is_visible(timeout=3500):
            comm_tab.click()
            _human_pause(1.8, 2.6)
        for _ in range(6):
            if liked >= target:
                break
            # Try structural comment upvote detection (handles Senkuro's inline SVG vote buttons)
            clicked_batch = page.evaluate(
                """(need) => {
                    const doneAttr = 'data-dg-liked';
                    let clicked = 0;
                    // Find reply buttons as anchors for real comment blocks
                    const replyBtns = [...document.querySelectorAll('button')].filter(b =>
                        /ответить/i.test((b.innerText || '').trim())
                    );
                    for (const rb of replyBtns) {
                        if (clicked >= need) break;
                        const bar = rb.parentElement;
                        const block = bar ? (bar.parentElement || bar) : null;
                        if (!block) continue;
                        const txt = (block.innerText || '');
                        if (txt.includes('Комментарий удалён')) continue;
                        // Look for small SVG icon buttons in the same action bar (first = upvote)
                        const iconBtns = [...bar.querySelectorAll('button')].filter(b => {
                            if (b === rb || b.getAttribute(doneAttr)) return false;
                            if (/ответить|пожаловаться|скрыть/i.test(b.innerText || '')) return false;
                            const r = b.getBoundingClientRect();
                            return r.width >= 16 && r.width <= 72 && r.height >= 16 && r.height <= 48 && b.querySelector('svg');
                        });
                        if (iconBtns.length > 0) {
                            const up = iconBtns[0];
                            if (!up.classList.contains('active') && !up.classList.contains('button--accent')) {
                                up.click();
                                up.setAttribute(doneAttr, '1');
                                clicked++;
                            }
                        }
                    }
                    return clicked;
                }""",
                target - liked,
            )
            if clicked_batch and int(clicked_batch) > 0:
                liked += int(clicked_batch)
                _human_pause(0.8, 1.4)
            else:
                page.mouse.wheel(0, 900)
                _human_pause(1.2, 1.8)
        log(f"[{acc_key}] Quest done: liked {liked} comments.")
        trace_event(acc_key, "quest_like_comments", liked > 0, page.url, {"liked": liked, "target": target})
    except Exception as e:
        log(f"[{acc_key}] Like comments quest warning: {e}", "WARN")
    return liked


def _do_quest_contest_votes(page: Page, acc_key: str, rec: dict, target: int = 10) -> int:
    """Votes randomly on /contests/pending-cards (verified against brave_mYpzzjOIRi / brave_hG4D0tE9rR)."""
    try:
        page.goto(URLS["contest"], wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.5, 2.5)
        votes = 0
        while votes < target:
            body = page.locator("body").inner_text(timeout=2000)
            if "Нет активных турниров карточек" in body:
                rec["contest_retry_ts"] = time.time() + DROP_COOLDOWN_SECONDS
                log(f"[{acc_key}] Contest empty after {votes} votes; will retry with next 3h farm cycle.")
                return votes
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
            _human_pause(1.8, 3.0)
        log(f"[{acc_key}] Quest done: voted {votes} times in card contest.")
        return votes
    except Exception as e:
        log(f"[{acc_key}] Contest quest warning: {e}", "WARN")
        return 0


def _expand_craftable_by_rank(cards_nodes: list[dict]) -> dict[str, list[dict]]:
    by_rank: dict[str, list[dict]] = {r: [] for r in CRAFTABLE_RANKS}
    for n in cards_nodes:
        if n.get("locked") or n.get("shard"):
            continue
        card = n.get("card") or {}
        rank = str(card.get("rank") or "").upper()
        if rank not in by_rank:
            continue
        cid = n.get("cardId") or card.get("id")
        if not cid:
            continue
        qty = max(1, int(n.get("quantity") or 1))
        for _ in range(qty):
            by_rank[rank].append({"cardId": cid, "modifier": int(n.get("modifier") or 0), "shard": False})
    return by_rank


def _compress_units_for_gql(units: list[dict]) -> list[dict]:
    # Senkuro ForgeCardItemInput accepts cardId, quantity, modifier (NO "shard" field!)
    c = Counter((u["cardId"], u["modifier"]) for u in units)
    return [{"cardId": cid, "quantity": qty, "modifier": mod} for (cid, mod), qty in c.items()]


def _run_forge_craft(page: Page, acc_key: str, rec: dict, max_crafts: int = FORGE_DAILY_LIMIT):
    """Verified GraphQL Forge UPGRADE (F->D->C->B->A->S, never crafts S, up to 5/24h)."""
    user_id = rec.get("user_id")
    if not user_id:
        return
    try:
        slots_res = gql_call(page, GQL_FETCH_FORGE_SLOTS, {"mode": "UPGRADE"}, "fetchForgeCardsSlots")
        slots = (slots_res.get("data") or {}).get("forgeCardsSlots") or {}
        available = int(slots.get("available") if slots.get("available") is not None else max_crafts)
        rec["forge_used_today"] = int(slots.get("used") or 0)
        if available <= 0:
            return

        forged = 0
        while available > 0 and forged < max_crafts:
            nodes = _fetch_user_cards_gql(page, user_id, modifier_val=0)
            by_rank = _expand_craftable_by_rank(nodes)
            did_one = False
            for r in CRAFTABLE_RANKS:
                pool = by_rank.get(r, [])
                if len(pool) >= 3:
                    gql_cards = _compress_units_for_gql(pool[:3])
                    _human_pause(1.8, 3.0)
                    res = gql_call(
                        page,
                        GQL_FORGE_CARDS,
                        {"input": {"mode": "UPGRADE", "cards": gql_cards}},
                        "forgeCards",
                    )
                    if (res.get("data") or {}).get("forgeCards"):
                        forged += 1
                        available -= 1
                        rec["forge_used_today"] = int(rec.get("forge_used_today", 0)) + 1
                        rec["forge_crafts_today"] = int(rec.get("forge_crafts_today", 0)) + 1
                        did_one = True
                        log(f"[{acc_key}] Forged 3x{r} upgrade via GraphQL (left={available}).")
                        break
                    else:
                        errs = res.get("errors") or []
                        log(f"[{acc_key}] Forge GraphQL stopped: {errs[:1]}", "WARN")
                        available = 0
                        break
            if not did_one:
                break
        trace_event(acc_key, "forge_craft", True, page.url, {"forged": forged, "used_today": rec.get("forge_used_today", 0), "available": available})
    except Exception as e:
        log(f"[{acc_key}] Forge craft warning: {e}", "WARN")
        trace_event(acc_key, "forge_craft", False, page.url, {"error": str(e)})


def _run_forge_split_once(page: Page, acc_key: str, rec: dict):
    """Splits 1 unlocked D or C card via GraphQL (with UI fallback) for Personal quest."""
    user_id = rec.get("user_id")
    if user_id:
        try:
            nodes = _fetch_user_cards_gql(page, user_id, modifier_val=0)
            by_rank = _expand_craftable_by_rank(nodes)
            for r in ("D", "C"):
                if by_rank.get(r):
                    gql_cards = _compress_units_for_gql([by_rank[r][0]])
                    res = gql_call(
                        page,
                        GQL_FORGE_CARDS,
                        {"input": {"mode": "SPLIT", "cards": gql_cards}},
                        "forgeCards",
                    )
                    if (res.get("data") or {}).get("forgeCards"):
                        log(f"[{acc_key}] Split 1x{r} card via GraphQL for quest.")
                        return
        except Exception:
            pass


def _process_personal_quests(page: Page, acc_key: str, rec: dict, state: dict):
    try:
        slug = rec.get("slug")
        target_url = f"{BASE_URL}/users/{slug}" if slug else URLS["home"]
        page.goto(target_url, wait_until="domcontentloaded", timeout=25_000)
        _human_pause(1.2, 2.0)
        direct_btn = page.locator("button:has-text('Открыть задания')").first
        if direct_btn.is_visible(timeout=2000):
            direct_btn.click()
            _human_pause(1.5, 2.2)
        else:
            if not _open_profile_menu(page, acc_key):
                log(f"[{acc_key}] Could not open profile menu for quests; skipping quests this pass.", "WARN")
                return
            page.locator(":text-is('Задания'), a:has-text('Задания'), button:has-text('Задания'), div:text-is('Задания')").first.click()
            _human_pause(1.5, 2.2)

        personal_tab = page.locator("button:has-text('Личные'), [role='tab']:has-text('Личные'), div:text-is('Личные')").first
        if personal_tab.is_visible(timeout=2500):
            personal_tab.click()
            _human_pause(0.8, 1.4)

        # Capture Daily + Weekly + Monthly sections cleanly (scroll modal in steps + click tabs if present)
        collected_chunks = [extract_quests_slice(page.locator("body").inner_text(timeout=4000))]
        for tab_label in ("Еженедельные", "Ежемесячные"):
            try:
                tab_loc = page.locator(f"button:has-text('{tab_label}'), [role='tab']:has-text('{tab_label}')").first
                if tab_loc.is_visible(timeout=500):
                    tab_loc.click()
                    _human_pause(0.6, 1.0)
                    collected_chunks.append(extract_quests_slice(page.locator("body").inner_text(timeout=3000)))
            except Exception:
                pass
        try:
            for frac in (0.4, 0.8, 1.0):
                page.evaluate(
                    """(f) => {
                        const els = Array.from(document.querySelectorAll('div')).filter(d => d.scrollHeight > d.clientHeight + 40 && d.clientHeight > 200);
                        for (const el of els.slice(-3)) { el.scrollTop = Math.round(el.scrollHeight * f); }
                    }""",
                    frac,
                )
                _human_pause(0.4, 0.7)
                collected_chunks.append(extract_quests_slice(page.locator("body").inner_text(timeout=3000)))
        except Exception:
            pass

        page.keyboard.press("Escape")
        _human_pause(0.5, 1.0)

        combined_text = "\n".join(collected_chunks)
        parsed = parse_quests_structured(combined_text)
        plan = compute_daily_quest_plan(parsed)
        active_list = [k for k, v in plan.items() if v > 0]
        ignored_titles = [
            q["title"]
            for sec in ("daily", "weekly", "monthly")
            for q in parsed.get(sec, [])
            if q.get("action") == "ignored" and not q.get("completed")
        ]
        log(f"[{acc_key}] Quests parsed (D={len(parsed['daily'])}, W={len(parsed['weekly'])}, M={len(parsed['monthly'])}) | Plan today: { {k: v for k, v in plan.items() if v > 0} or 'none' }")
        trace_event(acc_key, "quests_modal", True, page.url, {"active": active_list, "plan_today": plan, "counts": {"daily": len(parsed["daily"]), "weekly": len(parsed["weekly"]), "monthly": len(parsed["monthly"])}})
        save_acc_quests(acc_key, {
            "date": datetime.now(KYIV_TZ).strftime("%Y-%m-%d"),
            "slug": rec.get("slug", ""),
            "daily": parsed["daily"],
            "weekly": parsed["weekly"],
            "monthly": parsed["monthly"],
            "plan_today": plan,
            "ignored_quests": ignored_titles,
            "raw_quests_text": parsed["raw_quests_text"][:2500],
        })

        today_str_q = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
        done_today = rec.get("quest_actions_today") or {}
        if done_today.get("date") != today_str_q:
            done_today = {"date": today_str_q}
        # Trust the live site: if a daily quest shows 0 progress on site, reset stale local counter AT MOST ONCE per day
        resets_today = done_today.setdefault("_resets", {})
        for dq in parsed.get("daily", []):
            act_k = dq.get("action")
            if act_k in _QUEST_DAILY_MAX and not dq.get("completed") and int(dq.get("done", 0)) == 0:
                if int(done_today.get(act_k, 0)) > 0 and int(resets_today.get(act_k, 0)) < 1:
                    log(f"[{acc_key}] Live site shows 0 progress for daily '{act_k}'; resetting stale local counter (1/1).")
                    done_today[act_k] = 0
                    resets_today[act_k] = 1
        for act_k, cap_v in _QUEST_DAILY_MAX.items():
            already = int(done_today.get(act_k, 0))
            remaining_budget = max(0, cap_v - already)
            plan[act_k] = min(plan.get(act_k, 0), remaining_budget)

        if plan["subscribe_team"] > 0:
            _do_quest_subscribe_team(page, acc_key)
            done_today["subscribe_team"] = int(done_today.get("subscribe_team", 0)) + 1
        if plan["rate_titles"] > 0 or plan["share_titles"] > 0:
            rs_target = max(plan["rate_titles"], plan["share_titles"])
            _do_quest_rate_and_share(page, acc_key, state, do_rate=(plan["rate_titles"] > 0), do_share=(plan["share_titles"] > 0), target=rs_target)
            if plan["rate_titles"] > 0:
                done_today["rate_titles"] = int(done_today.get("rate_titles", 0)) + rs_target
            if plan["share_titles"] > 0:
                done_today["share_titles"] = int(done_today.get("share_titles", 0)) + rs_target
        if plan["like_comments"] > 0:
            actual_liked = _do_quest_like_comments(page, acc_key, state, target=plan["like_comments"])
            if actual_liked > 0:
                done_today["like_comments"] = int(done_today.get("like_comments", 0)) + actual_liked
        if plan["contest_votes"] > 0 and time.time() >= float(rec.get("contest_retry_ts", 0)):
            actual_votes = _do_quest_contest_votes(page, acc_key, rec, target=plan["contest_votes"])
            if actual_votes > 0:
                done_today["contest_votes"] = int(done_today.get("contest_votes", 0)) + actual_votes
        elif plan.get("contest_votes", 0) == 0:
            rec["contest_retry_ts"] = 0.0
        if plan["forge_split"] > 0:
            _run_forge_split_once(page, acc_key, rec)
            done_today["forge_split"] = int(done_today.get("forge_split", 0)) + 1
        if plan["add_bookmark"] > 0:
            _ensure_manhua_bookmarks(page, acc_key, rec, state, min_count=5, add_new_count=plan["add_bookmark"])
            done_today["add_bookmark"] = int(done_today.get("add_bookmark", 0)) + plan["add_bookmark"]
        rec["quest_actions_today"] = done_today
        executed_any = any(int(plan.get(k, 0)) > 0 for k in ("subscribe_team", "rate_titles", "share_titles", "contest_votes", "forge_split", "add_bookmark"))
        if executed_any:
            # Brief pause + re-verify quests modal on site so logs/quests_acc_N.json reflects actual post-execution status
            try:
                _human_pause(6.0, 9.0)
                page.goto(target_url, wait_until="domcontentloaded", timeout=25_000)
                _human_pause(1.2, 1.8)
                dbtn2 = page.locator("button:has-text('Открыть задания')").first
                if dbtn2.is_visible(timeout=2000):
                    dbtn2.click()
                    _human_pause(1.2, 1.8)
                    ptab2 = page.locator("button:has-text('Личные'), [role='tab']:has-text('Личные'), div:text-is('Личные')").first
                    if ptab2.is_visible(timeout=2000):
                        ptab2.click()
                        _human_pause(0.8, 1.2)
                    post_chunks = [extract_quests_slice(page.locator("body").inner_text(timeout=3500))]
                    page.keyboard.press("Escape")
                    post_parsed = parse_quests_structured("\n".join(post_chunks))
                    if post_parsed.get("daily"):
                        save_acc_quests(acc_key, {
                            "date": today_str_q,
                            "slug": rec.get("slug", ""),
                            "verified_after_run": True,
                            "daily": post_parsed["daily"],
                            "weekly": post_parsed["weekly"] or parsed["weekly"],
                            "monthly": post_parsed["monthly"] or parsed["monthly"],
                            "plan_today": plan,
                            "quest_actions_today": done_today,
                            "ignored_quests": ignored_titles,
                        })
            except Exception:
                pass

        rec["quests_checked_date"] = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
        trace_event(acc_key, "quests_done", True, page.url, {"active_executed": active_list})
    except Exception as e:
        log(f"[{acc_key}] Quests processing warning: {e}", "WARN")
        if float(rec.get("contest_retry_ts", 0)) > 0 and time.time() >= float(rec.get("contest_retry_ts", 0)):
            rec["contest_retry_ts"] = time.time() + 600
        trace_event(acc_key, "quests_done", False, page.url, {"error": str(e), "dom": _dom_snapshot(page)})


def _choose_best_card_index(result_cards: list[dict], has_premium: bool = False) -> tuple[int, dict]:
    """Always picks the highest rarity among unlocked cards (2 without premium); random tiebreak on equal rank."""
    limit = len(result_cards) if has_premium else min(2, len(result_cards))
    scored = []
    for idx in range(limit):
        c = result_cards[idx]
        rank_str = str(c.get("rank") or "F").upper()
        score = RANK_PRIORITY.get(rank_str, 1)
        anim = 1 if c.get("animated") else 0
        scored.append((score, anim, random.random(), idx, c))
    if not scored:
        return 0, (result_cards[0] if result_cards else {})
    scored.sort(reverse=True)
    _, _, _, best_idx, best_card = scored[0]
    return best_idx, best_card


def _roll_hardcore_packs(page: Page, acc_key: str, rec: dict):
    """Verified GraphQL Sunday Hardcore pack opener (480 coins/roll, picks highest rarity of 2)."""
    user_id = rec.get("user_id")
    if not user_id:
        return
    try:
        pack_res = gql_call(page, GQL_FETCH_PACK_AND_PENDING, {"slug": HARDCORE_PACK_SLUG}, "fetchPackAndPending")
        data = pack_res.get("data") or {}
        pack = data.get("cardPack")
        if not pack:
            return
        pack_id = pack["id"]
        pack_cost = int(pack.get("points") or HARDCORE_PACK_COST)

        # Finish any pending opens first
        pending = list(data.get("viewerPendingCardPackOpens") or [])
        if pending:
            opens_input = []
            for op in pending:
                rcards = op.get("resultCards") or []
                if rcards:
                    best_idx, _ = _choose_best_card_index(rcards)
                    opens_input.append({"openId": op["id"], "packId": (op.get("pack") or {}).get("id") or pack_id, "indexes": [best_idx]})
            if opens_input:
                gql_call(page, GQL_BULK_CHOOSE_PACK_OPEN, {"input": {"opens": opens_input}}, "bulkChooseCardPackOpen")
                _human_pause(1.5, 2.5)

        rolls_avail = int(rec.get("coins", 0)) // pack_cost
        rolls_done = 0
        for _ in range(min(rolls_avail, 20)):
            _human_pause(2.0, 3.2)
            open_res = gql_call(
                page,
                GQL_OPEN_CARD_PACK,
                {"input": {"packId": pack_id, "userId": user_id, "currency": "POINTS", "rolls": 1}},
                "openCardPack",
            )
            opens_list = ((open_res.get("data") or {}).get("openCardPack") or {}).get("opens") or []
            if not opens_list:
                break
            _human_pause(2.2, 3.5)
            choose_payload = []
            for op in opens_list:
                rcards = op.get("resultCards") or []
                if rcards:
                    best_idx, _ = _choose_best_card_index(rcards)
                    choose_payload.append({"openId": op["id"], "packId": pack_id, "indexes": [best_idx]})
            if choose_payload:
                gql_call(page, GQL_BULK_CHOOSE_PACK_OPEN, {"input": {"opens": choose_payload}}, "bulkChooseCardPackOpen")
                rolls_done += 1
                rec["coins"] = max(0, int(rec.get("coins", 0)) - pack_cost)

        if rolls_done:
            log(f"[{acc_key}] Sunday Hardcore packs opened: {rolls_done} (coins left: {rec['coins']}).")
        rec["sunday_pack_date"] = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
        trace_event(acc_key, "hardcore_pack", True, page.url, {"rolls_done": rolls_done, "coins_left": rec.get("coins", 0)})
    except Exception as e:
        log(f"[{acc_key}] Hardcore pack warning: {e}", "WARN")
        trace_event(acc_key, "hardcore_pack", False, page.url, {"error": str(e)})


def _activate_pending_promos(page: Page, acc_key: str, state: dict):
    queue = state.get("promo_queue", [])
    if not queue:
        return
    for item in queue:
        if acc_key in item.get("activated_by", []):
            continue
        code = item["code"].strip().upper()
        try:
            res = gql_call(page, GQL_REDEEM_PROMO, {"input": {"code": code}}, "redeemRedemption")
            if (res.get("data") or {}).get("redeemRedemption") or not res.get("errors"):
                item.setdefault("activated_by", []).append(acc_key)
                log(f"[{acc_key}] Activated promo code via GraphQL: {code}")
                continue
            # UI fallback
            page.goto(URLS["home"], wait_until="domcontentloaded", timeout=25_000)
            _human_pause(1.0, 1.8)
            if _open_profile_menu(page, acc_key):
                page.locator("text=Активировать промокод").first.click()
                _human_pause(0.8, 1.4)
                inp = page.locator("input[placeholder*='код' i], [role='dialog'] input").first
                inp.fill(code)
                _human_pause(0.5, 1.0)
                page.locator("button:has-text('Окей')").first.click()
                _human_pause(1.5, 2.2)
                page.keyboard.press("Escape")
            item.setdefault("activated_by", []).append(acc_key)
            log(f"[{acc_key}] Submitted promo code: {code}")
        except Exception as e:
            log(f"[{acc_key}] Promo activation warning for {code}: {e}", "WARN")


def ensure_account_session(
    browser: Browser,
    acc: dict,
    proxy_pool,
    sessions: dict,
    diag_tracker: dict | None = None,
    max_attempts: int = 4,
) -> bool:
    """
    Phase 1 (Bootstrap): Guarantees an account has a verified saved session in sessions.enc.
    Runs Camoufox login with automatic IP rotation (up to max_attempts) without manual user action.
    """
    acc_key = acc["key"]
    proxy_url = proxy_pool.ensure_proxy(acc_key, acc["index"])
    if sessions.get(acc_key):
        # Quick verify existing session on senkuro.com
        ctx = _create_context(browser, proxy_url, sessions.get(acc_key), acc.get("index", 1))
        page = ctx.new_page()
        try:
            page.goto(URLS["home"], wait_until="domcontentloaded", timeout=35_000)
            _human_pause(1.2, 2.0)
            if _is_logged_in(page):
                return True
            log(f"[{acc_key}] Saved session expired; re-logging in via Camoufox...", "WARN")
        except Exception:
            pass
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    token_val, native_cookies, err_png, last_diag = None, [], None, ""
    active_proxy = proxy_url
    for attempt in range(1, max_attempts + 1):
        token_val, native_cookies, err_png, last_diag = login_via_camoufox(acc, active_proxy)
        if token_val or any(c.get("name") == "access_token" and c.get("value") for c in (native_cookies or [])):
            break
        if "CAMOUFOX_BAD_CREDS" in last_diag:
            log(f"[{acc_key}] Stopping retries: invalid email/password reported by SSO.", "ERROR")
            break
        if attempt < max_attempts:
            log(f"[{acc_key}] Login attempt {attempt}/{max_attempts} failed; rotating to fresh unique Opera VPN IP...", "WARN")
            new_proxy = proxy_pool.rotate_proxy(acc_key, acc["index"])
            if new_proxy:
                active_proxy = new_proxy
            time.sleep(3.0)

    pw_cookies = convert_cdp_cookies_to_playwright(token_val, native_cookies)
    if not pw_cookies:
        log(f"[{acc_key}] Login failed after {max_attempts} Camoufox attempts. Diag: {last_diag[:240]}", "ERROR")
        trace_event(acc_key, "login_camoufox", False, "", {"diag": last_diag[:300], "attempts": max_attempts, "ip": proxy_pool.get_ip(acc_key)})
        if err_png and diag_tracker is not None and not diag_tracker.get("sent_login_png"):
            diag_tracker["sent_login_png"] = True
            send_photo_bytes(err_png, f"Диагностика входа ({acc_key}): {last_diag[:260]}")
        return False

    ctx = _create_context(browser, active_proxy, None, acc.get("index", 1))
    page = ctx.new_page()
    try:
        ctx.add_cookies(pw_cookies)
        page.goto(URLS["home"], wait_until="domcontentloaded", timeout=35_000)
        _human_pause(1.8, 2.8)
        if not _is_logged_in(page):
            log(f"[{acc_key}] Cookies applied but senkuro.com still not authenticated.", "ERROR")
            return False
        sessions[acc_key] = ctx.storage_state()
        save_sessions(sessions)
        log(f"[{acc_key}] Session verified on senkuro.com and saved to sessions.enc.")
        trace_event(acc_key, "login_camoufox", True, page.url, {"ip": proxy_pool.get_ip(acc_key)})
        return True
    finally:
        try:
            ctx.close()
        except Exception:
            pass



def _parse_cards_history_last_drop_ts(body_text: str) -> float | None:
    """
    Parse https://senkuro.com/settings/cards ('История карт') for the topmost
    'Выпало' event (manhua reading drop — both full cards and shards).
    Ignores 'Пак ...', 'Улучшение', 'Раскол'.
    Respects Senkuro's floor-rounded hour labels ('1 час назад' = 1:00..1:59,
    '2 часа назад' = 2:00..2:59, '3 часа назад' = >= 3:00).
    Returns:
      - float > 0: conservative timestamp of last reading drop (< 3h ago)
      - 0.0: last reading drop was >= 3h ago (or none) -> cooldown is clear
      - None: page didn't render 'История карт' properly
    """
    low = (body_text or "").lower()
    if "история карт" not in low:
        return None

    lines = [ln.strip().lower() for ln in body_text.splitlines() if ln.strip()]
    now = time.time()
    time_re = re.compile(
        r"^(только что|меньше минуты.*|\d+\s+секунд.*|\d+\s+минут.*|\d+\s+час.*|вчера|позавчера|\d+\s+дн.*|\d+\s+недел.*|\d+\s+месяц.*)$"
    )
    current_time_str = ""
    for ln in lines:
        if time_re.match(ln):
            current_time_str = ln
            continue
        if ln == "выпало":
            if not current_time_str:
                return None
            if "только что" in current_time_str or "меньше минуты" in current_time_str or "секунд" in current_time_str:
                return now - 30
            m_min = re.search(r"(\d+)\s+минут", current_time_str)
            if m_min:
                mins = int(m_min.group(1))
                return (now - mins * 60) if mins < 180 else 0.0
            m_hr = re.search(r"(\d+)\s+час", current_time_str)
            if m_hr:
                hrs = int(m_hr.group(1))
                # Floor-rounding safe bound: 1h -> now-3600, 2h -> now-7200, >=3h -> cooldown clear
                return (now - hrs * 3600) if hrs < 3 else 0.0
            # вчера / позавчера / N дней / недель / месяцев -> cooldown definitely clear
            return 0.0
    # Page loaded ('История карт' present) but no 'Выпало' entries visible
    return 0.0


def _check_cards_history_last_drop(page: Page, acc_key: str) -> float | None:
    """Open /settings/cards and extract the topmost reading drop ('Выпало') timestamp."""
    try:
        page.goto(URLS["cards_settings"], wait_until="domcontentloaded", timeout=20_000)
        _human_pause(1.2, 1.8)
        body_text = page.locator("body").inner_text(timeout=4000)
        ts = _parse_cards_history_last_drop_ts(body_text)
        log(f"[{acc_key}] Checked /settings/cards ('Выпало'): ts={'clear(>=3h)' if ts == 0.0 else ('unparsed' if ts is None else f'{int((time.time()-ts)/60)}m ago')}.")
        return ts
    except Exception as e:
        log(f"[{acc_key}] /settings/cards check failed: {e}", "WARN")
        return None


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
    rec = _ensure_acc_record(state, acc_key, acc.get("slug_hint", ""))
    today_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")

    if rec.get("drops_date") != today_str:
        rec["drops_date"] = today_str
        rec["drops_today"] = 0
        rec["forge_crafts_today"] = 0
        rec["drops_target"] = random.randint(4, 5)

    if proxy_pool is not None:
        rec["last_ip"] = proxy_pool.get_ip(acc_key)

    ctx = _create_context(browser, proxy_url, sessions.get(acc_key), acc.get("index", 1))
    page = ctx.new_page()
    try:
        try:
            resp = page.goto(URLS["home"], wait_until="domcontentloaded", timeout=35_000)
            if resp and resp.status >= 500:
                raise SenkuroSiteError(f"HTTP {resp.status} on senkuro.com")
        except PWTimeout:
            raise SenkuroSiteError("Timeout opening senkuro.com")

        _human_pause(1.2, 2.0)
        if not _is_logged_in(page):
            if _try_quick_relogin_click(page, acc_key):
                sessions[acc_key] = ctx.storage_state()
                save_sessions(sessions)
            else:
                log(f"[{acc_key}] Session invalid during work cycle; clearing for immediate Camoufox re-login.", "WARN")
                sessions.pop(acc_key, None)
                save_sessions(sessions)
                update_acc_summary_meta(acc_key, {"session_ok": False})
                return

        # Sync profile/cards on version upgrade (live reconcile) or when needed (>2h since last sync)
        force_reconcile = bool(rec.get("needs_live_reconcile"))
        if force_reconcile or not rec.get("user_id") or not rec.get("slug") or (time.time() - float(rec.get("last_sync_ts", 0))) >= 7200:
            _sync_profile_and_cards(page, acc, rec)
            rec["last_sync_ts"] = time.time()
            if force_reconcile:
                # Permanently blacklist confirmed no-autoscroll titles (e.g. xing-wu-shen-jue)
                bad_list = state.setdefault("bad_titles", [])
                if "xing-wu-shen-jue" not in bad_list:
                    bad_list.append("xing-wu-shen-jue")
                live_cards = sum(int(v) for v in (rec.get("cards") or {}).values())
                # Never compare drops_today against total inventory (forge/previous days change live_cards).
                # Instead, verify actual cooldown via /settings/cards ('Выпало' only).
                site_drop_ts = _check_cards_history_last_drop(page, acc_key)
                if site_drop_ts == 0.0:
                    rec["last_drop_ts"] = 0.0
                elif site_drop_ts is not None and site_drop_ts > 0:
                    local_ts = float(rec.get("last_drop_ts", 0))
                    # Keep exact local timestamp if it already falls in the same ~1h bucket
                    if local_ts <= 0 or abs(local_ts - site_drop_ts) > 3900:
                        rec["last_drop_ts"] = site_drop_ts
                rec["needs_live_reconcile"] = False
                log(f"[{acc_key}] Live reconcile complete: live_cards={live_cards}, drops_today={rec.get('drops_today', 0)}.")

        _activate_pending_promos(page, acc_key, state)

        did_work = False
        site_lag_hit = False
        # 1. On Mon-Sat (or /testfarm): READ CHAPTERS & COLLECT CARD DROP FIRST so 3h 02m cooldown starts immediately!
        if not is_sunday:
            cooldown_ok = (time.time() - float(rec.get("last_drop_ts", 0))) >= DROP_COOLDOWN_SECONDS
            if cooldown_ok and rec["drops_today"] < rec["drops_target"]:
                prev_retry = float(rec.get("next_retry_ts", 0))
                if _farm_one_card_drop(page, acc_key, rec, state):
                    did_work = True
                elif float(rec.get("next_retry_ts", 0)) > max(prev_retry, time.time() + 1200):
                    # Site lag detected — respect 30-min backoff and skip extra requests this cycle
                    site_lag_hit = True
                else:
                    # Disputed case (no drop after reading): verify /settings/cards for an active cooldown
                    site_drop_ts = _check_cards_history_last_drop(page, acc_key)
                    if site_drop_ts is not None and site_drop_ts > 0:
                        rec["last_drop_ts"] = site_drop_ts
                        rec["next_retry_ts"] = 0.0
                    else:
                        rec["next_retry_ts"] = max(float(rec.get("next_retry_ts", 0)), time.time() + 600)

        # 2. Personal quests AFTER reading (every day including Sunday)
        if not site_lag_hit and (
            rec.get("quests_checked_date") != today_str
            or (
                float(rec.get("contest_retry_ts", 0)) > 0
                and time.time() >= float(rec.get("contest_retry_ts", 0))
            )
        ):
            _process_personal_quests(page, acc_key, rec, state)
            if rec.get("quests_checked_date") == today_str:
                did_work = True
            else:
                rec["next_retry_ts"] = max(float(rec.get("next_retry_ts", 0)), time.time() + 600)

        # 3. Sunday Hardcore packs + Daily Forge craft
        if not site_lag_hit:
            if is_sunday and rec.get("sunday_pack_date") != today_str:
                _roll_hardcore_packs(page, acc_key, rec)
                did_work = True
            _run_forge_craft(page, acc_key, rec)

        if did_work and not site_lag_hit:
            rec["next_retry_ts"] = 0.0
            _sync_profile_and_cards(page, acc, rec)
            rec["last_sync_ts"] = time.time()

        rec["last_active_ts"] = time.time()
        sessions[acc_key] = ctx.storage_state()
        save_sessions(sessions)
        save_state(state)
        update_acc_summary_meta(acc_key, {
            "slug": rec.get("slug", ""),
            "user_id": rec.get("user_id", ""),
            "level": rec.get("level", 0),
            "coins": rec.get("coins", 0),
            "cards_total": sum((rec.get("cards") or {}).values()),
            "drops_today": rec.get("drops_today", 0),
            "quests_checked_date": rec.get("quests_checked_date", ""),
            "last_ip": rec.get("last_ip", ""),
            "session_ok": True,
        })
    finally:
        try:
            ctx.close()
        except Exception:
            pass


# ==============================================================================
# SUNDAY S-CARD TRADES (Lv.5+, strictly 1 S <-> 1 A to MAIN_USER, once/Sunday)
# ==============================================================================

def _extract_tradeable_cards(nodes: list[dict], target_rank: str) -> list[dict]:
    """
    Expands unlocked, non-shard cards of the exact target_rank into individual tradeable units.
    Never includes locked cards or shards.
    """
    units: list[dict] = []
    target_rank = target_rank.upper()
    for n in nodes:
        if n.get("locked") or n.get("shard"):
            continue
        card = n.get("card") or {}
        rank = str(card.get("rank") or "").upper()
        if rank != target_rank:
            continue
        card_id = str(n.get("cardId") or card.get("id") or "")
        if not card_id:
            continue
        qty = max(1, int(n.get("quantity") or 1))
        titles = card.get("titles") or []
        title = str(titles[0].get("content") or "") if titles and isinstance(titles[0], dict) else ""
        for _ in range(qty):
            units.append({
                "cardId": card_id,
                "slug": str(card.get("slug") or ""),
                "modifier": int(n.get("modifier") or 0),
                "rank": rank,
                "title": title,
            })
    return units


def _execute_card_trade_offer(
    page: Page,
    acc_key: str,
    main_user_id: str,
    farm_s_units: list[dict],
    reserved_a_units: list[dict],
) -> bool:
    """
    Opens MAIN_USER's profile trade UI and submits a single bundled trade offer:
    len(farm_s_units) S-cards from farm <-> len(reserved_a_units) unlocked A-cards from MAIN_USER.
    """
    n = min(len(farm_s_units), len(reserved_a_units))
    if n <= 0:
        return False
    farm_s_units = farm_s_units[:n]
    reserved_a_units = reserved_a_units[:n]

    try:
        page.goto(URLS["main_profile"], wait_until="domcontentloaded", timeout=30_000)
        _human_pause(1.5, 2.5)
        _dismiss_age_gate(page)

        # Open trade dialog / page from MAIN_USER's profile
        trade_btn = page.locator(
            "button:has-text('Обмен'), a:has-text('Обмен'), "
            "button:has-text('Предложить обмен'), a:has-text('Предложить обмен')"
        ).first
        if not trade_btn.is_visible(timeout=5000):
            trace_event(acc_key, "sunday_trade_open", False, page.url, {"reason": "trade_btn_not_found"})
            return False
        trade_btn.click()
        _human_pause(1.5, 2.5)

        # Helper to select specific cardIds in a trade picker panel
        def _pick_cards_in_panel(units: list[dict], side_label: str) -> int:
            picked = 0
            for u in units:
                cid = u["cardId"]
                slug = u.get("slug", "")
                selectors = [
                    f"[data-card-id='{cid}']",
                    f"img[src*='{cid}']",
                ]
                if slug:
                    selectors.append(f"img[src*='{slug}']")
                clicked = False
                for sel in selectors:
                    try:
                        el = page.locator(sel).first
                        if el.is_visible(timeout=1500):
                            el.click()
                            _human_pause(0.4, 0.8)
                            picked += 1
                            clicked = True
                            break
                    except Exception:
                        continue
                if not clicked:
                    log(f"[{acc_key}] Trade picker ({side_label}): card {cid} not matched via direct selector.", "WARN")
            return picked

        picked_farm = _pick_cards_in_panel(farm_s_units, "farm_S")
        picked_main = _pick_cards_in_panel(reserved_a_units, "main_A")
        if picked_farm < n or picked_main < n:
            trace_event(acc_key, "sunday_trade_pick", False, page.url, {
                "needed": n, "picked_farm": picked_farm, "picked_main": picked_main,
            })
            return False

        submit_btn = page.locator(
            "button:has-text('Предложить обмен'), button:has-text('Отправить обмен'), button:has-text('Отправить')"
        ).first
        if not submit_btn.is_visible(timeout=4000):
            trace_event(acc_key, "sunday_trade_submit", False, page.url, {"reason": "submit_btn_not_found"})
            return False
        submit_btn.click()
        _human_pause(2.0, 3.0)
        log(f"[{acc_key}] Sunday trade submitted to {MAIN_USER}: {n} S <-> {n} A.")
        trace_event(acc_key, "sunday_trade_submit", True, page.url, {
            "count": n,
            "farm_s_ids": [u["cardId"] for u in farm_s_units],
            "main_a_ids": [u["cardId"] for u in reserved_a_units],
        })
        return True
    except Exception as e:
        log(f"[{acc_key}] Sunday trade error: {e}", "WARN")
        trace_event(acc_key, "sunday_trade_submit", False, page.url, {"error": str(e)[:200]})
        return False


def run_sunday_s_trades(
    accounts: list[dict],
    proxy_pool,
    state: dict,
    sessions: dict,
    browser_launcher,
):
    """
    Phase 3 (Sunday ONLY, strictly once per Sunday after packs & Forge):
    - Only Lv.5+ farm accounts (re-verified live) with >= 1 unlocked S-card participate.
    - Strictly 1 S <-> 1 A (bundles multiple S-cards per account into 1 trade when A-cards allow).
    - Inspects MAIN_USER's unlocked non-shard A-cards once into a shared reservation pool (zero collisions).
    - Never touches locked cards or S-cards on MAIN_USER.
    - Telegram summary:
        * >= 1 trade sent -> aggregated count only (no account names, no skip text).
        * 0 trades sent & eligible Lv.5+ S-cards exist & 0 free A-cards on MAIN_USER -> reminder to split S.
        * No eligible Lv.5+ S-cards yet -> completely silent (does not visit MAIN_USER).
    """
    today_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d")
    if state.get("last_sunday_trade_date") == today_str:
        return

    candidates = []
    for acc in accounts:
        ak = acc["key"]
        if not sessions.get(ak):
            continue
        rec = state.get("accounts", {}).get(ak) or {}
        if int(rec.get("level", 0)) >= TRADE_MIN_LEVEL and int((rec.get("cards") or {}).get("S", 0)) > 0:
            candidates.append(acc)

    if not candidates:
        state["last_sunday_trade_date"] = today_str
        save_state(state)
        log("Sunday S-trades: no Lv.5+ accounts with S-cards yet; skipping silently.")
        return

    from playwright.sync_api import sync_playwright

    main_user_id = ""
    main_a_pool: list[dict] = []
    trades_sent = 0
    confirmed_eligible_accounts = 0

    log(f"Phase 3 (Sunday S->A trades): {len(candidates)} candidate account(s) to check live.")
    with sync_playwright() as p:
        browser = browser_launcher(p)
        try:
            for acc in candidates:
                ak = acc["key"]
                proxy_url = proxy_pool.ensure_proxy(ak, acc["index"])
                ctx = _create_context(browser, proxy_url, sessions.get(ak), acc.get("index", 1))
                page = ctx.new_page()
                try:
                    page.goto(URLS["home"], wait_until="domcontentloaded", timeout=35_000)
                    _human_pause(1.2, 2.0)
                    if not _is_logged_in(page) and not _try_quick_relogin_click(page, ak):
                        log(f"[{ak}] Skipping Sunday trade: session not logged in.", "WARN")
                        continue

                    # Live re-verify Lv.5+ and own unlocked S-cards
                    v_res = gql_call(page, GQL_FETCH_VIEWER, {}, "fetchViewer")
                    v_user = ((v_res.get("data") or {}).get("viewer") or {}).get("user") or {}
                    live_level = int(v_user.get("level") or 0)
                    live_uid = str(v_user.get("id") or "")
                    if live_level < TRADE_MIN_LEVEL or not live_uid:
                        log(f"[{ak}] Live level is {live_level} (< {TRADE_MIN_LEVEL}); skipping Sunday trade.")
                        continue

                    farm_nodes = _fetch_user_cards_gql(page, live_uid)
                    farm_s_units = _extract_tradeable_cards(farm_nodes, "S")
                    if not farm_s_units:
                        continue
                    confirmed_eligible_accounts += 1

                    # Fetch MAIN_USER's unlocked A-cards ONCE into shared reservation pool
                    if not main_user_id:
                        u_res = gql_call(page, GQL_FETCH_USER_BY_SLUG, {"slug": MAIN_USER}, "fetchUserBySlug")
                        main_user_id = str(((u_res.get("data") or {}).get("user") or {}).get("id") or "")
                        if main_user_id:
                            main_nodes = _fetch_user_cards_gql(page, main_user_id)
                            main_a_pool = _extract_tradeable_cards(main_nodes, "A")
                            log(f"Sunday S-trades: {MAIN_USER} has {len(main_a_pool)} free unlocked A-card(s).")

                    if not main_a_pool:
                        break

                    n = min(len(farm_s_units), len(main_a_pool))
                    reserved_a = main_a_pool[:n]
                    main_a_pool = main_a_pool[n:]

                    ok = _execute_card_trade_offer(page, ak, main_user_id, farm_s_units[:n], reserved_a)
                    if ok:
                        trades_sent += 1
                    else:
                        # Return reserved A-cards to pool if offer failed to submit
                        main_a_pool = reserved_a + main_a_pool
                finally:
                    try:
                        ctx.close()
                    except Exception:
                        pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    state["last_sunday_trade_date"] = today_str
    save_state(state)

    if trades_sent >= 1:
        send_message(f"🤝 Воскресные обмены: отправлено трейдов на основу — {trades_sent}.")
    elif confirmed_eligible_accounts > 0 and len(main_a_pool) == 0:
        send_message("⚠️ Воскресные обмены пропущены: на основе нет свободных карт ранга A (пора расколоть S).")
