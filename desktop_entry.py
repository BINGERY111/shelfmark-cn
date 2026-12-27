"""Single-EXE Windows desktop entrypoint for Shelfmark (embedded server + standalone app window)."""

from __future__ import annotations

import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8084


def _get_app_data_root() -> Path:
    """Return per-user writable data directory (%LOCALAPPDATA%\\Shelfmark)."""
    override = os.environ.get("SHELFMARK_DATA_DIR", "").strip()
    if override:
        return Path(override)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "Shelfmark"
    return Path.home() / ".shelfmark"


def _detect_windows_proxy() -> str | None:
    """Detect enabled Windows system HTTP/SOCKS proxy from HKCU registry."""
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
                parts = dict(item.split("=", 1) for item in raw.split(";") if "=" in item)
                raw = parts.get("https") or parts.get("http") or parts.get("socks") or ""
            raw = raw.strip()
            if not raw:
                return None
            if "://" not in raw:
                return f"http://{raw}"
            return raw
    except OSError:
        return None


def _write_json_if_missing(path: Path, data: dict) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _seed_portable_defaults(config_dir: Path, download_dir: Path, proxy_url: str | None) -> None:
    """Initialize zero-config defaults for a fresh user machine and sync Windows proxy."""
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)

    _write_json_if_missing(
        config_dir / "ota.json",
        {
            "repo": "BINGERY111/shelfmark-cn",
            "auto_check": True,
            "ignored_version": "",
        },
    )

    _write_json_if_missing(
        config_dir / "settings.json",
        {
            "SEARCH_PAGE_TITLE": "Shelfmark",
            "LIBRARY_CHECK_CALIBRE_ENABLED": False,
            "LIBRARY_CHECK_AUDIOBOOKSHELF_ENABLED": False,
            "SUPPORTED_FORMATS": [
                "pdf",
                "epub",
                "mobi",
                "azw3",
                "fb2",
                "djvu",
                "cbz",
                "cbr",
            ],
            "SUPPORTED_AUDIOBOOK_FORMATS": [
                "m4b",
                "mp3",
                "m4a",
                "mp4",
                "flac",
                "ogg",
                "opus",
                "wav",
                "zip",
                "rar",
            ],
        },
    )

    _write_json_if_missing(
        plugins_dir / "search_mode.json",
        {
            "SEARCH_MODE": "universal",
            "BOOK_LANGUAGE": [],
            "DEFAULT_CONTENT_TYPE": "ebook",
            "METADATA_PROVIDER": "openlibrary",
            "DEFAULT_RELEASE_SOURCE": "magnet",
            "SEARCH_ALL_RELEASE_SOURCES": False,
            "SHOW_RELEASE_SOURCE_LINKS": True,
        },
    )

    _write_json_if_missing(
        plugins_dir / "openlibrary.json",
        {
            "OPENLIBRARY_ENABLED": True,
            "OPENLIBRARY_DEFAULT_SORT": "relevance",
        },
    )

    _write_json_if_missing(
        plugins_dir / "libgen_config.json",
        {
            "LIBGEN_SEARCH_ENABLED": True,
            "LIBGEN_SEARCH_MAX_RESULTS": 25,
        },
    )

    _write_json_if_missing(
        plugins_dir / "mirrors.json",
        {
            "AA_BASE_URL": "auto",
            "AA_MIRROR_URLS": [],
            "LIBGEN_MIRROR_URLS": [
                "https://libgen.vg",
                "https://libgen.la",
                "https://libgen.gl",
                "https://libgen.li",
                "https://libgen.bz",
            ],
            "ZLIB_MIRROR_URLS": [],
            "WELIB_MIRROR_URLS": [],
            "OCEANOFPDF_MIRROR_URLS": [],
        },
    )

    _write_json_if_missing(
        plugins_dir / "irc.json",
        {
            "IRC_SERVER": "irc.irchighway.net",
            "IRC_PORT": 6697,
            "IRC_USE_TLS": True,
            "IRC_CHANNEL": "ebooks",
            "IRC_NICK": f"shelfmark_win{random.randint(1000, 9999)}",
            "IRC_SEARCH_BOT": "search",
            "IRC_JOIN_DELAY": 8,
            "IRC_CACHE_TTL": "2592000",
        },
    )

    _write_json_if_missing(
        plugins_dir / "downloads.json",
        {
            "BOOKS_OUTPUT_MODE": "folder",
            "DESTINATION": str(download_dir),
            "FILE_ORGANIZATION": "rename",
            "NAMING_WORD_SEPARATOR": "",
            "TEMPLATE_RENAME": "{Author} - {Title} ({Year})",
            "TEMPLATE_ORGANIZE": "{Author}/{Title} ({Year})",
            "AUTO_OPEN_DOWNLOADS_SIDEBAR": True,
            "MAX_CONCURRENT_DOWNLOADS": 3,
            "STATUS_TIMEOUT": 3600,
        },
    )

    # Dynamically sync Windows system proxy on every launch unless user explicitly configured custom proxy.
    net_file = plugins_dir / "network.json"
    if not net_file.exists():
        net_cfg = {
            "CERTIFICATE_VALIDATION": "enabled",
            "CUSTOM_DNS": "system",
            "USE_DOH": False,
            "PROXY_MODE": "http" if proxy_url else "none",
            "HTTP_PROXY": proxy_url or "",
            "HTTPS_PROXY": proxy_url or "",
            "_AUTO_SYSTEM_PROXY": True,
        }
        net_file.write_text(json.dumps(net_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        try:
            existing = json.loads(net_file.read_text(encoding="utf-8"))
            if existing.get("_AUTO_SYSTEM_PROXY", False):
                existing["PROXY_MODE"] = "http" if proxy_url else "none"
                existing["HTTP_PROXY"] = proxy_url or ""
                existing["HTTPS_PROXY"] = proxy_url or ""
                net_file.write_text(
                    json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8"
                )
        except (OSError, json.JSONDecodeError):
            pass


def _is_shelfmark_healthy(url: str) -> bool:
    try:
        req = urllib.request.Request(f"{url}/api/health")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=1.5) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _is_port_free(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, port))
            return True
    except OSError:
        return False


def _choose_port(preferred: int) -> tuple[int, bool]:
    """Return ``(port, already_running_shelfmark)``."""
    if _is_shelfmark_healthy(f"http://{DEFAULT_HOST}:{preferred}"):
        return preferred, True
    if _is_port_free(DEFAULT_HOST, preferred):
        return preferred, False
    for candidate in range(preferred + 1, preferred + 20):
        if _is_port_free(DEFAULT_HOST, candidate):
            return candidate, False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((DEFAULT_HOST, 0))
        return int(sock.getsockname()[1]), False


def _find_app_browser() -> tuple[str, str] | None:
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


def _open_app_window(url: str, app_root: Path) -> subprocess.Popen[bytes] | None:
    runtime = _find_app_browser()
    if runtime:
        _name, exe = runtime
        profile_dir = app_root / "window-profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        return subprocess.Popen(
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
    if sys.platform == "win32":
        os.startfile(url)  # type: ignore[attr-defined]
    return None


def _show_error_box(title: str, message: str) -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    sys.stderr.write(f"{title}: {message}\n")


def main() -> int:
    args = sys.argv[1:]
    no_window = "--no-window" in args
    preferred_port = DEFAULT_PORT
    if "--port" in args:
        idx = args.index("--port")
        if idx + 1 < len(args):
            preferred_port = int(args[idx + 1])

    app_root = _get_app_data_root()
    config_dir = app_root / "config"
    log_root = app_root / "logs"
    tmp_dir = app_root / "tmp"
    download_dir = Path.home() / "Downloads" / "Shelfmark"

    config_dir.mkdir(parents=True, exist_ok=True)
    log_root.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    download_dir.mkdir(parents=True, exist_ok=True)

    # Check if an existing Shelfmark instance is already serving on the requested port
    port, already_running = _choose_port(preferred_port)
    url = f"http://{DEFAULT_HOST}:{port}"
    if already_running:
        if not no_window:
            _open_app_window(url, app_root)
        return 0

    proxy_url = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or _detect_windows_proxy()
    )
    _seed_portable_defaults(config_dir, download_dir, proxy_url)

    # Configure environment BEFORE importing shelfmark so all modules bind to portable paths
    os.environ["CONFIG_DIR"] = str(config_dir)
    os.environ["LOG_ROOT"] = str(log_root)
    os.environ["TMP_DIR"] = str(tmp_dir)
    os.environ["INGEST_DIR"] = str(download_dir)
    os.environ["FLASK_HOST"] = DEFAULT_HOST
    os.environ["FLASK_PORT"] = str(port)
    os.environ["ONBOARDING"] = "false"
    os.environ["PYTHONUNBUFFERED"] = "1"
    if proxy_url:
        os.environ.setdefault("HTTP_PROXY", proxy_url)
        os.environ.setdefault("HTTPS_PROXY", proxy_url)

    try:
        import certifi

        ca_bundle = certifi.where()
        if ca_bundle and Path(ca_bundle).is_file():
            os.environ.setdefault("SSL_CERT_FILE", ca_bundle)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", ca_bundle)
    except Exception:
        pass

    server_error: list[BaseException] = []

    try:
        from shelfmark import main as shelfmark_main

        def _serve() -> None:
            try:
                shelfmark_main.socketio.run(
                    shelfmark_main.app,
                    host=DEFAULT_HOST,
                    port=port,
                    debug=False,
                    use_reloader=False,
                    allow_unsafe_werkzeug=True,
                )
            except BaseException as exc:
                server_error.append(exc)

        server_thread = threading.Thread(target=_serve, name="shelfmark-server", daemon=True)
        server_thread.start()

        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            if server_error:
                raise server_error[0]
            if _is_shelfmark_healthy(url):
                break
            time.sleep(0.25)
        else:
            raise TimeoutError(f"Shelfmark 本地服务启动超时 ({url})")

        if no_window:
            while server_thread.is_alive():
                time.sleep(0.5)
            return 0

        browser_proc = _open_app_window(url, app_root)
        if browser_proc is not None:
            started_at = time.monotonic()
            browser_proc.wait()
            # If the dedicated Edge/Chrome app window stayed open > 2.5s and then closed,
            # exit cleanly so no background process lingers.
            if time.monotonic() - started_at > 2.5:
                os._exit(0)

        # Fallback: browser handed off to an existing process; keep serving until interrupted
        while server_thread.is_alive():
            time.sleep(1.0)
        return 0

    except Exception as exc:
        crash_log = log_root / "startup_error.log"
        crash_log.write_text(traceback.format_exc(), encoding="utf-8")
        _show_error_box(
            "Shelfmark 启动失败",
            f"启动时发生错误：{exc}\n\n详细日志已保存至：\n{crash_log}",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
