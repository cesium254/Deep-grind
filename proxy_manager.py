import os
import shutil
import socket
import subprocess
import tempfile
import time
import requests

from crypto_db import log

# Verified Netherlands 77.111.244.* Opera VPN gateways from working old_check_senkuro.py
OPERA_244_CANDIDATE_POOL = [
    "77.111.244.37",
    "77.111.244.209",
    "77.111.244.210",
    "77.111.244.22",
    "77.111.244.42",
    "77.111.244.29",
    "77.111.244.38",
    "77.111.244.28",
    "77.111.244.48",
    "77.111.244.51",
    "77.111.244.52",
    "77.111.244.53",
    "77.111.244.54",
    "77.111.244.72",
    "77.111.244.74",
    "77.111.244.76",
    "77.111.244.77",
    "77.111.244.78",
    "77.111.244.183",
    "77.111.244.185",
    "77.111.244.11",
    "77.111.244.12",
    "77.111.244.21",
    "77.111.244.27",
]


def _is_ipv4(ip_str: str) -> bool:
    parts = (ip_str or "").split(".")
    return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


class OperaProxyPool:
    """
    Starts isolated opera-proxy instances with unique IPs per account.
    Prioritizes Netherlands 77.111.244.* gateways and strictly blacklists 77.111.247.* (eu2),
    matching the verified strategy from old_check_senkuro.py.
    """

    def __init__(self, base_port: int = 18081):
        self.base_port = base_port
        self.procs: dict[str, subprocess.Popen] = {}
        self.proxies: dict[str, dict] = {}
        self.used_ips: set[str] = set()
        self.binary = "./opera-proxy" if os.path.exists("./opera-proxy") else (shutil.which("opera-proxy") or "./opera-proxy")
        self._supports_alexey_flags: bool | None = None

    def _check_alexey_flags(self) -> bool:
        if self._supports_alexey_flags is not None:
            return self._supports_alexey_flags
        try:
            res = subprocess.run([self.binary, "-h"], capture_output=True, text=True, timeout=5)
            out = (res.stdout or "") + (res.stderr or "")
            self._supports_alexey_flags = ("discover-csv" in out and "proxy-blacklist" in out)
        except Exception:
            self._supports_alexey_flags = False
        log(f"Opera proxy binary={self.binary} (alexey_flags={self._supports_alexey_flags})")
        return self._supports_alexey_flags

    def _port_open(self, port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except Exception:
            return False

    def _write_blacklist(self, acc_key: str, used_ips: set[str]) -> str:
        b_path = os.path.join(tempfile.gettempdir(), f"dg_bl_{acc_key}.txt")
        lines = ["eu2.sec-tunnel.com:443", "eu2.sec-tunnel.com"]
        for octet in range(256):
            lines.append(f"77.111.247.{octet}:443")
        for ip in sorted(used_ips):
            if _is_ipv4(ip):
                lines.append(f"{ip}:443")
                lines.append(ip)
        with open(b_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return b_path

    def _write_discover_csv(self, acc_key: str, candidate_ips: list[str]) -> str:
        csv_path = os.path.join(tempfile.gettempdir(), f"dg_disc_{acc_key}.csv")
        lines = ["country_code,country_name,host,ip_address,port"]
        for ip in candidate_ips:
            if _is_ipv4(ip) and ip.startswith("77.111.244."):
                lines.append(f"EU,Netherlands,eu0.sec-tunnel.com,{ip},443")
        with open(csv_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return csv_path

    def rotate_proxy(self, acc_key: str, slot_index: int) -> str | None:
        old = self.proxies.pop(acc_key, None)
        if old and old.get("ip"):
            self.used_ips.add(old["ip"])  # Prevent reusing the just-failed IP
        self._stop_one(acc_key)
        return self.ensure_proxy(acc_key, slot_index)

    def ensure_proxy(self, acc_key: str, slot_index: int) -> str | None:
        if acc_key in self.proxies:
            return self.proxies[acc_key]["url"]

        port = self.base_port + slot_index
        proxy_url = f"http://127.0.0.1:{port}"
        has_alexey = self._check_alexey_flags()
        local_excluded = set(self.used_ips)

        # Phase 1: Netherlands 77.111.244.* via Alexey71 -discover-csv (most reliable for Senkuro)
        if has_alexey:
            free_244 = [ip for ip in OPERA_244_CANDIDATE_POOL if ip not in local_excluded]
            if free_244:
                # Try pinned slice first, then remaining 244 pool
                pinned_idx = (slot_index - 1) % len(free_244)
                ordered = free_244[pinned_idx:] + free_244[:pinned_idx]
                for cand_batch in ([ordered[0]], ordered[:6]):
                    self._stop_one(acc_key)
                    b_path = self._write_blacklist(acc_key, local_excluded)
                    csv_path = self._write_discover_csv(acc_key, cand_batch)
                    cmd = [
                        self.binary,
                        "-bind-address", f"127.0.0.1:{port}",
                        "-country", "EU",
                        "-discover-csv", csv_path,
                        "-proxy-blacklist", b_path,
                        "-server-selection", "first",
                        "-bootstrap-dns", "https://1.1.1.1/dns-query,https://8.8.8.8/dns-query",
                    ]
                    if self._launch_and_wait(acc_key, cmd, port):
                        ip = self._verify_ip(proxy_url)
                        if ip and ip not in local_excluded and not ip.startswith("77.111.247."):
                            self.used_ips.add(ip)
                            self.proxies[acc_key] = {"url": proxy_url, "ip": ip, "country": "NL-244"}
                            log(f"[{acc_key}] Opera VPN ready (NL-244) on :{port} -> IP {ip}")
                            return proxy_url
                        elif ip:
                            local_excluded.add(ip)

        # Phase 2: Dynamic EU -> AM -> AS with 77.111.247.* strictly rejected
        regions = ["EU", "AM", "AS"]
        for region in regions:
            for sub_try, sel_mode in enumerate(("first", "random", "random"), start=1):
                self._stop_one(acc_key)
                if has_alexey:
                    b_path = self._write_blacklist(acc_key, local_excluded)
                    cmd = [
                        self.binary,
                        "-bind-address", f"127.0.0.1:{port}",
                        "-country", region,
                        "-discover-repeat", "8",
                        "-proxy-blacklist", b_path,
                        "-server-selection", sel_mode,
                        "-bootstrap-dns", "https://1.1.1.1/dns-query,https://8.8.8.8/dns-query",
                    ]
                else:
                    cmd = [
                        self.binary,
                        "-country", region,
                        "-bind-address", f"127.0.0.1:{port}",
                    ]
                if self._launch_and_wait(acc_key, cmd, port):
                    ip = self._verify_ip(proxy_url)
                    if ip and ip not in local_excluded and not ip.startswith("77.111.247."):
                        self.used_ips.add(ip)
                        self.proxies[acc_key] = {"url": proxy_url, "ip": ip, "country": region}
                        log(f"[{acc_key}] Opera VPN ready ({region} #{sub_try}) on :{port} -> IP {ip}")
                        return proxy_url
                    elif ip:
                        log(f"[{acc_key}] Rejected IP {ip} ({region} #{sub_try}, blacklisted or duplicate), rotating...", "WARN")
                        local_excluded.add(ip)

        log(f"[{acc_key}] Failed to acquire clean non-247 Opera VPN IP.", "ERROR")
        self._stop_one(acc_key)
        return None

    def _launch_and_wait(self, acc_key: str, cmd: list[str], port: int) -> bool:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.procs[acc_key] = proc
        except Exception as e:
            log(f"[{acc_key}] Failed to launch opera-proxy: {e}", "ERROR")
            return False
        for _ in range(25):
            if proc.poll() is not None:
                return False
            if self._port_open(port):
                return True
            time.sleep(0.2)
        return self._port_open(port)

    def _verify_ip(self, proxy_url: str) -> str | None:
        proxies = {"http": proxy_url, "https": proxy_url}
        for _ in range(4):
            try:
                r = requests.get("https://api.ipify.org?format=json", proxies=proxies, timeout=6)
                if r.status_code == 200:
                    return r.json().get("ip")
            except Exception:
                time.sleep(0.8)
        return None

    def _stop_one(self, acc_key: str):
        proc = self.procs.pop(acc_key, None)
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                proc.kill()

    def stop_all(self):
        for key in list(self.procs.keys()):
            self._stop_one(key)
        self.proxies.clear()
        self.used_ips.clear()
