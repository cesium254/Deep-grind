import time
from crypto_db import log


def login_via_camoufox(acc: dict, proxy_url: str | None) -> tuple[str | None, list[dict], bytes | None, str]:
    """
    v2.0 Anti-detect Firefox login via Camoufox (ZERO Chrome CDP / ZERO Runtime.evaluate):
    - Matches timezone, locale, geolocation, and WebRTC to the Opera VPN exit IP (geoip=True).
    - Opens senkuro.com -> clicks 'Войти' -> fills email/password naturally -> clicks 'Войти' ONCE.
    - Waits patiently for Cloudflare Turnstile invisible check to finish and redirect back with access_token.
    Returns: (access_token, cookies_list, err_png_bytes, diag_str)
    """
    acc_key = acc["key"]
    try:
        from camoufox.sync_api import Camoufox
    except Exception as e:
        log(f"[{acc_key}] Camoufox import failed: {e}", "ERROR")
        return None, [], None, f"Camoufox import failed: {e}"

    kwargs: dict = {
        "headless": False,
        "humanize": True,
        "window": (1280, 900),
    }
    if proxy_url:
        kwargs["proxy"] = {"server": proxy_url}
        kwargs["geoip"] = True

    log(f"[{acc_key}] Starting Camoufox anti-detect Firefox login v2.0 (proxy={proxy_url})...")
    access_token: str | None = None
    all_cookies: list[dict] = []
    err_png: bytes | None = None
    diag_str = "INIT"

    try:
        with Camoufox(**kwargs) as browser:
            page = browser.new_page()
            page.set_default_timeout(30_000)

            page.goto("https://senkuro.com/", wait_until="domcontentloaded", timeout=45_000)
            time.sleep(2.5)

            # Click "Войти" button on senkuro.com
            login_btn = page.locator("a:has-text('Войти'), button:has-text('Войти')").first
            if login_btn.is_visible(timeout=8000):
                login_btn.click()
            else:
                page.goto("https://sso.senkuro.org/auth/login", wait_until="domcontentloaded", timeout=40_000)

            # Wait for SSO login form
            pass_input = page.locator("input[type='password']").first
            pass_input.wait_for(state="visible", timeout=25_000)
            time.sleep(1.5)

            user_input = page.locator(
                "input:not([type='hidden']):not([type='password']):not([type='checkbox'])"
            ).first
            user_input.click()
            user_input.fill("")
            user_input.type(acc["email"], delay=45)
            time.sleep(0.5)

            pass_input.click()
            pass_input.fill("")
            pass_input.type(acc["password"], delay=45)
            time.sleep(0.8)

            submit_btn = page.locator("button:has-text('Войти'), button[type='submit']").first
            submit_btn.click()
            log(f"[{acc_key}] Camoufox submitted SSO form, waiting for Turnstile & redirect...")

            start_t = time.time()
            retried_after_err = False
            while time.time() - start_t < 75.0:
                time.sleep(2.0)

                # Check cookies on senkuro.com
                try:
                    cur_cookies = page.context.cookies()
                    for c in cur_cookies:
                        if c.get("name") == "access_token" and c.get("value") and len(str(c["value"])) > 15:
                            access_token = str(c["value"])
                            all_cookies = cur_cookies
                            log(f"[{acc_key}] Camoufox login SUCCEEDED! (token len={len(access_token)})")
                            return access_token, all_cookies, None, "TOKEN_OK"
                except Exception:
                    pass

                cur_url = page.url or ""
                if "sso.senkuro." in cur_url and "/account" in cur_url:
                    page.goto("https://senkuro.com/", wait_until="domcontentloaded", timeout=30_000)
                    continue

                if "sso.senkuro." in cur_url and "/oauth/" in cur_url:
                    try:
                        allow = page.locator("button:has-text('Разрешить'), button:has-text('Продолжить'), button:has-text('Allow')").first
                        if allow.is_visible(timeout=1500):
                            allow.click()
                    except Exception:
                        pass
                    continue

                # Check page status text
                try:
                    body_txt = (page.inner_text("body") or "").replace("\n", " ")
                    body_clean = " ".join(body_txt.split())
                except Exception:
                    body_clean = ""

                if "Ошибка при прохождении капчи" in body_clean:
                    diag_str = f"CAMOUFOX_CAPTCHA_ERR|{cur_url}|{body_clean[:220]}"
                    if not retried_after_err and (time.time() - start_t) > 12.0:
                        retried_after_err = True
                        log(f"[{acc_key}] Camoufox saw captcha error, waiting 4s and clicking Войти once more...", "WARN")
                        time.sleep(4.0)
                        try:
                            if submit_btn.is_visible(timeout=2000) and not submit_btn.is_disabled():
                                submit_btn.click()
                        except Exception:
                            pass
                elif "Неверн" in body_clean or "не найден" in body_clean.lower():
                    diag_str = f"CAMOUFOX_BAD_CREDS|{cur_url}|{body_clean[:220]}"
                    log(f"[{acc_key}] Camoufox credentials error: {body_clean[:180]}", "ERROR")
                    break
                else:
                    diag_str = f"CAMOUFOX_WAIT|{cur_url}|{body_clean[:220]}"

            # Timed out or failed — collect cookies & diagnostic screenshot
            try:
                all_cookies = page.context.cookies()
                for c in all_cookies:
                    if c.get("name") == "access_token" and c.get("value") and len(str(c["value"])) > 15:
                        access_token = str(c["value"])
                        return access_token, all_cookies, None, "TOKEN_OK"
            except Exception:
                pass
            try:
                err_png = page.screenshot(type="png")
            except Exception:
                pass
    except Exception as e:
        diag_str = f"CAMOUFOX_EXC|{e}"
        log(f"[{acc_key}] Camoufox login exception: {e}", "ERROR")

    return access_token, all_cookies, err_png, diag_str


def login_via_native_chrome(acc: dict, proxy_url: str | None) -> tuple[str | None, list[dict], bytes | None, str]:
    """Alias that routes directly to Camoufox v2.0 anti-detect Firefox login."""
    return login_via_camoufox(acc, proxy_url)


def convert_cdp_cookies_to_playwright(token_val: str | None, raw_cookies: list[dict]) -> list[dict]:
    pw_cookies = []
    if token_val:
        for dom in ("senkuro.com", ".senkuro.com"):
            pw_cookies.append({
                "name": "access_token",
                "value": token_val,
                "domain": dom,
                "path": "/",
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            })
    for c in raw_cookies or []:
        dom = str(c.get("domain") or "")
        if "senkuro" not in dom:
            continue
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        if not name or not val:
            continue
        ss = str(c.get("sameSite") or "Lax")
        if ss not in ("Strict", "Lax", "None"):
            ss = "Lax"
        item = {
            "name": name,
            "value": val,
            "domain": dom,
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", True)),
            "sameSite": ss,
        }
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            item["expires"] = float(exp)
        pw_cookies.append(item)
    return pw_cookies
