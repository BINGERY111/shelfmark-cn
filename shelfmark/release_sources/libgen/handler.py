"""Libgen download handler - fast concurrent mirror resolution without thrashing.

Selected by ``get_handler(task.source)`` for ``source == "libgen"``. Resolves
``ads.php?md5=`` -> ``get.php`` in ~1.5s via concurrent mirror racing (with 5-minute
caching), avoids repeatedly re-resolving sibling mirrors that all share the same
``booksdl.lc`` CDN, and only aborts a slow stream when a genuinely different source
family (such as high-seeder Magnet or IRC) is available to switch to.
"""

from typing import TYPE_CHECKING

from shelfmark.config.env import TMP_DIR
from shelfmark.core.config import config
from shelfmark.core.download_failover import (
    DEFAULT_HTTP_MIN_SPEED_BPS,
    ensure_switch_target,
    execute_next_fallback,
    get_active_root_task_id,
    has_fallback,
    is_inside_failover,
    mark_candidate_tried,
    reset_task_failover_state,
)
from shelfmark.core.logger import setup_logger
from shelfmark.core.models import build_filename, normalize_format, resolve_staged_path
from shelfmark.download import http as downloader
from shelfmark.release_sources import DownloadHandler, register_handler
from shelfmark.release_sources.libgen import scraper

if TYPE_CHECKING:
    from collections.abc import Callable
    from threading import Event

    from shelfmark.core.models import DownloadTask

logger = setup_logger(__name__)

# Files under this size are almost certainly an error/challenge page, not a book.
_MIN_VALID_FILE_SIZE = 10 * 1024


@register_handler("libgen")
class LibgenHandler(DownloadHandler):
    """Download handler for Libgen releases with fast concurrent resolve and smart failover."""

    def download(
        self,
        task: DownloadTask,
        cancel_flag: Event,
        progress_callback: Callable[[float], None],
        status_callback: Callable[[str, str | None], None],
    ) -> str | None:
        """Resolve the md5 concurrently and stream cleanly without slow-mirror thrashing."""
        from shelfmark.core import mirrors

        root_task_id = get_active_root_task_id(task)
        if not is_inside_failover():
            reset_task_failover_state(root_task_id)
        mark_candidate_tried(root_task_id, "libgen", task.task_id)

        try:
            if cancel_flag.is_set():
                status_callback("cancelled", "Cancelled")
                return None

            md5 = task.task_id.split(":", 1)[-1].lower()
            if config.get("FILE_ORGANIZATION", "rename") == "none":
                book_name = f"{md5}.{normalize_format(task.format) or 'bin'}"
            else:
                book_name = build_filename(task.title, task.author, task.year, task.format)
            book_path = resolve_staged_path(TMP_DIR, book_name)

            mirror_list = mirrors.get_libgen_mirrors()
            status_callback("resolving", "正在极速解析 LibGen 下载链接...")
            resolved = scraper.resolve_download_url_fast(md5, mirror_list)

            slow_reasons: list[str] = []
            slow_backup: tuple[str, str, str] | None = None

            if resolved is not None:
                base, ads_url, get_url = resolved
                host_label = base.split("//")[-1].rstrip("/")

                # Only enable slow-speed abort if a DIFFERENT source family (e.g. Magnet/IRC)
                # exists to switch to — never kill a working LibGen stream just to bounce onto
                # another LibGen mirror/MD5 on the exact same booksdl.lc CDN!
                has_other_source = has_fallback(root_task_id, exclude_source="libgen")
                if has_other_source:
                    min_speed = DEFAULT_HTTP_MIN_SPEED_BPS
                    can_abort_cb = None
                elif not is_inside_failover():
                    min_speed = DEFAULT_HTTP_MIN_SPEED_BPS
                    can_abort_cb = lambda: ensure_switch_target(task, exclude_source="libgen")
                else:
                    min_speed = 0.0
                    can_abort_cb = None

                data = downloader.download_url(
                    get_url,
                    task.size or "",
                    progress_callback,
                    cancel_flag,
                    None,
                    status_callback,
                    referer=ads_url,
                    source_label=host_label,
                    min_speed_bps=min_speed,
                    slow_reason_out=slow_reasons,
                    can_abort_callback=can_abort_cb,
                )
                if data and data.tell() >= _MIN_VALID_FILE_SIZE:
                    data.seek(0)
                    with book_path.open("wb") as file:
                        file.write(data.getbuffer())
                    return str(book_path)

                if slow_reasons:
                    slow_backup = (base, ads_url, get_url)
                elif not cancel_flag.is_set():
                    # Hard connection failure (not slowness): retry once with a fresh resolve on
                    # a different mirror before failing over.
                    alt_mirrors = [m for m in mirror_list if m != base]
                    alt_resolved = (
                        scraper.resolve_download_url_fast(md5, alt_mirrors, use_cache=False)
                        if alt_mirrors
                        else None
                    )
                    if alt_resolved is not None and not cancel_flag.is_set():
                        alt_base, alt_ads, alt_get = alt_resolved
                        alt_label = alt_base.split("//")[-1].rstrip("/")
                        data = downloader.download_url(
                            alt_get,
                            task.size or "",
                            progress_callback,
                            cancel_flag,
                            None,
                            status_callback,
                            referer=alt_ads,
                            source_label=alt_label,
                            min_speed_bps=0.0,
                        )
                        if data and data.tell() >= _MIN_VALID_FILE_SIZE:
                            data.seek(0)
                            with book_path.open("wb") as file:
                                file.write(data.getbuffer())
                            return str(book_path)

            if cancel_flag.is_set():
                status_callback("cancelled", "Cancelled")
                return None

            # If we aborted because of slowness, ONLY try a different source family (Magnet/IRC).
            # If LibGen failed outright (unreachable/404), any backup source/release is fair game.
            if not is_inside_failover():
                exclude_src = "libgen" if slow_reasons else None
                reason = slow_reasons[-1] if slow_reasons else "LibGen 连接失败"
                fallback_path = execute_next_fallback(
                    task,
                    cancel_flag,
                    progress_callback,
                    status_callback,
                    reason,
                    exclude_source=exclude_src,
                )
                if fallback_path:
                    return fallback_path

            # Guaranteed final completion: if LibGen was reachable (just slow) and no faster
            # alternative source succeeded, resume cleanly on the cached get.php link without abort.
            if slow_backup is not None and not cancel_flag.is_set() and not is_inside_failover():
                backup_base, backup_ads, backup_get = slow_backup
                backup_host = backup_base.split("//")[-1].rstrip("/")
                status_callback(
                    "resolving",
                    f"暂无更快外部源，使用 {backup_host} 稳定下载中...",
                )
                progress_callback(0.0)
                data = downloader.download_url(
                    backup_get,
                    task.size or "",
                    progress_callback,
                    cancel_flag,
                    None,
                    status_callback,
                    referer=backup_ads,
                    source_label=backup_host,
                    min_speed_bps=0.0,
                )
                if data and data.tell() >= _MIN_VALID_FILE_SIZE:
                    data.seek(0)
                    with book_path.open("wb") as file:
                        file.write(data.getbuffer())
                    return str(book_path)

            if not is_inside_failover() and not cancel_flag.is_set():
                status_callback("error", "LibGen 及备用源下载失败，可尝试复制磁力用本地软件下载")
            return None
        except Exception as exc:
            if cancel_flag.is_set():
                status_callback("cancelled", "Cancelled")
            elif not is_inside_failover():
                fallback_path = execute_next_fallback(
                    task,
                    cancel_flag,
                    progress_callback,
                    status_callback,
                    "LibGen 下载异常",
                )
                if fallback_path:
                    return fallback_path
                logger.exception("Error downloading from Libgen")
                status_callback("error", str(exc))
            return None

    def cancel(self, task_id: str) -> bool:
        """Cancellation is handled by the orchestrator via the cancel_flag."""
        return False
