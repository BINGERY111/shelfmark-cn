"""Live download speed tracking, formatting, and multi-source automatic failover."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from shelfmark.core.logger import setup_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from threading import Event

    from shelfmark.core.models import DownloadTask
    from shelfmark.release_sources import Release

logger = setup_logger(__name__)

# Default thresholds for automatic slow-source switching (active only when an untried
# candidate from a DIFFERENT source family exists, so we never kill a working LibGen
# download only to loop back onto the same throttled booksdl.lc CDN).
DEFAULT_HTTP_MIN_SPEED_BPS = 15 * 1024.0  # 15 KB/s
DEFAULT_HTTP_GRACE_SECONDS = 12.0
DEFAULT_HTTP_SUSTAIN_SECONDS = 16.0

DEFAULT_MAGNET_MIN_SPEED_BPS = 25 * 1024.0  # 25 KB/s
DEFAULT_MAGNET_GRACE_SECONDS = 10.0
DEFAULT_MAGNET_SUSTAIN_SECONDS = 14.0
DEFAULT_MAGNET_ZERO_SPEED_SECONDS = 12.0

DEFAULT_IRC_MIN_SPEED_BPS = 20 * 1024.0  # 20 KB/s
DEFAULT_IRC_GRACE_SECONDS = 10.0
DEFAULT_IRC_SUSTAIN_SECONDS = 14.0

_SOURCE_LABELS: dict[str, str] = {
    "magnet": "磁力 (BT)",
    "libgen": "LibGen",
    "irc": "IRC",
    "direct_download": "直连源",
    "prowlarr": "Prowlarr",
    "jackett": "Jackett",
}


def format_speed(bps: float) -> str:
    """Format bytes/sec concisely for the Activity card badge."""
    if bps <= 0:
        return "0 B/s"
    if bps < 1024:
        return f"{int(bps)} B/s"
    kib = bps / 1024.0
    if kib < 100:
        return f"{kib:.1f} KB/s"
    if kib < 1024:
        return f"{kib:.0f} KB/s"
    mib = kib / 1024.0
    if mib < 10:
        return f"{mib:.2f} MB/s"
    return f"{mib:.1f} MB/s"


def format_bytes(num_bytes: float) -> str:
    """Format byte counts concisely (KB / MB / GB)."""
    if num_bytes <= 0:
        return "0 B"
    if num_bytes < 1024:
        return f"{int(num_bytes)} B"
    kib = num_bytes / 1024.0
    if kib < 1024:
        return f"{kib:.0f} KB"
    mib = kib / 1024.0
    if mib < 1024:
        return f"{mib:.1f} MB"
    gib = mib / 1024.0
    return f"{gib:.2f} GB"


def format_eta(seconds: float) -> str:
    """Format remaining seconds compactly."""
    if seconds <= 0:
        return "1s"
    sec = int(round(seconds))
    if sec < 60:
        return f"{max(1, sec)}s"
    if sec < 3600:
        mins, rem = divmod(sec, 60)
        return f"{mins}m{rem:02d}s"
    hours, rem = divmod(sec, 3600)
    mins = rem // 60
    return f"{hours}h{mins:02d}m"


def format_transfer_status(
    source_label: str,
    downloaded_bytes: float,
    total_bytes: float,
    speed_bps: float,
    *,
    extra: str = "",
) -> str:
    """Build a compact live speed status string with speed placed up front."""
    prefix = source_label.strip() or "下载"
    if speed_bps <= 0:
        if downloaded_bytes > 0 and total_bytes > 0:
            base = f"{prefix} 连接中 · {format_bytes(downloaded_bytes)}/{format_bytes(total_bytes)}"
        elif downloaded_bytes > 0:
            base = f"{prefix} 连接中 · {format_bytes(downloaded_bytes)}"
        else:
            base = f"{prefix} 连接中..."
        return f"{base} · {extra}" if extra else base

    parts = [f"{prefix} {format_speed(speed_bps)}"]
    if total_bytes > 0:
        parts.append(f"{format_bytes(downloaded_bytes)}/{format_bytes(total_bytes)}")
        remaining = max(0.0, total_bytes - downloaded_bytes)
        if remaining > 0 and not extra:
            eta_sec = remaining / speed_bps
            if eta_sec < 36000:
                parts.append(f"剩{format_eta(eta_sec)}")
    elif downloaded_bytes > 0:
        parts.append(format_bytes(downloaded_bytes))

    if extra:
        parts.append(extra)
    return " · ".join(parts)


class SpeedTracker:
    """Sliding-window throughput estimator and sustained slow-speed detector."""

    def __init__(self, *, window_seconds: float = 5.0, initial_bytes: int = 0) -> None:
        now = time.monotonic()
        self.start_time = now
        self.window_seconds = window_seconds
        self.samples: deque[tuple[float, int]] = deque([(now, initial_bytes)])
        self.last_emit_time = 0.0
        self.slow_since: float | None = None
        self.current_speed_bps = 0.0

    def update(self, cumulative_bytes: int, now: float | None = None) -> float:
        """Record current cumulative byte count and return smoothed bytes/sec."""
        t = time.monotonic() if now is None else now
        self.samples.append((t, cumulative_bytes))
        cutoff = t - self.window_seconds
        while len(self.samples) > 2 and self.samples[0][0] < cutoff:
            self.samples.popleft()

        oldest_t, oldest_b = self.samples[0]
        dt = t - oldest_t
        if dt >= 0.2:
            self.current_speed_bps = max(0.0, (cumulative_bytes - oldest_b) / dt)
        else:
            elapsed = t - self.start_time
            if elapsed >= 0.2:
                self.current_speed_bps = max(0.0, cumulative_bytes / elapsed)
        return self.current_speed_bps

    def should_emit(
        self,
        cumulative_bytes: int,
        *,
        interval: float = 0.85,
        now: float | None = None,
    ) -> bool:
        """Return True when enough time has elapsed to broadcast an updated speed badge."""
        t = time.monotonic() if now is None else now
        if self.last_emit_time <= 0:
            if (t - self.start_time) >= 0.35 or cumulative_bytes >= 16 * 1024:
                self.last_emit_time = t
                return True
            return False
        if (t - self.last_emit_time) >= interval:
            self.last_emit_time = t
            return True
        return False

    def check_slow(
        self,
        cumulative_bytes: int,
        total_bytes: float,
        speed_bps: float,
        *,
        min_speed_bps: float,
        grace_seconds: float = DEFAULT_HTTP_GRACE_SECONDS,
        sustain_seconds: float = DEFAULT_HTTP_SUSTAIN_SECONDS,
        max_progress_pct: float = 75.0,
        min_file_bytes: int = 512 * 1024,
        min_eta_seconds: float = 20.0,
        now: float | None = None,
    ) -> bool:
        """Return True when throughput has stayed below ``min_speed_bps`` long enough to switch."""
        if min_speed_bps <= 0:
            self.slow_since = None
            return False

        if total_bytes > 0:
            if total_bytes <= min_file_bytes:
                self.slow_since = None
                return False
            pct = (cumulative_bytes * 100.0) / total_bytes
            if pct >= max_progress_pct:
                self.slow_since = None
                return False
            remaining = max(0.0, total_bytes - cumulative_bytes)
            if speed_bps > 0 and (remaining / speed_bps) <= min_eta_seconds:
                self.slow_since = None
                return False

        t = time.monotonic() if now is None else now
        if (t - self.start_time) < grace_seconds:
            return False

        if speed_bps < min_speed_bps:
            if self.slow_since is None:
                self.slow_since = t
            return (t - self.slow_since) >= sustain_seconds

        self.slow_since = None
        return False


@dataclass(frozen=True)
class FallbackCandidate:
    """An alternate release candidate ready for automatic failover."""

    source: str
    source_id: str
    format: str | None = None
    size: str | None = None
    source_url: str | None = None
    indexer: str | None = None
    label: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.source.strip().lower(), self.source_id.strip())


_LOCK = threading.Lock()
_CHAINS: dict[str, list[FallbackCandidate]] = {}
_TRIED: dict[str, set[tuple[str, str]]] = {}
_DISCOVERED_FAST: set[str] = set()
_DISCOVERED_IRC: set[str] = set()
_THREAD_STATE = threading.local()

_MAX_TRACKED_TASKS = 256
_MAX_FAILOVER_ATTEMPTS = 2


def _prune_locked() -> None:
    if len(_CHAINS) > _MAX_TRACKED_TASKS:
        oldest_keys = list(_CHAINS.keys())[: len(_CHAINS) - _MAX_TRACKED_TASKS // 2]
        for key in oldest_keys:
            _CHAINS.pop(key, None)
            _TRIED.pop(key, None)
            _DISCOVERED_FAST.discard(key)
            _DISCOVERED_IRC.discard(key)


def _source_label(source: str, indexer: str | None = None) -> str:
    if indexer and indexer.strip():
        return indexer.strip()
    return _SOURCE_LABELS.get(source.strip().lower(), source)


def get_active_root_task_id(task: DownloadTask) -> str:
    """Return the original queue task_id even while executing inside a fallback candidate."""
    root = getattr(_THREAD_STATE, "root_task_id", None)
    return root if isinstance(root, str) and root else task.task_id


def is_inside_failover() -> bool:
    """Return True when the current thread is already running inside ``execute_next_fallback``."""
    return int(getattr(_THREAD_STATE, "depth", 0)) > 0


def reset_task_failover_state(root_task_id: str) -> None:
    """Clear tried/discovery markers when a task is re-queued fresh."""
    with _LOCK:
        _TRIED.pop(root_task_id, None)
        _DISCOVERED_FAST.discard(root_task_id)
        _DISCOVERED_IRC.discard(root_task_id)


def mark_candidate_tried(root_task_id: str, source: str, source_id: str) -> None:
    """Record a (source, source_id) pair as already attempted for this task."""
    key = (source.strip().lower(), source_id.strip())
    with _LOCK:
        _TRIED.setdefault(root_task_id, set()).add(key)


def register_fallback_chain(root_task_id: str, candidates: list[FallbackCandidate]) -> None:
    """Store an ordered list of backup candidates for a queued task."""
    if not root_task_id:
        return
    deduped: list[FallbackCandidate] = []
    seen: set[tuple[str, str]] = set()
    for cand in candidates:
        if not cand.source or not cand.source_id or cand.key in seen:
            continue
        seen.add(cand.key)
        deduped.append(cand)
    with _LOCK:
        _prune_locked()
        _CHAINS[root_task_id] = deduped
        _TRIED.pop(root_task_id, None)
        _DISCOVERED_FAST.discard(root_task_id)
        _DISCOVERED_IRC.discard(root_task_id)


def append_fallback_candidates(root_task_id: str, candidates: list[FallbackCandidate]) -> int:
    """Append additional untried backup candidates for a task; returns count added."""
    if not root_task_id or not candidates:
        return 0
    added = 0
    with _LOCK:
        _prune_locked()
        existing = _CHAINS.setdefault(root_task_id, [])
        tried = _TRIED.get(root_task_id, set())
        known = {c.key for c in existing} | tried
        for cand in candidates:
            if not cand.source or not cand.source_id or cand.key in known:
                continue
            existing.append(cand)
            known.add(cand.key)
            added += 1
    return added


def has_fallback(root_task_id: str, *, exclude_source: str | None = None) -> bool:
    """Return True if at least one untried fallback candidate remains for this task."""
    excluded = exclude_source.strip().lower() if exclude_source else None
    with _LOCK:
        chain = _CHAINS.get(root_task_id, [])
        tried = _TRIED.get(root_task_id, set())
        return any(
            c.key not in tried and (excluded is None or c.source.strip().lower() != excluded)
            for c in chain
        )


def _pop_next_candidate(
    root_task_id: str,
    *,
    exclude_source: str | None = None,
) -> FallbackCandidate | None:
    excluded = exclude_source.strip().lower() if exclude_source else None
    with _LOCK:
        chain = _CHAINS.get(root_task_id, [])
        tried = _TRIED.setdefault(root_task_id, set())
        for cand in chain:
            if cand.key in tried:
                continue
            if excluded is not None and cand.source.strip().lower() == excluded:
                continue
            tried.add(cand.key)
            return cand
        return None


def build_diverse_fallback_candidates(
    primary: Release,
    ranked: list[Release],
    *,
    max_candidates: int = 4,
) -> list[FallbackCandidate]:
    """Select diverse backup candidates prioritizing different sources before alternate releases."""
    primary_key = (primary.source.strip().lower(), primary.source_id.strip())
    other_source: list[Release] = []
    same_source: list[Release] = []

    for rel in ranked:
        key = (rel.source.strip().lower(), rel.source_id.strip())
        if key == primary_key:
            continue
        # Skip low-confidence / low-seeder torrents as automatic aria2c fallbacks
        # (they are still exposed in the UI for one-click copy / external magnet apps!).
        if rel.source == "magnet":
            seeders = int(rel.seeders or 0)
            if str(rel.indexer or "") == "BT/Solid" or seeders < 5:
                continue
        if rel.source != primary.source:
            other_source.append(rel)
        else:
            same_source.append(rel)

    selected: list[Release] = []
    # Interleave: up to 2 from different sources first, then up to 2 alternate releases from same source
    seen_sources: dict[str, int] = {}
    for rel in other_source:
        if len(selected) >= max_candidates:
            break
        if seen_sources.get(rel.source, 0) >= 2:
            continue
        selected.append(rel)
        seen_sources[rel.source] = seen_sources.get(rel.source, 0) + 1

    for rel in same_source:
        if len(selected) >= max_candidates:
            break
        selected.append(rel)

    candidates: list[FallbackCandidate] = []
    for rel in selected:
        fmt_tag = f" ({rel.format.upper()})" if rel.format else ""
        label = f"{_source_label(rel.source, rel.indexer)}{fmt_tag}"
        candidates.append(
            FallbackCandidate(
                source=rel.source,
                source_id=rel.source_id,
                format=rel.format,
                size=rel.size,
                source_url=rel.download_url,
                indexer=rel.indexer,
                label=label,
            )
        )
    return candidates


def discover_fallbacks_for_task(
    task: DownloadTask,
    *,
    allow_irc: bool = False,
) -> int:
    """Search enabled release sources on demand for backup candidates (at most once per tier)."""
    root_task_id = get_active_root_task_id(task)
    with _LOCK:
        if allow_irc:
            if root_task_id in _DISCOVERED_IRC:
                return 0
            _DISCOVERED_IRC.add(root_task_id)
            already_searched_fast = root_task_id in _DISCOVERED_FAST
            _DISCOVERED_FAST.add(root_task_id)
        else:
            if root_task_id in _DISCOVERED_FAST:
                return 0
            _DISCOVERED_FAST.add(root_task_id)
            already_searched_fast = False

    title = (task.title or "").strip()
    if not title:
        return 0

    try:
        from shelfmark.core.auto_download import find_best_adaptive_releases
        from shelfmark.metadata_providers import BookMetadata
        from shelfmark.release_sources import list_available_sources

        available = [
            src["name"]
            for src in list_available_sources()
            if src.get("enabled")
            and (task.content_type or "ebook") in (src.get("supported_content_types") or ["ebook"])
        ]
        if allow_irc and already_searched_fast:
            available = [name for name in available if name == "irc"]
        elif not allow_irc:
            available = [name for name in available if name != "irc"]
        if not available:
            return 0

        year_int: int | None = None
        if task.year:
            try:
                year_int = int(str(task.year)[:4])
            except ValueError:
                year_int = None

        book = BookMetadata(
            provider="failover",
            provider_id=root_task_id,
            title=title,
            authors=[task.author] if task.author else [],
            publish_year=year_int,
        )
        ranked, _searched = find_best_adaptive_releases(
            book,
            content_type=task.content_type or "ebook",
            user_id=task.user_id,
            allowed_sources=available,
            register_fallbacks=False,
        )
        if not ranked:
            return 0

        # Build diverse candidates excluding the current task's primary release
        from shelfmark.release_sources import Release

        synthetic_primary = Release(
            source=task.source,
            source_id=task.task_id,
            title=title,
            format=task.format,
            size=task.size,
        )
        cands = build_diverse_fallback_candidates(synthetic_primary, ranked, max_candidates=4)
        added = append_fallback_candidates(root_task_id, cands)
        if added:
            logger.info(
                "On-demand failover discovery for %s found %s backup candidate(s)",
                root_task_id,
                added,
            )
        return added
    except Exception as exc:
        logger.debug("On-demand failover discovery failed for %s: %s", root_task_id, exc)
        return 0


def ensure_switch_target(task: DownloadTask, *, exclude_source: str | None = None) -> bool:
    """Return True if an untried fallback candidate exists (checking fast sources if needed)."""
    root_task_id = get_active_root_task_id(task)
    if has_fallback(root_task_id, exclude_source=exclude_source):
        return True
    if is_inside_failover():
        return False
    discover_fallbacks_for_task(task, allow_irc=False)
    return has_fallback(root_task_id, exclude_source=exclude_source)


def execute_next_fallback(
    task: DownloadTask,
    cancel_flag: Event,
    progress_callback: Callable[[float], None],
    status_callback: Callable[[str, str | None], None],
    reason: str,
    *,
    exclude_source: str | None = None,
) -> str | None:
    """Run remaining fallback candidates in sequence until one succeeds or all are exhausted.

    When ``exclude_source`` is provided (e.g. slow-abort on ``libgen``), only switches to
    candidates from a DIFFERENT source family (e.g. ``magnet`` or ``irc``) instead of
    wasting time re-resolving another release on the same throttled CDN.
    """
    if cancel_flag.is_set() or is_inside_failover():
        return None

    root_task_id = get_active_root_task_id(task)
    mark_candidate_tried(root_task_id, task.source, task.task_id)

    if not has_fallback(root_task_id, exclude_source=exclude_source):
        discover_fallbacks_for_task(task, allow_irc=True)

    original_format = task.format
    original_size = task.size

    prev_root = getattr(_THREAD_STATE, "root_task_id", None)
    prev_depth = int(getattr(_THREAD_STATE, "depth", 0))
    _THREAD_STATE.root_task_id = root_task_id
    _THREAD_STATE.depth = prev_depth + 1

    attempts = 0
    try:
        while attempts < _MAX_FAILOVER_ATTEMPTS:
            if cancel_flag.is_set():
                return None

            cand = _pop_next_candidate(root_task_id, exclude_source=exclude_source)
            if cand is None:
                # One final check including IRC if we haven't searched yet
                if discover_fallbacks_for_task(task, allow_irc=True) > 0:
                    cand = _pop_next_candidate(root_task_id, exclude_source=exclude_source)
                if cand is None:
                    return None

            attempts += 1
            target_label = cand.label or _source_label(cand.source, cand.indexer)
            logger.info(
                "Task %s failover #%s (%s) -> switching to %s (%s)",
                root_task_id,
                attempts,
                reason,
                cand.source,
                cand.source_id,
            )
            status_callback("resolving", f"{reason}，自动切换至 {target_label}...")
            progress_callback(0.0)

            try:
                from shelfmark.release_sources import get_handler

                handler = get_handler(cand.source)
            except ValueError:
                logger.warning("Failover handler %s not found; skipping", cand.source)
                continue

            # Never mutate ``task.task_id`` on the live queue object: WebSocket status snapshots
            # and DELETE /api/download/<id>/cancel key off the original task_id. Run the backup
            # handler against an isolated shallow copy instead.
            sub_task = replace(
                task,
                task_id=cand.source_id,
                source=cand.source,
                source_url=cand.source_url,
                format=cand.format or original_format,
                size=cand.size or original_size,
            )
            if cand.size:
                task.size = cand.size

            def _shielded_status(status: str, message: str | None = None) -> None:
                # Suppress intermediate "error" statuses so failing over across candidates
                # never flashes an error state or poisons task.last_error_message.
                if status.lower() == "error":
                    logger.info(
                        "Failover candidate %s reported error (continuing chain): %s",
                        cand.source_id,
                        message,
                    )
                    return
                status_callback(status, message)

            try:
                result = handler.download(
                    sub_task,
                    cancel_flag,
                    progress_callback,
                    _shielded_status,
                )
            except Exception as exc:
                logger.warning("Failover candidate %s raised: %s", cand.source_id, exc)
                result = None

            if result:
                # Preserve winning format/size for post-processing while keeping task_id immutable.
                if sub_task.format:
                    task.format = sub_task.format
                if sub_task.size:
                    task.size = sub_task.size
                original_format = task.format
                original_size = task.size
                return result

            task.size = original_size
            reason = f"{target_label} 不可用"

        return None
    finally:
        task.format = original_format
        task.size = original_size
        _THREAD_STATE.root_task_id = prev_root
        _THREAD_STATE.depth = prev_depth
