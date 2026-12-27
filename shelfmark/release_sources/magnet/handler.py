"""BitTorrent download handler powered by arvidn/libtorrent (qBittorrent core) with auto failover."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from shelfmark.config.env import TMP_DIR
from shelfmark.core.config import config
from shelfmark.core.download_failover import (
    DEFAULT_MAGNET_GRACE_SECONDS,
    DEFAULT_MAGNET_MIN_SPEED_BPS,
    DEFAULT_MAGNET_SUSTAIN_SECONDS,
    DEFAULT_MAGNET_ZERO_SPEED_SECONDS,
    FallbackCandidate,
    append_fallback_candidates,
    ensure_switch_target,
    execute_next_fallback,
    format_speed,
    format_transfer_status,
    get_active_root_task_id,
    has_fallback,
    is_inside_failover,
    mark_candidate_tried,
    reset_task_failover_state,
)
from shelfmark.core.logger import setup_logger
from shelfmark.core.models import build_filename, normalize_format, resolve_staged_path
from shelfmark.release_sources import DownloadHandler, register_handler
from shelfmark.release_sources.magnet import scraper
from shelfmark.release_sources.magnet.source import (
    resolve_aria2c_path,
    resolve_libtorrent_worker_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from threading import Event

    from shelfmark.core.models import DownloadTask

logger = setup_logger(__name__)

_TRANSFER_RE = re.compile(r"([0-9.]+[A-Za-z]+)/([0-9.]+[A-Za-z]+)\((\d+)%\)")
_PROGRESS_RE = re.compile(r"\((\d+)%\)")
_SPEED_RE = re.compile(r"DL:([0-9.]+[A-Za-z]+)")
_CONN_RE = re.compile(r"CN:(\d+)")
_ETA_RE = re.compile(r"ETA:([0-9a-zA-Z]+)")
_SIZE_UNIT_RE = re.compile(r"^([0-9.]+)\s*([A-Za-z]+)$")
_ETA_PART_RE = re.compile(r"(\d+)([dhms])", re.IGNORECASE)

_EBOOK_PRIORITY = {
    ".pdf": 100,
    ".epub": 95,
    ".azw3": 80,
    ".mobi": 75,
    ".djvu": 60,
    ".fb2": 50,
    ".cbz": 45,
    ".cbr": 40,
}

_ARCHIVE_EXTS = {".zip", ".rar"}


def _parse_aria2_bytes(text: str | None) -> float:
    """Convert aria2c byte strings like '481KiB', '1.7MiB', '0B' into bytes."""
    if not text:
        return 0.0
    match = _SIZE_UNIT_RE.match(text.strip())
    if not match:
        return 0.0
    num = float(match.group(1))
    unit = match.group(2).upper()
    multipliers = {
        "B": 1.0,
        "K": 1024.0,
        "KB": 1024.0,
        "KIB": 1024.0,
        "M": 1024.0**2,
        "MB": 1024.0**2,
        "MIB": 1024.0**2,
        "G": 1024.0**3,
        "GB": 1024.0**3,
        "GIB": 1024.0**3,
    }
    return num * multipliers.get(unit, 1.0)


def _parse_aria2_eta_seconds(text: str | None) -> float | None:
    """Convert aria2c ETA tokens like '12s' or '2m15s' into seconds."""
    if not text:
        return None
    total = 0.0
    found = False
    scales = {"d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0}
    for value_str, unit in _ETA_PART_RE.findall(text):
        found = True
        total += float(value_str) * scales.get(unit.lower(), 1.0)
    return total if found else None


def _resolve_proxy_host_port() -> tuple[str, int]:
    """Return configured local proxy (host, port) for libtorrent SOCKS5/HTTP acceleration."""
    proxy_url = ""
    proxy_mode = str(config.get("PROXY_MODE", "none") or "").strip().lower()
    if proxy_mode == "socks5":
        proxy_url = str(config.get("SOCKS5_PROXY", "") or "").strip()
    elif proxy_mode == "http":
        proxy_url = (
            str(config.get("HTTPS_PROXY", "") or "").strip()
            or str(config.get("HTTP_PROXY", "") or "").strip()
        )
    if not proxy_url:
        proxy_url = (
            os.environ.get("ALL_PROXY")
            or os.environ.get("HTTPS_PROXY")
            or os.environ.get("HTTP_PROXY")
            or ""
        ).strip()
    if not proxy_url:
        return "", 0
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    parsed = urlparse(proxy_url)
    host = parsed.hostname or ""
    port = parsed.port or 0
    return host, port


def register_libgen_fallback(info_hash: str, md5: str, fmt: str | None = None) -> None:
    """Compatibility helper registering a Libgen backup MD5 for a Magnet infohash."""
    key = info_hash.strip().upper()
    if not key or not md5:
        return
    fmt_tag = f" ({fmt.upper()})" if fmt else ""
    append_fallback_candidates(
        f"magnet:{key}",
        [
            FallbackCandidate(
                source="libgen",
                source_id=f"libgen:{md5.strip().lower()}",
                format=fmt,
                label=f"LibGen{fmt_tag}",
            )
        ],
    )


def _pick_primary_ebook_file(staging_dir: Path) -> Path | None:
    """Find the best ebook file inside a downloaded torrent directory (ignoring junk/images)."""
    files = [
        p
        for p in staging_dir.rglob("*")
        if p.is_file()
        and not p.name.endswith(".aria2")
        and not p.name.endswith(".torrent")
        and not p.name.endswith(".parts")
        and p.name != "trackers.txt"
    ]
    if not files:
        return None

    ebooks = [p for p in files if p.suffix.lower() in _EBOOK_PRIORITY]
    if ebooks:
        ebooks.sort(
            key=lambda p: (_EBOOK_PRIORITY.get(p.suffix.lower(), 0), p.stat().st_size),
            reverse=True,
        )
        return ebooks[0]

    zips = sorted(
        [p for p in files if p.suffix.lower() == ".zip"],
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    for zpath in zips:
        try:
            with zipfile.ZipFile(zpath) as zf:
                candidates = [
                    info
                    for info in zf.infolist()
                    if not info.is_dir() and Path(info.filename).suffix.lower() in _EBOOK_PRIORITY
                ]
                if candidates:
                    candidates.sort(
                        key=lambda i: (
                            _EBOOK_PRIORITY.get(Path(i.filename).suffix.lower(), 0),
                            i.file_size,
                        ),
                        reverse=True,
                    )
                    chosen = candidates[0]
                    out_path = staging_dir / Path(chosen.filename).name
                    with zf.open(chosen) as src, out_path.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    return out_path
        except (zipfile.BadZipFile, OSError):
            continue

    archives = sorted(
        [p for p in files if p.suffix.lower() in _ARCHIVE_EXTS],
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if archives:
        return archives[0]

    return None


@register_handler("magnet")
class MagnetHandler(DownloadHandler):
    """Download BitTorrent releases via arvidn/libtorrent (qBittorrent core), falling back cleanly."""

    def _run_libtorrent(
        self,
        worker_exe: str,
        bt_root: Path,
        magnet_url: str,
        torrent_file: Path | None,
        trackers: list[str],
        task: DownloadTask,
        root_task_id: str,
        cancel_flag: Event,
        progress_callback: Callable[[float], None],
        status_callback: Callable[[str, str | None], None],
    ) -> tuple[Path | None, str]:
        """Run standalone arvidn/libtorrent worker and return ``(completed_file, fail_reason)``."""
        trackers_path = bt_root / "trackers.txt"
        trackers_path.write_text("\n".join(trackers), encoding="utf-8")
        out_dir = bt_root / "d"
        out_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            worker_exe,
            "--output-dir",
            str(out_dir),
            "--trackers-file",
            str(trackers_path),
            "--metadata-timeout",
            "25",
        ]
        if torrent_file and torrent_file.is_file():
            cmd.extend(["--torrent-file", str(torrent_file)])
        if magnet_url:
            cmd.extend(["--magnet", magnet_url])

        proxy_host, proxy_port = _resolve_proxy_host_port()
        if proxy_host and proxy_port > 0:
            cmd.extend(["--proxy-host", proxy_host, "--proxy-port", str(proxy_port)])

        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )

        def _stop_worker() -> None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.write("cancel\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()

        start_time = time.monotonic()
        last_emit_time = 0.0
        last_pct = 0.0
        zero_since: float | None = None
        slow_since: float | None = None
        can_switch_cached: bool | None = None
        aborted_reason = ""
        worker_error = ""
        completed_file: Path | None = None

        def _can_switch_source() -> bool:
            nonlocal can_switch_cached
            if has_fallback(root_task_id):
                return True
            if can_switch_cached is None:
                can_switch_cached = (not is_inside_failover()) and ensure_switch_target(task)
            return bool(can_switch_cached)

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if cancel_flag.is_set():
                    _stop_worker()
                    return None, "cancelled"

                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue

                etype = evt.get("event")
                if etype == "started":
                    pmode = evt.get("proxy_mode", "direct")
                    logger.info(
                        "libtorrent %s started for %s (proxy_mode=%s)",
                        evt.get("libtorrent", ""),
                        task.task_id,
                        pmode,
                    )
                    status_callback("downloading", "Torrent 正在连接 DHT/Tracker 节点...")
                    continue

                if etype == "metadata":
                    status_callback("downloading", "Torrent 已解析种子元数据，正在拉取数据...")
                    continue

                if etype == "error":
                    worker_error = str(evt.get("message") or "Torrent 下载失败")
                    break

                if etype == "complete":
                    raw_fp = str(evt.get("file_path") or "").strip()
                    if raw_fp:
                        p = Path(raw_fp)
                        if p.is_file():
                            completed_file = p
                    break

                if etype != "progress":
                    continue

                now = time.monotonic()
                pct = float(evt.get("progress") or 0.0)
                done_bytes = float(evt.get("done_bytes") or 0.0)
                total_bytes = float(evt.get("total_bytes") or 0.0)
                speed_bps = float(evt.get("speed_bps") or 0.0)
                peers = int(evt.get("peers") or 0)
                seeds = int(evt.get("seeds") or 0)
                has_meta = bool(evt.get("has_metadata"))

                if pct >= last_pct:
                    last_pct = pct
                    progress_callback(min(99.5, pct))

                if (now - last_emit_time) >= 0.85 or (last_emit_time == 0.0 and speed_bps > 0):
                    last_emit_time = now
                    node_tag = f"{peers}节点" if peers > 0 else (f"{seeds}做种" if seeds > 0 else "")
                    if speed_bps > 0:
                        msg = format_transfer_status(
                            "Torrent",
                            done_bytes,
                            total_bytes,
                            speed_bps,
                            extra=node_tag,
                        )
                        status_callback("downloading", msg)
                    elif has_meta and node_tag:
                        status_callback("downloading", f"Torrent 握手传输中 · {node_tag}")
                    elif has_meta:
                        status_callback("downloading", "Torrent 正在搜索做种节点...")
                    else:
                        status_callback("downloading", "Torrent 正在解析种子元数据...")

                # Watchdog: if swarm has 0 B/s or crawls while a backup exists, fail over cleanly
                elapsed = now - start_time
                if elapsed >= DEFAULT_MAGNET_GRACE_SECONDS and last_pct < 75.0:
                    if speed_bps <= 0:
                        slow_since = None
                        if zero_since is None:
                            zero_since = now
                        elif (now - zero_since) >= DEFAULT_MAGNET_ZERO_SPEED_SECONDS:
                            if _can_switch_source():
                                aborted_reason = "Torrent 暂无活跃节点"
                                logger.info(
                                    "libtorrent %s stalled at 0 B/s for %.0fs -> switching source",
                                    task.task_id,
                                    now - zero_since,
                                )
                                _stop_worker()
                                break
                            zero_since = now
                    elif speed_bps < DEFAULT_MAGNET_MIN_SPEED_BPS:
                        remaining = max(0.0, total_bytes - done_bytes) if total_bytes > 0 else 10**9
                        if (remaining / speed_bps) > 25.0:
                            zero_since = None
                            if slow_since is None:
                                slow_since = now
                            elif (now - slow_since) >= DEFAULT_MAGNET_SUSTAIN_SECONDS:
                                if _can_switch_source():
                                    aborted_reason = f"Torrent 过慢 ({format_speed(speed_bps)})"
                                    logger.info(
                                        "libtorrent %s slow (%s) -> switching source",
                                        task.task_id,
                                        format_speed(speed_bps),
                                    )
                                    _stop_worker()
                                    break
                                slow_since = now
                    else:
                        zero_since = None
                        slow_since = None

            try:
                exit_code = proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                exit_code = -1

            if cancel_flag.is_set():
                return None, "cancelled"
            if aborted_reason:
                return None, aborted_reason
            if exit_code != 0 and completed_file is None:
                return None, worker_error or f"Torrent 引擎退出 ({exit_code})"

            if completed_file and completed_file.is_file():
                # Unpack ZIP if the single selected file is a zip archive containing an ebook
                if completed_file.suffix.lower() == ".zip":
                    extracted = _pick_primary_ebook_file(out_dir)
                    if extracted and extracted.is_file():
                        return extracted, ""
                return completed_file, ""

            primary = _pick_primary_ebook_file(out_dir)
            if primary and primary.is_file():
                return primary, ""
            return None, "种子中未找到有效电子书文件"
        finally:
            if proc.poll() is None:
                _stop_worker()

    def _run_aria2_legacy(
        self,
        aria2c: str,
        bt_root: Path,
        source_arg: str,
        trackers: list[str],
        task: DownloadTask,
        root_task_id: str,
        cancel_flag: Event,
        progress_callback: Callable[[float], None],
        status_callback: Callable[[str, str | None], None],
    ) -> tuple[Path | None, str]:
        """Legacy aria2c fallback used only if bundled lt_worker.exe is absent."""
        cmd = [
            aria2c,
            f"--dir={bt_root}",
            "--seed-time=0",
            "--bt-stop-timeout=25",
            "--bt-max-peers=80",
            f"--bt-tracker={','.join(trackers)}",
            "--enable-dht=true",
            "--enable-peer-exchange=true",
            "--bt-enable-lpd=true",
            "--file-allocation=none",
            "--follow-torrent=mem",
            "--summary-interval=1",
            "--console-log-level=warn",
            source_arg,
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        try:
            assert proc.stdout is not None
            last_pct = 0.0
            last_emit_time = 0.0
            for raw_line in proc.stdout:
                if cancel_flag.is_set():
                    proc.terminate()
                    return None, "cancelled"
                line = raw_line.strip()
                if not line:
                    continue
                transfer_match = _TRANSFER_RE.search(line)
                pct_match = _PROGRESS_RE.search(line)
                speed_match = _SPEED_RE.search(line)
                conn_match = _CONN_RE.search(line)
                if not (transfer_match or pct_match or speed_match):
                    continue
                now = time.monotonic()
                pct = float(transfer_match.group(3)) if transfer_match else (float(pct_match.group(1)) if pct_match else last_pct)
                if pct >= last_pct:
                    last_pct = pct
                    progress_callback(min(99.5, pct))
                speed_bps = _parse_aria2_bytes(speed_match.group(1)) if speed_match else 0.0
                conns = conn_match.group(1) if conn_match else ""
                if (now - last_emit_time) >= 0.85 and speed_bps > 0:
                    last_emit_time = now
                    dl_b = _parse_aria2_bytes(transfer_match.group(1)) if transfer_match else 0.0
                    tot_b = _parse_aria2_bytes(transfer_match.group(2)) if transfer_match else 0.0
                    status_callback(
                        "downloading",
                        format_transfer_status("Torrent", dl_b, tot_b, speed_bps, extra=f"{conns}节点" if conns else ""),
                    )
            rc = proc.wait(timeout=10)
            if cancel_flag.is_set():
                return None, "cancelled"
            if rc != 0:
                return None, "Torrent 连接超时"
            primary = _pick_primary_ebook_file(bt_root)
            return (primary, "") if (primary and primary.is_file()) else (None, "种子中未找到有效电子书文件")
        finally:
            if proc.poll() is None:
                proc.terminate()

    def download(
        self,
        task: DownloadTask,
        cancel_flag: Event,
        progress_callback: Callable[[float], None],
        status_callback: Callable[[str, str | None], None],
    ) -> str | None:
        root_task_id = get_active_root_task_id(task)
        if not is_inside_failover():
            reset_task_failover_state(root_task_id)
        mark_candidate_tried(root_task_id, "magnet", task.task_id)

        info_hash = task.task_id.split(":", 1)[-1].strip().upper()
        lt_worker = resolve_libtorrent_worker_path()
        aria2c = None if lt_worker else resolve_aria2c_path()
        if not lt_worker and not aria2c:
            fallback = execute_next_fallback(
                task, cancel_flag, progress_callback, status_callback, "未检测到 Torrent 下载引擎"
            )
            if fallback:
                return fallback
            if not is_inside_failover():
                status_callback("error", "未找到 Torrent 下载引擎")
            return None

        source_url = getattr(task, "source_url", None) or getattr(task, "magnet_url", None) or ""
        magnet_url = (
            source_url
            if isinstance(source_url, str) and source_url.startswith("magnet:?")
            else scraper.build_magnet_uri(info_hash, task.title or info_hash)
        )

        # Short temp staging path avoids Windows 260-char MAX_PATH errors inside nested torrent folders.
        bt_root = Path(tempfile.gettempdir()) / "sm_bt" / uuid.uuid4().hex[:8]
        bt_root.mkdir(parents=True, exist_ok=True)

        try:
            if cancel_flag.is_set():
                status_callback("cancelled", "Cancelled")
                return None

            status_callback("resolving", "正在通过 libtorrent 启动 Torrent 引擎...")

            # Fetch cached .torrent metadata first (skips BEP-9 metadata wait -> instant peer start).
            torrent_file: Path | None = None
            torrent_bytes = scraper.fetch_cached_torrent_bytes(info_hash)
            if torrent_bytes:
                torrent_file = bt_root / f"{info_hash[:12]}.torrent"
                torrent_file.write_bytes(torrent_bytes)

            trackers = scraper.get_best_trackers()

            if lt_worker:
                primary, fail_reason = self._run_libtorrent(
                    lt_worker,
                    bt_root,
                    magnet_url,
                    torrent_file,
                    trackers,
                    task,
                    root_task_id,
                    cancel_flag,
                    progress_callback,
                    status_callback,
                )
            else:
                assert aria2c is not None
                primary, fail_reason = self._run_aria2_legacy(
                    aria2c,
                    bt_root,
                    str(torrent_file) if torrent_file else magnet_url,
                    trackers,
                    task,
                    root_task_id,
                    cancel_flag,
                    progress_callback,
                    status_callback,
                )

            if cancel_flag.is_set() or fail_reason == "cancelled":
                status_callback("cancelled", "Cancelled")
                return None

            if not primary or not primary.is_file():
                fallback = execute_next_fallback(
                    task,
                    cancel_flag,
                    progress_callback,
                    status_callback,
                    fail_reason or "Torrent 暂不可用",
                )
                if fallback:
                    return fallback
                if not is_inside_failover():
                    status_callback("error", fail_reason or "Torrent 下载失败（当前无活跃做种节点）")
                return None

            detected_ext = primary.suffix.lstrip(".").lower()
            if detected_ext:
                task.format = detected_ext

            if config.get("FILE_ORGANIZATION", "rename") == "none":
                staged_name = primary.name
            else:
                staged_name = build_filename(
                    task.title, task.author, task.year, normalize_format(task.format) or detected_ext
                )

            TMP_DIR.mkdir(parents=True, exist_ok=True)
            staged_path = resolve_staged_path(TMP_DIR, staged_name)
            shutil.move(str(primary), str(staged_path))
            progress_callback(100.0)
            return str(staged_path)

        except Exception as exc:
            if cancel_flag.is_set():
                status_callback("cancelled", "Cancelled")
                return None
            fallback = execute_next_fallback(
                task, cancel_flag, progress_callback, status_callback, "Torrent 下载异常"
            )
            if fallback:
                return fallback
            if not is_inside_failover():
                logger.exception("Torrent download failed")
                status_callback("error", f"Torrent 下载失败: {exc}")
            return None
        finally:
            shutil.rmtree(bt_root, ignore_errors=True)

    def cancel(self, task_id: str) -> bool:
        """Cancellation is handled via cancel_flag signaling the worker."""
        return False
