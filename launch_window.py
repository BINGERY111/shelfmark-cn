"""Standalone Windows desktop window launcher for Shelfmark."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
CONFIG_DIR = DATA_DIR / "config"
LOG_ROOT = DATA_DIR / "logs"
TMP_DIR = DATA_DIR / "tmp"
DOWNLOAD_DIR = Path.home() / "Downloads" / "Shelfmark"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8084


def detect_windows_proxy() -> str | None:
    """Detect enabled Windows system HTTP proxy from HKCU registry."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if int(enabled) != 1:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            raw = str(server).strip()
            if not raw:
                return None
            if "=" in raw:
                parts = dict(
                    item.split("=", 1) for item in raw.split(";") if "=" in item
                )
                raw = parts.get("https") or parts.get("http") or ""
            raw = raw.strip()
            if not raw:
                return None
            if "://" not in raw:
                return f"http://{raw}"
            return raw
    except OSError:
        return None


def is_server_healthy(url: str) -> bool:
    """Return True when Shelfmark /api/health responds with HTTP 200."""
    try:
        req = urllib.request.Request(f"{url}/api/health")
        # Bypass system proxy for localhost loopback health checks
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def find_app_browser() -> tuple[str, str] | None:
    """Find Edge or Chrome executable for standalone --app window mode."""
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            ("Microsoft Edge", Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            ("Microsoft Edge", Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            ("Google Chrome", Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            ("Google Chrome", Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            ("Google Chrome", Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        ]
        for name, exe in candidates:
            if exe.is_file():
                return name, str(exe)
    return None


def sync_proxy_to_network_config(proxy_url: str | None) -> None:
    """Keep network.json aligned with detected Windows proxy when using default localhost proxy."""
    net_file = CONFIG_DIR / "plugins" / "network.json"
    if not net_file.exists() or not proxy_url:
        return
    try:
        data = json.loads(net_file.read_text(encoding="utf-8"))
        if data.get("PROXY_MODE") == "http" and not data.get("HTTP_PROXY"):
            data["HTTP_PROXY"] = proxy_url
            data["HTTPS_PROXY"] = proxy_url
            net_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except (OSError, json.JSONDecodeError):
        pass


def main() -> int:
    args = sys.argv[1:]
    keep_alive = "--keep-alive" in args
    no_window = "--no-window" in args

    port = DEFAULT_PORT
    if "--port" in args:
        idx = args.index("--port")
        if idx + 1 < len(args):
            port = int(args[idx + 1])

    url = f"http://{DEFAULT_HOST}:{port}"

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    proxy_url = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or detect_windows_proxy()
    )
    sync_proxy_to_network_config(proxy_url)

    backend_proc: subprocess.Popen[bytes] | None = None

    if not is_server_healthy(url):
        env = os.environ.copy()
        env.update(
            {
                "CONFIG_DIR": str(CONFIG_DIR),
                "LOG_ROOT": str(LOG_ROOT),
                "TMP_DIR": str(TMP_DIR),
                "INGEST_DIR": str(DOWNLOAD_DIR),
                "FLASK_HOST": DEFAULT_HOST,
                "FLASK_PORT": str(port),
                "ONBOARDING": "false",
                "PYTHONPATH": str(ROOT_DIR),
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        if proxy_url:
            env.setdefault("HTTP_PROXY", proxy_url)
            env.setdefault("HTTPS_PROXY", proxy_url)

        python_exe = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
        if not python_exe.is_file():
            python_exe = Path(sys.executable)

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NO_WINDOW

        print(f"正在启动 Shelfmark 后台服务 ({url})...", flush=True)
        backend_proc = subprocess.Popen(
            [str(python_exe), "-m", "shelfmark.main"],
            cwd=str(ROOT_DIR),
            env=env,
            creationflags=creationflags,
        )

        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            if backend_proc.poll() is not None:
                print(f"Shelfmark 后台启动失败，退出码: {backend_proc.returncode}", flush=True)
                return backend_proc.returncode or 1
            if is_server_healthy(url):
                break
            time.sleep(0.4)
        else:
            print("等待 Shelfmark 后台就绪超时", flush=True)
            backend_proc.terminate()
            return 1

    print(f"Shelfmark 窗口服务已就绪: {url}", flush=True)

    def stop_backend(*_args: object) -> None:
        if backend_proc is not None and backend_proc.poll() is None:
            backend_proc.terminate()
            try:
                backend_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                backend_proc.kill()

    signal.signal(signal.SIGINT, lambda *a: (stop_backend(), sys.exit(0)))
    signal.signal(signal.SIGTERM, lambda *a: (stop_backend(), sys.exit(0)))

    browser_proc: subprocess.Popen[bytes] | None = None
    if not no_window:
        runtime = find_app_browser()
        if runtime:
            name, exe = runtime
            local_app = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
            profile_dir = Path(local_app) / "shelfmark" / "window-profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            print(f"正在通过 {name} App 独立窗口打开 Shelfmark...", flush=True)
            browser_proc = subprocess.Popen(
                [
                    exe,
                    f"--app={url}",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=1320,860",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            os.startfile(url)  # type: ignore[attr-defined]

    if keep_alive:
        if backend_proc is not None:
            return backend_proc.wait()
        return 0

    if browser_proc is not None:
        started_at = time.monotonic()
        browser_proc.wait()
        if time.monotonic() - started_at > 3.0:
            stop_backend()
            return 0
        if backend_proc is not None:
            return backend_proc.wait()

    if backend_proc is not None:
        return backend_proc.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
