import base64
import json
import os
import subprocess
import sys
import time
from crypto_db import log


def _camoufox_worker_main(acc: dict, proxy_url: str | None) -> dict:
    """
    Runs inside an isolated subprocess (clean thread, zero conflict with Playwright sync_api).
    Waits for enabled 'Войти' button before clicking, retries clicks on CAMOUFOX_WAIT or captcha error.
    Returns dict: {"token": str|None, "cookies": list, "err_png_b64": str, "diag": str}
    """
    result = {"token": None, "cookies": [], "err_png_b64": "", "diag": "INIT"}

    try:
        from camoufox.sync_api import Camoufox
    except Exception as e:
        result["diag"] = f"CAMOUFOX_IMPORT_ERR|{e}"
        return result

    kwargs: dict = {
        "headless": False,
        "humanize": True,
        "window": (1280, 900),
    }
    if proxy_url:
        kwargs["proxy"] = {"server": proxy_url}
        kwargs["geoip"] = True

    try:
        with Camoufox(**kwargs) as browser:
            page = browser.new_page()
            page.set_default_timeout(30_000)

            page.goto("https://senkuro.com/", wait_until="domcontentloaded", timeout=45_000)
            time.sleep(2.5)

            login_btn = page.locator("a:has-text('Войти'), button:has-text('Войти')").first
            if login_btn.is_visible(timeout=8000):
                login_btn.click()
            else:
                page.goto("https://sso.senkuro.org/auth/login", wait_until="domcontentloaded", timeout=40_000)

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
            time.sleep(1.0)

            submit_btn = page.locator("button:has-text('Войти'), button[type='submit']").first
            submit_btn.wait_for(state="visible", timeout=15_000)

            # Wait up to 20s for submit button to become enabled (Turnstile/Vue readiness)
            enable_deadline = time.time() + 20.0
            while time.time() < enable_deadline:
                try:
                    if not submit_btn.is_disabled():
                        break
                except Exception:
                    pass
                time.sleep(0.8)

            submit_btn.click()

            start_t = time.time()
            clicks_made = 1
            last_click_t = start_t
            while time.time() - start_t < 80.0:
                time.sleep(2.0)

                try:
                    cur_cookies = page.context.cookies()
                    for c in cur_cookies:
                        if c.get("name") == "access_token" and c.get("value") and len(str(c["value"])) > 15:
                            result["token"] = str(c["value"])
                            result["cookies"] = cur_cookies
                            result["diag"] = "TOKEN_OK"
                            return result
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

                try:
                    body_txt = (page.inner_text("body") or "").replace("\n", " ")
                    body_clean = " ".join(body_txt.split())
                except Exception:
                    body_clean = ""

                if "Неверн" in body_clean or "не найден" in body_clean.lower():
                    result["diag"] = f"CAMOUFOX_BAD_CREDS|{cur_url}|{body_clean[:220]}"
                    break

                if "Ошибка при прохождении капчи" in body_clean:
                    result["diag"] = f"CAMOUFOX_CAPTCHA_ERR|{cur_url}|{body_clean[:220]}"
                    if clicks_made < 3 and (time.time() - last_click_t) >= 12.0:
                        time.sleep(3.0)
                        try:
                            if submit_btn.is_visible(timeout=2000) and not submit_btn.is_disabled():
                                submit_btn.click()
                                clicks_made += 1
                                last_click_t = time.time()
                        except Exception:
                            pass
                else:
                    result["diag"] = f"CAMOUFOX_WAIT|{cur_url}|{body_clean[:220]}"
                    # Fix for acc_6/acc_2: if still on /auth/login with enabled button and no spinner, click again!
                    if (
                        "sso.senkuro." in cur_url
                        and "/auth/login" in cur_url
                        and clicks_made < 3
                        and (time.time() - last_click_t) >= 18.0
                    ):
                        try:
                            if submit_btn.is_visible(timeout=1500) and not submit_btn.is_disabled():
                                submit_btn.click()
                                clicks_made += 1
                                last_click_t = time.time()
                        except Exception:
                            pass

            try:
                cur_cookies = page.context.cookies()
                for c in cur_cookies:
                    if c.get("name") == "access_token" and c.get("value") and len(str(c["value"])) > 15:
                        result["token"] = str(c["value"])
                        result["cookies"] = cur_cookies
                        result["diag"] = "TOKEN_OK"
                        return result
                result["cookies"] = cur_cookies
            except Exception:
                pass
            try:
                png = page.screenshot(type="png")
                result["err_png_b64"] = base64.b64encode(png).decode("ascii")
            except Exception:
                pass
    except Exception as e:
        result["diag"] = f"CAMOUFOX_EXC|{e}"

    return result


def login_via_camoufox(acc: dict, proxy_url: str | None) -> tuple[str | None, list[dict], bytes | None, str]:
    """
    Launches Camoufox login in an isolated subprocess so it NEVER conflicts with
    Playwright sync_api event loops. Credentials passed via stdin JSON only.
    """
    acc_key = acc["key"]
    log(f"[{acc_key}] Starting Camoufox anti-detect Firefox login v2.3 (proxy={proxy_url})...")
    payload = json.dumps({"acc": acc, "proxy_url": proxy_url}, ensure_ascii=False)
    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--camoufox-worker"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=145,
        )
        stdout = (proc.stdout or "").strip()
        marker = "CAMOUFOX_RESULT_JSON:"
        data = None
        for line in reversed(stdout.splitlines()):
            if line.startswith(marker):
                data = json.loads(line[len(marker):])
                break
        if not data:
            stderr_tail = (proc.stderr or "").strip().replace("\n", " ")[:240]
            log(f"[{acc_key}] Camoufox worker returned no result (rc={proc.returncode}): {stderr_tail}", "ERROR")
            return None, [], None, f"CAMOUFOX_NO_RESULT|rc={proc.returncode}|{stderr_tail}"

        tok = data.get("token")
        cookies = data.get("cookies") or []
        diag = str(data.get("diag") or "")
        err_png = base64.b64decode(data["err_png_b64"]) if data.get("err_png_b64") else None
        if tok:
            log(f"[{acc_key}] Camoufox login SUCCEEDED! (token len={len(tok)})")
        else:
            log(f"[{acc_key}] Camoufox login did not succeed: {diag}", "WARN")
        return tok, cookies, err_png, diag
    except subprocess.TimeoutExpired:
        log(f"[{acc_key}] Camoufox worker timed out after 145s.", "ERROR")
        return None, [], None, "CAMOUFOX_TIMEOUT"
    except Exception as e:
        log(f"[{acc_key}] Camoufox launcher error: {e}", "ERROR")
        return None, [], None, f"CAMOUFOX_LAUNCHER_ERR|{e}"


def login_via_native_chrome(acc: dict, proxy_url: str | None) -> tuple[str | None, list[dict], bytes | None, str]:
    """Alias that routes directly to subprocess-isolated Camoufox v2.3 login."""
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


if __name__ == "__main__" and "--camoufox-worker" in sys.argv:
    raw = sys.stdin.read()
    req = json.loads(raw)
    res = _camoufox_worker_main(req["acc"], req.get("proxy_url"))
    print("CAMOUFOX_RESULT_JSON:" + json.dumps(res, ensure_ascii=False), flush=True)
