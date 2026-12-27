"""Over-The-Air (OTA) auto-update engine backed by GitHub Releases.

Supports:
- Startup non-blocking background update check + on-demand check via API
- SemVer comparison against GitHub Releases (default: ``BINGERY111/shelfmark-cn``)
- Streaming download with live progress & transfer speed through Shelfmark's proxy session
- Windows PE header (``MZ``) and optional ``.sha256`` integrity verification
- Atomic self-replacement and automatic relaunch for standalone frozen ``Shelfmark.exe``
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

from shelfmark.config import env as app_env
from shelfmark.core.logger import setup_logger
from shelfmark.download import network

logger = setup_logger(__name__)

APP_VERSION = "1.0.0"
DEFAULT_OTA_REPO = "BINGERY111/shelfmark-cn"

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SEMVER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:[-._]?(alpha|beta|rc)\.?(\d*))?", re.IGNORECASE)
_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_MIN_EXE_BYTES = 5 * 1024 * 1024  # Single-file Shelfmark.exe is ~40 MB; reject tiny HTML error stubs

_STATE_LOCK = threading.Lock()
_BG_CHECK_STARTED = False


def parse_version_tuple(raw: str) -> tuple[int, int, int, int, int]:
    """Parse a SemVer string like ``v1.2.3`` or ``1.2.3-beta.1`` into a sortable tuple."""
    cleaned = (raw or "").strip().lstrip("vV")
    m = _SEMVER_RE.search(cleaned)
    if not m:
        return (0, 0, 0, 0, 0)
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    pre_tag = (m.group(4) or "").lower()
    pre_num = int(m.group(5) or 0) if m.group(5) else 0
    if not pre_tag:
        # Final release sorts ahead of pre-releases
        return (major, minor, patch, 3, 0)
    rank_map = {"alpha": 0, "beta": 1, "rc": 2}
    return (major, minor, patch, rank_map.get(pre_tag, 0), pre_num)


def is_newer_version(candidate: str, current: str = APP_VERSION) -> bool:
    """Return True if ``candidate`` is strictly newer than ``current``."""
    return parse_version_tuple(candidate) > parse_version_tuple(current)


def normalize_repo(raw: str | None) -> str:
    """Extract and validate ``owner/repo`` from either ``owner/repo`` or a GitHub URL."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_OTA_REPO
    text = re.sub(r"^https?://(?:www\.)?github\.com/", "", text, flags=re.IGNORECASE)
    text = text.rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    parts = [p for p in text.split("/") if p]
    if len(parts) >= 2:
        candidate = f"{parts[0]}/{parts[1]}"
        if _REPO_RE.match(candidate):
            return candidate
    return DEFAULT_OTA_REPO


def _ota_config_path() -> Path:
    return Path(app_env.CONFIG_DIR) / "ota.json"


def _ota_staging_dir() -> Path:
    staging = Path(app_env.TMP_DIR) / "ota_staging"
    staging.mkdir(parents=True, exist_ok=True)
    return staging


def load_ota_config() -> dict[str, Any]:
    """Load persisted OTA preferences with safe defaults."""
    default_repo = normalize_repo(os.environ.get("OTA_GITHUB_REPO") or DEFAULT_OTA_REPO)
    cfg: dict[str, Any] = {
        "repo": default_repo,
        "auto_check": True,
        "ignored_version": "",
    }
    path = _ota_config_path()
    if path.is_file():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                if isinstance(saved.get("repo"), str) and saved["repo"].strip():
                    cfg["repo"] = normalize_repo(saved["repo"])
                if isinstance(saved.get("auto_check"), bool):
                    cfg["auto_check"] = saved["auto_check"]
                if isinstance(saved.get("ignored_version"), str):
                    cfg["ignored_version"] = saved["ignored_version"].strip()
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def save_ota_config(updates: dict[str, Any]) -> dict[str, Any]:
    """Persist OTA preferences to ``CONFIG_DIR/ota.json``."""
    cfg = load_ota_config()
    if "repo" in updates and isinstance(updates["repo"], str):
        raw_repo = updates["repo"].strip()
        if raw_repo:
            normalized = normalize_repo(raw_repo)
            cfg["repo"] = normalized
        else:
            cfg["repo"] = DEFAULT_OTA_REPO
    if "auto_check" in updates and isinstance(updates["auto_check"], bool):
        cfg["auto_check"] = updates["auto_check"]
    if "ignored_version" in updates and isinstance(updates["ignored_version"], str):
        cfg["ignored_version"] = updates["ignored_version"].strip().lstrip("vV")

    path = _ota_config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to save OTA config to %s: %s", path, exc)

    with _STATE_LOCK:
        _STATE.repo = cfg["repo"]
        _STATE.auto_check = cfg["auto_check"]
        _STATE.ignored_version = cfg["ignored_version"]
    return cfg


def _is_frozen_windows_exe() -> bool:
    return bool(getattr(sys, "frozen", False) and sys.platform == "win32")


def _api_base_url() -> str:
    """Allow overriding GitHub API base URL in tests via ``OTA_API_BASE_URL``."""
    return (os.environ.get("OTA_API_BASE_URL") or "https://api.github.com").rstrip("/")


def _get_ota_session() -> requests.Session:
    """Return Shelfmark's public proxy-aware HTTP session (or local session in localhost tests)."""
    base = _api_base_url()
    if base.startswith(("http://127.0.0.1", "http://localhost")):
        sess = requests.Session()
        sess.trust_env = False
        return sess
    return network.get_public_session()


@dataclass
class OtaState:
    current_version: str = APP_VERSION
    repo: str = DEFAULT_OTA_REPO
    auto_check: bool = True
    ignored_version: str = ""
    install_mode: str = "exe" if _is_frozen_windows_exe() else "source"
    can_self_update: bool = _is_frozen_windows_exe()
    executable_path: str = str(Path(sys.executable).resolve()) if _is_frozen_windows_exe() else ""
    state: str = "idle"  # idle|checking|up_to_date|update_available|downloading|verifying|ready_to_restart|applying|error
    update_available: bool = False
    latest_version: str = ""
    tag_name: str = ""
    release_name: str = ""
    release_notes: str = ""
    published_at: str = ""
    html_url: str = ""
    asset_name: str = ""
    asset_size: int = 0
    download_url: str = ""
    sha256_url: str = ""
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    staged_path: str = ""
    verified_sha256: str = ""
    last_checked_at: float = 0.0
    message: str = ""
    error: str = ""


_STATE = OtaState()


def _sync_config_into_state() -> dict[str, Any]:
    cfg = load_ota_config()
    with _STATE_LOCK:
        _STATE.repo = cfg["repo"]
        _STATE.auto_check = cfg["auto_check"]
        _STATE.ignored_version = cfg["ignored_version"]
        _STATE.install_mode = "exe" if _is_frozen_windows_exe() else "source"
        _STATE.can_self_update = _is_frozen_windows_exe()
        _STATE.executable_path = (
            str(Path(sys.executable).resolve()) if _is_frozen_windows_exe() else ""
        )
    return cfg


def get_ota_status() -> dict[str, Any]:
    """Return a JSON-serializable snapshot of the OTA update manager state."""
    _sync_config_into_state()
    with _STATE_LOCK:
        return asdict(_STATE)


def _select_release_assets(assets: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """Pick the primary Windows ``Shelfmark.exe`` asset and optional ``.sha256`` URL."""
    exe_asset: dict[str, Any] | None = None
    sha_url = ""

    for asset in assets:
        name = str(asset.get("name") or "")
        low = name.lower()
        dl_url = str(asset.get("browser_download_url") or "")
        if not dl_url:
            continue
        if low == "shelfmark.exe":
            exe_asset = asset
        elif low.endswith(".exe") and "shelfmark" in low and exe_asset is None:
            exe_asset = asset
        elif low.endswith(".exe") and exe_asset is None:
            exe_asset = asset
        elif low in {"shelfmark.exe.sha256", "sha256sums.txt"} or low.endswith(".sha256"):
            sha_url = dl_url

    return exe_asset, sha_url


def check_for_updates(*, force: bool = False) -> dict[str, Any]:
    """Check GitHub Releases for a newer version of Shelfmark."""
    cfg = _sync_config_into_state()
    repo = cfg["repo"]

    with _STATE_LOCK:
        if _STATE.state in {"downloading", "verifying", "applying"}:
            return asdict(_STATE)
        if not force and _STATE.last_checked_at > 0 and (time.time() - _STATE.last_checked_at) < 300:
            return asdict(_STATE)
        _STATE.state = "checking"
        _STATE.error = ""
        _STATE.message = "正在检查 GitHub 最新版本..."

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Shelfmark-OTA/{APP_VERSION}",
    }
    url = f"{_api_base_url()}/repos/{repo}/releases/latest"

    try:
        resp = _get_ota_session().get(url, headers=headers, timeout=(6, 12))
        if resp.status_code == 404:
            # Repo exists without releases yet, or not published yet
            with _STATE_LOCK:
                _STATE.state = "up_to_date"
                _STATE.update_available = False
                _STATE.latest_version = APP_VERSION
                _STATE.last_checked_at = time.time()
                _STATE.error = ""
                _STATE.message = "当前已是最新版本（GitHub 暂未发布更新包）"
                return asdict(_STATE)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        logger.warning("OTA update check failed for %s: %s", repo, exc)
        with _STATE_LOCK:
            _STATE.state = "error"
            _STATE.last_checked_at = time.time()
            _STATE.error = f"检查更新失败，请确认网络或代理可用：{exc}"
            _STATE.message = "检查更新失败"
            return asdict(_STATE)
    except ValueError as exc:
        with _STATE_LOCK:
            _STATE.state = "error"
            _STATE.last_checked_at = time.time()
            _STATE.error = f"解析版本信息失败：{exc}"
            _STATE.message = "检查更新失败"
            return asdict(_STATE)

    tag_name = str(data.get("tag_name") or "").strip()
    latest_ver = tag_name.lstrip("vV") or str(data.get("name") or "").strip().lstrip("vV")
    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    exe_asset, sha_url = _select_release_assets(assets)
    newer = bool(latest_ver and is_newer_version(latest_ver, APP_VERSION))

    with _STATE_LOCK:
        _STATE.last_checked_at = time.time()
        _STATE.tag_name = tag_name
        _STATE.latest_version = latest_ver or APP_VERSION
        _STATE.release_name = str(data.get("name") or tag_name)
        _STATE.release_notes = str(data.get("body") or "").strip()
        _STATE.published_at = str(data.get("published_at") or "")
        _STATE.html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases")
        _STATE.asset_name = str(exe_asset.get("name") or "") if exe_asset else ""
        _STATE.asset_size = int(exe_asset.get("size") or 0) if exe_asset else 0
        _STATE.download_url = str(exe_asset.get("browser_download_url") or "") if exe_asset else ""
        _STATE.sha256_url = sha_url
        _STATE.update_available = newer
        _STATE.error = ""
        if newer:
            _STATE.state = "update_available"
            _STATE.message = f"发现新版本 v{_STATE.latest_version}"
        else:
            _STATE.state = "up_to_date"
            _STATE.message = f"当前已是最新版本 (v{APP_VERSION})"
        return asdict(_STATE)


def _fetch_expected_sha256(sha_url: str, asset_name: str) -> str | None:
    """Download optional ``.sha256`` checksum file and extract the expected 64-hex hash."""
    if not sha_url:
        return None
    try:
        resp = _get_ota_session().get(
            sha_url,
            headers={"User-Agent": f"Shelfmark-OTA/{APP_VERSION}"},
            timeout=(6, 15),
        )
        resp.raise_for_status()
        text = resp.text.strip()
        for line in text.splitlines():
            if asset_name and asset_name.lower() in line.lower():
                m = _SHA256_RE.search(line)
                if m:
                    return m.group(1).lower()
        m = _SHA256_RE.search(text)
        return m.group(1).lower() if m else None
    except requests.RequestException as exc:
        logger.warning("Failed to fetch OTA checksum %s: %s", sha_url, exc)
        return None


def _compute_file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(256 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _download_worker(
    download_url: str,
    sha256_url: str,
    version: str,
    asset_name: str,
    expected_size: int,
) -> None:
    staging_dir = _ota_staging_dir()
    safe_ver = re.sub(r"[^A-Za-z0-9._-]", "_", version or "latest")
    part_path = staging_dir / f"Shelfmark_{safe_ver}.exe.part"
    final_path = staging_dir / f"Shelfmark_{safe_ver}.exe"

    try:
        headers = {
            "User-Agent": f"Shelfmark-OTA/{APP_VERSION}",
            "Accept": "application/octet-stream",
        }
        with _get_ota_session().get(
            download_url,
            headers=headers,
            stream=True,
            timeout=(10, 60),
            allow_redirects=True,
        ) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length") or expected_size or 0)
            downloaded = 0
            t0 = time.monotonic()
            last_t = t0
            last_bytes = 0

            with _STATE_LOCK:
                _STATE.total_bytes = total
                _STATE.downloaded_bytes = 0
                _STATE.progress = 0.0
                _STATE.message = f"正在下载 v{version}..."

            with part_path.open("wb") as out:
                for chunk in resp.iter_content(chunk_size=128 * 1024):
                    if not chunk:
                        continue
                    out.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    dt = now - last_t
                    if dt >= 0.35 or (total > 0 and downloaded >= total):
                        speed = (downloaded - last_bytes) / max(dt, 0.05)
                        pct = (downloaded * 100.0 / total) if total > 0 else 0.0
                        with _STATE_LOCK:
                            _STATE.downloaded_bytes = downloaded
                            _STATE.total_bytes = total
                            _STATE.progress = round(min(99.5, pct), 1)
                            _STATE.speed_bps = speed
                            _STATE.message = f"正在下载 v{version} ({_STATE.progress:.0f}%)"
                        last_t = now
                        last_bytes = downloaded

        # Verification stage
        with _STATE_LOCK:
            _STATE.state = "verifying"
            _STATE.progress = 99.8
            _STATE.speed_bps = 0.0
            _STATE.message = "正在校验安装包完整性..."

        actual_size = part_path.stat().st_size
        min_bytes = int(os.environ.get("OTA_MIN_EXE_BYTES", str(_MIN_EXE_BYTES)))
        if actual_size < min_bytes:
            raise ValueError(f"下载文件异常过小（{actual_size} 字节），可能未完整下载")

        with part_path.open("rb") as fh:
            magic = fh.read(2)
        if magic != b"MZ":
            raise ValueError("下载的文件不是有效的 Windows 可执行程序 (EXE)")

        actual_sha = _compute_file_sha256(part_path)
        expected_sha = _fetch_expected_sha256(sha256_url, asset_name)
        if expected_sha and actual_sha != expected_sha:
            raise ValueError(
                f"SHA256 校验未通过（期望 {expected_sha[:12]}...，实际 {actual_sha[:12]}...）"
            )

        if final_path.exists():
            final_path.unlink()
        part_path.replace(final_path)

        with _STATE_LOCK:
            _STATE.state = "ready_to_restart"
            _STATE.progress = 100.0
            _STATE.downloaded_bytes = actual_size
            _STATE.total_bytes = actual_size
            _STATE.staged_path = str(final_path)
            _STATE.verified_sha256 = actual_sha
            _STATE.error = ""
            _STATE.message = f"v{version} 下载并校验完成，点击重启即可完成升级"
        logger.info("OTA update v%s staged and verified at %s", version, final_path)

    except Exception as exc:
        logger.warning("OTA download/verify failed: %s", exc)
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        with _STATE_LOCK:
            _STATE.state = "error"
            _STATE.speed_bps = 0.0
            _STATE.error = f"下载更新失败：{exc}"
            _STATE.message = "下载更新失败"


def start_ota_download() -> dict[str, Any]:
    """Start downloading the latest Windows EXE release in the background."""
    with _STATE_LOCK:
        if _STATE.state in {"downloading", "verifying", "applying"}:
            return asdict(_STATE)
        if _STATE.state == "ready_to_restart" and _STATE.staged_path and Path(_STATE.staged_path).is_file():
            return asdict(_STATE)
        download_url = _STATE.download_url
        sha256_url = _STATE.sha256_url
        latest_version = _STATE.latest_version
        asset_name = _STATE.asset_name
        asset_size = _STATE.asset_size

    if not download_url:
        # Refresh metadata once if caller didn't run check first
        refreshed = check_for_updates(force=True)
        download_url = str(refreshed.get("download_url") or "")
        sha256_url = str(refreshed.get("sha256_url") or "")
        latest_version = str(refreshed.get("latest_version") or "")
        asset_name = str(refreshed.get("asset_name") or "")
        asset_size = int(refreshed.get("asset_size") or 0)

    if not download_url:
        with _STATE_LOCK:
            _STATE.state = "error"
            _STATE.error = "当前 Release 中未找到可下载的 Shelfmark.exe 文件"
            _STATE.message = "未找到安装包"
            return asdict(_STATE)

    with _STATE_LOCK:
        _STATE.state = "downloading"
        _STATE.progress = 0.0
        _STATE.downloaded_bytes = 0
        _STATE.total_bytes = asset_size
        _STATE.speed_bps = 0.0
        _STATE.error = ""
        _STATE.message = f"正在连接 GitHub 下载 v{latest_version}..."

    thread = threading.Thread(
        target=_download_worker,
        args=(download_url, sha256_url, latest_version, asset_name, asset_size),
        name="shelfmark-ota-download",
        daemon=True,
    )
    thread.start()
    return get_ota_status()


def _build_windows_updater_script(
    *,
    pid: int,
    target_exe: Path,
    staged_exe: Path,
    launch_args: list[str],
) -> Path:
    """Create a self-deleting Windows PowerShell (.ps1) updater script that atomically swaps Shelfmark.exe.

    Written with UTF-8 BOM (``utf-8-sig``) so Windows PowerShell 5.1 handles Chinese folder paths
    and spaces natively without any cmd.exe quoting or line-length limits.
    """
    script_path = Path(tempfile.gettempdir()) / f"shelfmark_ota_apply_{pid}.ps1"
    backup_exe = target_exe.with_name(f"{target_exe.name}.bak")

    def _ps_quote(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    if launch_args:
        ps_args = "@(" + ", ".join(_ps_quote(a) for a in launch_args) + ")"
        start_cmd = f"Start-Process -FilePath $target -ArgumentList {ps_args} -WorkingDirectory (Split-Path -Parent $target)"
    else:
        start_cmd = "Start-Process -FilePath $target -WorkingDirectory (Split-Path -Parent $target)"

    ps_script = "\r\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            f"$pidToWait = {pid}",
            f"$target = {_ps_quote(str(target_exe))}",
            f"$staged = {_ps_quote(str(staged_exe))}",
            f"$backup = {_ps_quote(str(backup_exe))}",
            "for ($i = 0; $i -lt 60; $i++) {",
            "  if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) { break }",
            "  Start-Sleep -Milliseconds 500",
            "}",
            "Start-Sleep -Milliseconds 400",
            "$swapped = $false",
            "for ($r = 0; $r -lt 15; $r++) {",
            "  try {",
            "    if (Test-Path -LiteralPath $backup) { Remove-Item -Force -LiteralPath $backup -ErrorAction SilentlyContinue }",
            "    if (Test-Path -LiteralPath $target) { Move-Item -Force -LiteralPath $target -Destination $backup }",
            "    Move-Item -Force -LiteralPath $staged -Destination $target",
            "    $swapped = $true",
            "    break",
            "  } catch {",
            "    if ((-not (Test-Path -LiteralPath $target)) -and (Test-Path -LiteralPath $backup)) {",
            "      Move-Item -Force -LiteralPath $backup -Destination $target -ErrorAction SilentlyContinue",
            "    }",
            "    Start-Sleep -Milliseconds 500",
            "  }",
            "}",
            "if ($swapped) {",
            "  Remove-Item -Force -LiteralPath $backup -ErrorAction SilentlyContinue",
            f"  {start_cmd}",
            "} elseif (Test-Path -LiteralPath $target) {",
            f"  {start_cmd}",
            "}",
            "Remove-Item -Force -LiteralPath $MyInvocation.MyCommand.Path -ErrorAction SilentlyContinue",
            "",
        ]
    )
    script_path.write_text(ps_script, encoding="utf-8-sig")
    return script_path


def apply_ota_update() -> tuple[dict[str, Any], int]:
    """Apply a downloaded & verified OTA update.

    - In frozen ``Shelfmark.exe`` mode: spawns the atomic swap+relaunch helper and exits the process.
    - In source/dev mode: copies the verified EXE into ``<repo>/dist/Shelfmark.exe`` and opens its folder.
    """
    with _STATE_LOCK:
        staged_str = _STATE.staged_path
        version = _STATE.latest_version

    staged = Path(staged_str) if staged_str else None
    if not staged or not staged.is_file():
        return {"error": "尚未下载新版本安装包，请先点击下载更新"}, 400

    # Source / non-frozen mode: deliver the verified EXE cleanly to dist/Shelfmark.exe
    if not _is_frozen_windows_exe():
        target_dir = Path(__file__).resolve().parent.parent.parent / "dist"
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_exe = target_dir / f"Shelfmark_v{version}.exe"
        try:
            if dest_exe.exists():
                dest_exe.unlink()
            staged.replace(dest_exe)
            if sys.platform == "win32":
                subprocess.Popen(["explorer.exe", "/select,", str(dest_exe)])
        except OSError as exc:
            return {"error": f"保存新版程序失败：{exc}"}, 500

        with _STATE_LOCK:
            _STATE.state = "up_to_date"
            _STATE.staged_path = str(dest_exe)
            _STATE.message = f"新版程序已保存至 {dest_exe}（源码开发模式请直接双击运行新版 EXE）"
        return {
            "status": "saved",
            "mode": "source",
            "path": str(dest_exe),
            "message": f"新版已保存至 {dest_exe}，可关闭当前窗口并双击新版 Shelfmark.exe 启动",
        }, 200

    # Frozen single-file Windows EXE mode: atomic self-swap + auto-restart!
    target_exe = Path(sys.executable).resolve()
    try:
        # Quick writability check in the EXE's directory
        probe = target_exe.parent / f".shelfmark_ota_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return {
            "error": f"当前目录无写入权限（{target_exe.parent}），请将 Shelfmark.exe 移至非系统保护目录后重试：{exc}"
        }, 403

    script_path = _build_windows_updater_script(
        pid=os.getpid(),
        target_exe=target_exe,
        staged_exe=staged,
        launch_args=sys.argv[1:],
    )

    with _STATE_LOCK:
        _STATE.state = "applying"
        _STATE.message = f"正在替换为 v{version} 并自动重启..."

    creationflags = (
        subprocess.CREATE_NO_WINDOW
        | subprocess.DETACHED_PROCESS
        | subprocess.CREATE_NEW_PROCESS_GROUP
    )
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )

    def _delayed_exit() -> None:
        time.sleep(0.75)
        os._exit(0)

    threading.Thread(target=_delayed_exit, name="shelfmark-ota-exit", daemon=True).start()
    return {
        "status": "restarting",
        "mode": "exe",
        "version": version,
        "message": f"正在更新至 v{version} 并自动重启，请稍候...",
    }, 200


def start_background_update_check(delay_seconds: float = 4.0) -> None:
    """Kick off a single non-blocking OTA check shortly after server startup."""
    global _BG_CHECK_STARTED
    with _STATE_LOCK:
        if _BG_CHECK_STARTED:
            return
        _BG_CHECK_STARTED = True

    def _runner() -> None:
        time.sleep(max(0.5, delay_seconds))
        try:
            cfg = load_ota_config()
            if cfg.get("auto_check", True):
                check_for_updates(force=False)
        except Exception as exc:
            logger.debug("Startup OTA check skipped: %s", exc)

    threading.Thread(target=_runner, name="shelfmark-ota-startup-check", daemon=True).start()
