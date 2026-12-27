import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from crypto_db import log


def _cdp_ws_call_sync(ws_url: str, method: str, params: dict | None = None, timeout_sec: float = 4.0) -> dict:
    """Single-shot CDP WebSocket call without attaching Playwright or Runtime.enable."""
    u = urlparse(ws_url)
    host = u.hostname or "127.0.0.1"
    port = u.port or 80
    path = u.path
    try:
        with socket.create_connection((host, port), timeout=timeout_sec) as s:
            s.settimeout(timeout_sec)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            s.sendall(req.encode("ascii"))
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = s.recv(4096)
                if not chunk:
                    break
                resp += chunk
            if b"101" not in resp.split(b"\r\n", 1)[0]:
                return {}

            cmd_id = 777
            payload = json.dumps({"id": cmd_id, "method": method, "params": params or {}}, ensure_ascii=False).encode("utf-8")
            length = len(payload)
            mask_key = os.urandom(4)
            header = bytearray([0x81])
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            header.extend(mask_key)
            masked = bytearray(payload[i] ^ mask_key[i % 4] for i in range(length))
            s.sendall(header + masked)

            buf = bytearray(resp.split(b"\r\n\r\n", 1)[1])
            deadline = time.time() + timeout_sec
            while time.time() < deadline:
                while len(buf) < 2:
                    chunk = s.recv(65536)
                    if not chunk:
                        return {}
                    buf.extend(chunk)
                b1 = buf[1]
                plen = b1 & 0x7F
                hlen = 2
                if plen == 126:
                    hlen = 4
                    while len(buf) < hlen:
                        buf.extend(s.recv(65536))
                    plen = struct.unpack("!H", buf[2:4])[0]
                elif plen == 127:
                    hlen = 10
                    while len(buf) < hlen:
                        buf.extend(s.recv(65536))
                    plen = struct.unpack("!Q", buf[2:10])[0]
                if b1 & 0x80:
                    hlen += 4
                while len(buf) < hlen + plen:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                frame_data = bytes(buf[hlen : hlen + plen])
                del buf[: hlen + plen]
                try:
                    msg_obj = json.loads(frame_data.decode("utf-8", errors="ignore"))
                    if msg_obj.get("id") == cmd_id:
                        return msg_obj.get("result") or {}
                except Exception:
                    pass
    except Exception as e:
        log(f"[CDP WS WARN] {method}: {e}", "WARN")
    return {}


def _run_xdotool(args_list: list[str]) -> None:
    if not shutil.which("xdotool"):
        return
    try:
        subprocess.run(["xdotool"] + args_list, timeout=3.5, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def login_via_native_chrome(acc: dict, proxy_url: str | None) -> tuple[str | None, list[dict], bytes | None, str]:
    """
    Native Google Chrome login (ported from working old_check_senkuro.py v43.0):
    Launches /usr/bin/google-chrome-stable WITHOUT Playwright attached,
    fills credentials via single-shot CDP Runtime.evaluate + xdotool fallback,
    logs full untruncated SSO diagnostics (btnDisabled, errors/toasts, iframes),
    and returns (access_token, cdp_cookies, err_png_bytes, last_diag).
    """
    chrome_bin = next(
        (
            c
            for c in (
                "/usr/bin/google-chrome-stable",
                "/usr/bin/google-chrome",
                shutil.which("google-chrome-stable"),
                shutil.which("google-chrome"),
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                shutil.which("chromium"),
            )
            if c and os.path.exists(c)
        ),
        None,
    )
    if not chrome_bin:
        log(f"[{acc['key']}] Native Chrome binary not found.", "ERROR")
        return None, [], None, "Chrome binary not found"

    acc_key = acc["key"]
    cdp_port = 26410 + int(acc.get("index", 1))
    prof_dir = Path(tempfile.gettempdir()) / "DeepGrindProfiles" / acc_key
    cache_dir = Path(tempfile.gettempdir()) / "DeepGrindCache" / acc_key
    prof_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        lp = prof_dir / lock_name
        if lp.exists() or lp.is_symlink():
            try:
                lp.unlink()
            except Exception:
                pass

    sso_eval_js = f"""
    (function() {{
        const LOGIN_STR = {json.dumps(acc["email"])};
        const PASS_STR = {json.dumps(acc["password"])};

        function getCookie(name) {{
            const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
            return m ? decodeURIComponent(m[1]) : '';
        }}

        function setNativeVal(el, val) {{
            if (!el) return;
            el.focus();
            const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
            const desc = Object.getOwnPropertyDescriptor(proto, 'value');
            if (desc && desc.set) desc.set.call(el, val);
            else el.value = val;
            el.dispatchEvent(new InputEvent('input', {{ bubbles: true, inputType: 'insertText', data: val }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        }}

        function toX11(r, ox, oy) {{
            const cTop = Math.max(0, (window.outerHeight || 900) - (window.innerHeight || 810));
            const cLeft = Math.max(0, Math.round(((window.outerWidth || 1280) - (window.innerWidth || 1280)) / 2));
            return {{
                x: Math.round((window.screenX || 0) + cLeft + r.left + ox),
                y: Math.round((window.screenY || 0) + cTop + r.top + oy),
                w: Math.round(r.width),
                h: Math.round(r.height)
            }};
        }}

        const host = window.location.hostname;
        const path = window.location.pathname;
        const bodyTxt = document.body ? (document.body.innerText || '') : '';

        if (!document.body || bodyTxt.includes('Приготовьтесь к приключениям')) {{
            return JSON.stringify({{ stage: 'SPLASH_LOADING', url: location.href }});
        }}

        if (host.includes('senkuro.com')) {{
            if (path.includes('/auth/')) {{
                let authEnterTs = parseInt(sessionStorage.getItem('senkuro_auth_enter_ts') || '0', 10);
                if (!authEnterTs) {{
                    authEnterTs = Date.now();
                    sessionStorage.setItem('senkuro_auth_enter_ts', String(authEnterTs));
                }}
                if (bodyTxt.includes('Отсутствуют важные данные') || (Date.now() - authEnterTs > 12000)) {{
                    sessionStorage.removeItem('senkuro_auth_enter_ts');
                    sessionStorage.removeItem('senkuro_login_click_ts');
                    window.location.href = 'https://senkuro.com/';
                }}
                return JSON.stringify({{ stage: 'OAUTH_CALLBACK', url: location.href }});
            }}
            sessionStorage.removeItem('senkuro_auth_enter_ts');

            const tok = getCookie('access_token');
            const loginBtn = Array.from(document.querySelectorAll('a, button')).find(el => {{
                const t = (el.innerText || el.textContent || '').trim();
                return t === 'Войти' || t === 'Вход';
            }});

            if (!loginBtn && tok && tok.length > 15) {{
                return JSON.stringify({{ stage: 'TOKEN_OK', token: tok, url: location.href }});
            }}

            if (loginBtn) {{
                const r = loginBtn.getBoundingClientRect();
                const bBox = toX11(r, r.width / 2, r.height / 2);
                const lastClickTs = parseInt(sessionStorage.getItem('senkuro_login_click_ts') || '0', 10);
                if (Date.now() - lastClickTs > 11000) {{
                    sessionStorage.setItem('senkuro_login_click_ts', String(Date.now()));
                    loginBtn.click();
                }}
                return JSON.stringify({{ stage: 'CLICK_LOGIN_BTN', url: location.href, btnBox: bBox }});
            }}

            if (tok && tok.length > 15) {{
                return JSON.stringify({{ stage: 'TOKEN_OK', token: tok, url: location.href }});
            }}
            return JSON.stringify({{ stage: 'SENKURO_WAIT', url: location.href }});
        }}

        if (host.includes('sso.senkuro.')) {{
            if (!window.__skShadowHooked) {{
                window.__skShadowHooked = true;
                window.__tsHosts = window.__tsHosts || [];
                try {{
                    const origAttach = Element.prototype.attachShadow;
                    Element.prototype.attachShadow = function(init) {{
                        const sr = origAttach.call(this, init);
                        try {{ window.__tsHosts.push({{ host: this, shadow: sr }}); }} catch (e) {{}}
                        return sr;
                    }};
                }} catch (e) {{}}
            }}

            if (path.includes('/account') || bodyTxt.includes('Популярные действия') || bodyTxt.includes('Выйти')) {{
                window.location.href = 'https://senkuro.com/';
                return JSON.stringify({{ stage: 'SSO_ACCOUNT_REDIRECT', url: location.href }});
            }}

            if (path.includes('/oauth/')) {{
                const allowBtn = Array.from(document.querySelectorAll('button, a')).find(el => {{
                    const t = (el.innerText || '').trim().toLowerCase();
                    return t.includes('разрешить') || t.includes('продолжить') || t.includes('авториз') || t.includes('allow');
                }});
                if (allowBtn) allowBtn.click();
                return JSON.stringify({{ stage: 'SSO_OAUTH_ALLOW', url: location.href }});
            }}

            const passInput = document.querySelector('input[type="password"]');
            if (passInput && passInput.offsetParent !== null) {{
                const allInputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="password"]):not([type="checkbox"])')).filter(i => i.offsetParent !== null);
                const userInput = allInputs[0];

                if (userInput && userInput.value !== LOGIN_STR) setNativeVal(userInput, LOGIN_STR);
                if (passInput.value !== PASS_STR) setNativeVal(passInput, PASS_STR);

                const submitBtn = Array.from(document.querySelectorAll('button')).find(b => {{
                    const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                    return t === 'войти' || t === 'продолжить' || t === 'вход' || t === 'login' || t.includes('войти');
                }}) || document.querySelector('button[type="submit"]');

                let tsToken = '';
                try {{
                    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {{
                        tsToken = window.turnstile.getResponse() || '';
                    }}
                }} catch (e) {{}}
                const tsInput = document.querySelector("input[name='cf-turnstile-response']");
                if (!tsToken && tsInput && tsInput.value) tsToken = tsInput.value;

                const pr = passInput.getBoundingClientRect();
                const br = submitBtn ? submitBtn.getBoundingClientRect() : null;
                let tsBox = null;
                const cand = document.querySelector('.cf-turnstile, [id*="turnstile"], [class*="turnstile"], [class*="captcha"]');
                if (cand && cand.getBoundingClientRect().height > 20) {{
                    const cr = cand.getBoundingClientRect();
                    tsBox = toX11(cr, 28, cr.height / 2);
                }} else if (br && (br.top - pr.bottom) >= 45) {{
                    tsBox = toX11({{ left: pr.left, top: pr.bottom + 8, width: pr.width, height: br.top - pr.bottom - 16 }}, 28, (br.top - pr.bottom - 16) / 2);
                }}

                const lastSub = parseInt(sessionStorage.getItem('senkuro_sso_submit_ts') || '0', 10);
                if (Date.now() - lastSub > 8500) {{
                    sessionStorage.setItem('senkuro_sso_submit_ts', String(Date.now()));
                    setTimeout(() => {{
                        if (userInput && userInput.value !== LOGIN_STR) setNativeVal(userInput, LOGIN_STR);
                        if (passInput && passInput.value !== PASS_STR) setNativeVal(passInput, PASS_STR);
                        if (submitBtn) submitBtn.click();
                    }}, 750);
                }}

                const errs = Array.from(document.querySelectorAll('[class*="error" i], [class*="alert" i], [class*="toast" i], [role="alert"], [class*="notification" i]'))
                    .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim())
                    .filter(Boolean)
                    .slice(0, 3);
                const iframes = Array.from(document.querySelectorAll('iframe')).map(f => (f.src || '').slice(0, 60)).filter(Boolean).slice(0, 3);
                const btnDisabled = submitBtn ? (submitBtn.disabled || submitBtn.className.includes('disabled')) : null;
                const cleanTxt = bodyTxt.replace(/\\s+/g, ' ').trim();

                return JSON.stringify({{
                    stage: 'SSO_FORM',
                    uOk: !!(userInput && userInput.value === LOGIN_STR),
                    pOk: !!(passInput && passInput.value === PASS_STR),
                    uBox: userInput ? toX11(userInput.getBoundingClientRect(), 60, 18) : null,
                    pBox: toX11(pr, 60, 18),
                    btnDisabled: btnDisabled,
                    btnBox: br ? toX11(br, br.width / 2, br.height / 2) : null,
                    tsBox: tsBox,
                    tsLen: (tsToken || '').length,
                    errs: errs,
                    ifr: iframes,
                    txt: cleanTxt.slice(0, 320)
                }});
            }}
            return JSON.stringify({{ stage: 'SSO_WAIT_INPUTS', url: location.href, txt: bodyTxt.replace(/\\s+/g, ' ').trim().slice(0, 200) }});
        }}

        return JSON.stringify({{ stage: 'OTHER', url: location.href }});
    }})();
    """

    args = [
        chrome_bin,
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--test-type",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--password-store=basic",
        "--disable-save-password-bubble",
        "--disable-features=PasswordManagerOnboarding,PasswordImport",
        "--disable-SmoothScrolling",
        "--wm-window-animations-disabled",
        "--animation-duration-scale=0",
        f"--user-data-dir={prof_dir}",
        f"--disk-cache-dir={cache_dir}",
        "--disk-cache-size=67108864",
        f"--remote-debugging-port={cdp_port}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--window-position=0,0",
        "--window-size=1280,900",
    ]
    if proxy_url:
        args.extend([f"--proxy-server={proxy_url}", "--proxy-bypass-list=<-loopback>"])
    args.append("https://senkuro.com/")

    log(f"[{acc_key}] Starting native Chrome login (CDP=:{cdp_port}, proxy={proxy_url})...")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    access_token_found: str | None = None
    cdp_cookies: list[dict] = []
    err_png: bytes | None = None
    last_stage = ""
    last_ws_url = ""
    clicked_ts_time = 0.0
    clicked_btn_time = 0.0
    typed_fallback_done = False

    try:
        start_t = time.time()
        while time.time() - start_t < 70.0:
            if proc.poll() is not None:
                log(f"[{acc_key}] Native Chrome exited early (code={proc.poll()})", "WARN")
                break
            time.sleep(1.2)

            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.5) as r:
                    tabs = json.loads(r.read().decode("utf-8", errors="ignore"))
            except Exception:
                continue

            page_tabs = [t for t in tabs if t.get("type") == "page" and "senkuro" in str(t.get("url", ""))]
            if not page_tabs:
                page_tabs = [t for t in tabs if t.get("type") == "page"]
            if not page_tabs:
                continue

            ws_u = str(page_tabs[0].get("webSocketDebuggerUrl") or "")
            if not ws_u:
                continue
            last_ws_url = ws_u

            eval_res = _cdp_ws_call_sync(ws_u, "Runtime.evaluate", {"expression": sso_eval_js, "returnByValue": True}, timeout_sec=3.0)
            val_str = str(((eval_res.get("result") or {}).get("value")) or "")
            if not val_str:
                continue

            try:
                st = json.loads(val_str)
            except Exception:
                continue

            stage = st.get("stage", "")
            cur_txt = str(st.get("txt") or "")
            errs = st.get("errs") or []
            ifr = st.get("ifr") or []
            sig = (
                f"{stage}|ts={st.get('tsLen', '-')}|u={st.get('uOk', '-')}|p={st.get('pOk', '-')}"
                f"|btnDis={st.get('btnDisabled', '-')}|errs={errs}|ifr={len(ifr)}|{cur_txt}"
            )
            if sig != last_stage:
                last_stage = sig
                log(f"[{acc_key}] Native login: {sig}")

            if stage == "TOKEN_OK" and st.get("token"):
                access_token_found = str(st["token"]).strip()
                log(f"[{acc_key}] Native Chrome login SUCCEEDED! (token len={len(access_token_found)})")
                break

            if stage == "CLICK_LOGIN_BTN" and st.get("btnBox") and (time.time() - clicked_btn_time > 4.5):
                clicked_btn_time = time.time()
                lb = st["btnBox"]
                _run_xdotool(["mousemove", "--sync", str(lb["x"]), str(lb["y"]), "sleep", "0.12", "click", "1"])

            if stage == "SSO_FORM":
                # If button is still disabled despite uOk/pOk, send real X11 keystroke to trigger Vue v-model
                if st.get("btnDisabled") and not typed_fallback_done and st.get("uBox") and st.get("pBox"):
                    typed_fallback_done = True
                    ub, pb = st["uBox"], st["pBox"]
                    _run_xdotool(["mousemove", "--sync", str(ub["x"]), str(ub["y"]), "click", "1", "key", "ctrl+a", "key", "BackSpace"])
                    _run_xdotool(["type", "--delay", "25", acc["email"]])
                    _run_xdotool(["mousemove", "--sync", str(pb["x"]), str(pb["y"]), "click", "1", "key", "ctrl+a", "key", "BackSpace"])
                    _run_xdotool(["type", "--delay", "25", acc["password"]])
                ts_box = st.get("tsBox")
                if ts_box and int(st.get("tsLen") or 0) == 0 and (time.time() - clicked_ts_time > 5.0):
                    clicked_ts_time = time.time()
                    _run_xdotool(["mousemove", "--sync", str(ts_box["x"]), str(ts_box["y"]), "sleep", "0.12", "click", "1"])
                btn_box = st.get("btnBox")
                if btn_box and st.get("uOk") and st.get("pOk") and (time.time() - clicked_btn_time > 8.5):
                    clicked_btn_time = time.time()
                    _run_xdotool(["mousemove", "--sync", str(btn_box["x"]), str(btn_box["y"]), "sleep", "0.12", "click", "1"])

        if last_ws_url:
            ck_res = _cdp_ws_call_sync(last_ws_url, "Network.getAllCookies", {}, timeout_sec=3.5)
            cdp_cookies = ck_res.get("cookies") or []
            for c in cdp_cookies:
                if c.get("name") == "access_token" and c.get("value") and len(str(c["value"])) > 15:
                    access_token_found = str(c["value"])
            if not access_token_found:
                sc_res = _cdp_ws_call_sync(last_ws_url, "Page.captureScreenshot", {"format": "png"}, timeout_sec=4.0)
                if sc_res.get("data"):
                    err_png = base64.b64decode(sc_res["data"])
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    return access_token_found, cdp_cookies, err_png, last_stage


def convert_cdp_cookies_to_playwright(token_val: str | None, cdp_cookies: list[dict]) -> list[dict]:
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
    for c in cdp_cookies or []:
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
