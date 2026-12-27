import shutil
import subprocess
import time
import requests

from crypto_db import log


class OperaProxyPool:
    """Starts isolated opera-proxy instances (EU/AM/AS) with unique IPs per account."""

    def __init__(self, base_port: int = 18081):
        self.base_port = base_port
        self.procs: dict[str, subprocess.Popen] = {}
        self.proxies: dict[str, dict] = {}
        self.used_ips: set[str] = set()
        self.binary = shutil.which("opera-proxy") or "./opera-proxy"

    def rotate_proxy(self, acc_key: str, slot_index: int, prefer_countries: list[str] | None = None) -> str | None:
        self._stop_one(acc_key)
        self.proxies.pop(acc_key, None)
        return self.ensure_proxy(acc_key, slot_index, prefer_countries=prefer_countries)

    def ensure_proxy(self, acc_key: str, slot_index: int, prefer_countries: list[str] | None = None) -> str | None:
        if acc_key in self.proxies:
            return self.proxies[acc_key]["url"]

        port = self.base_port + slot_index
        countries = prefer_countries or ["AM", "EU", "AS", "EU"]

        for attempt in range(4):
            country = countries[attempt % len(countries)]
            self._stop_one(acc_key)
            cmd = [
                self.binary,
                "-country", country,
                "-bind-address", f"127.0.0.1:{port}",
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.procs[acc_key] = proc
            except Exception as e:
                log(f"[{acc_key}] Failed to launch opera-proxy: {e}", "ERROR")
                return None

            proxy_url = f"http://127.0.0.1:{port}"
            ip = self._verify_ip(proxy_url)
            if ip and ip not in self.used_ips:
                self.used_ips.add(ip)
                self.proxies[acc_key] = {"url": proxy_url, "ip": ip, "country": country}
                log(f"[{acc_key}] Opera VPN ready ({country}) on :{port} -> IP {ip}")
                return proxy_url
            elif ip:
                log(f"[{acc_key}] Duplicate IP {ip} on attempt {attempt+1}, rotating...", "WARN")
            else:
                log(f"[{acc_key}] Proxy :{port} did not respond on attempt {attempt+1}", "WARN")

        # Fallback: accept even if IP collided after 4 tries, as long as tunnel responds
        if acc_key in self.procs:
            proxy_url = f"http://127.0.0.1:{port}"
            ip = self._verify_ip(proxy_url)
            if ip:
                self.proxies[acc_key] = {"url": proxy_url, "ip": ip, "country": "EU"}
                log(f"[{acc_key}] Opera VPN fallback ready on :{port} -> IP {ip}", "WARN")
                return proxy_url
        return None

    def _verify_ip(self, proxy_url: str) -> str | None:
        proxies = {"http": proxy_url, "https": proxy_url}
        for _ in range(8):
            time.sleep(1.5)
            try:
                r = requests.get("https://api.ipify.org?format=json", proxies=proxies, timeout=8)
                if r.status_code == 200:
                    return r.json().get("ip")
            except Exception:
                continue
        return None

    def _stop_one(self, acc_key: str):
        proc = self.procs.pop(acc_key, None)
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()

    def stop_all(self):
        for key in list(self.procs.keys()):
            self._stop_one(key)
        self.proxies.clear()
        self.used_ips.clear()
