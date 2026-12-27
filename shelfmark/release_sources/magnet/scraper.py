"""Zero-config public Magnet/BitTorrent ebook search & torrent cache helpers."""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests

from shelfmark.core.logger import setup_logger
from shelfmark.download import network

logger = setup_logger(__name__)

_DEFAULT_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.bittor.pw:1337/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.tiny-vps.com:6969/announce",
    "http://tracker.opentrackr.org:1337/announce",
    "http://tracker.gbitt.info:80/announce",
]

_TRACKERS_LOCK = threading.Lock()
_CACHED_TRACKERS: tuple[float, list[str]] | None = None
_TRACKERS_TTL_SECONDS = 3600.0
_SEARCH_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: dict[str, tuple[float, list[MagnetRecord]]] = {}
_SEARCH_CACHE_TTL_SECONDS = 300.0

_INFOHASH_RE = re.compile(r"\b([a-fA-F0-9]{40})\b")
_FORMAT_RE = re.compile(r"\b(pdf|epub|azw3|mobi|djvu|fb2|cbz|cbr)\b", re.IGNORECASE)
_JUNK_RE = re.compile(
    r"\b(1080p|720p|2160p|4k|x264|x265|hevc|bluray|webrip|web-dl|dvdrip|hdrip|mp4|mkv|avi|exe|msi|crack|keygen|apk|course|udemy|coursera|video)\b",
    re.IGNORECASE,
)
_BOOK_CATEGORY_RE = re.compile(r"book|ebook|comic|manga|magazine|other", re.IGNORECASE)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
}


@dataclass(frozen=True)
class MagnetRecord:
    """Normalized magnet torrent search hit."""

    info_hash: str
    title: str
    size_bytes: int
    seeders: int
    leechers: int
    format: str
    indexer: str
    magnet_url: str
    info_url: str | None = None


def format_bytes_human(size_bytes: int) -> str:
    """Convert byte size to human-readable string."""
    if size_bytes <= 0:
        return ""
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def get_best_trackers() -> list[str]:
    """Return a cached list of top public BitTorrent trackers."""
    global _CACHED_TRACKERS
    now = time.monotonic()
    with _TRACKERS_LOCK:
        if _CACHED_TRACKERS and now - _CACHED_TRACKERS[0] < _TRACKERS_TTL_SECONDS:
            return list(_CACHED_TRACKERS[1])

    trackers = list(_DEFAULT_TRACKERS)
    try:
        resp = network.get_public_session().get(
            "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt",
            headers=_HEADERS,
            timeout=(4, 6),
        )
        if resp.status_code == 200:
            fetched = [line.strip() for line in resp.text.splitlines() if line.strip()]
            if fetched:
                merged: list[str] = []
                for tr in [*fetched[:20], *_DEFAULT_TRACKERS]:
                    if tr not in merged:
                        merged.append(tr)
                trackers = merged[:25]
    except requests.exceptions.RequestException:
        pass

    with _TRACKERS_LOCK:
        _CACHED_TRACKERS = (now, trackers)
    return list(trackers)


def build_magnet_uri(info_hash: str, title: str, existing_magnet: str | None = None) -> str:
    """Build a complete magnet URI with tracker parameters."""
    if existing_magnet and existing_magnet.startswith("magnet:?"):
        if "&tr=" in existing_magnet:
            return existing_magnet
        base = existing_magnet
    else:
        base = f"magnet:?xt=urn:btih:{info_hash.upper()}&dn={quote(title[:120])}"

    tracker_params = "".join(f"&tr={quote(tr, safe='')}" for tr in _DEFAULT_TRACKERS[:8])
    return f"{base}{tracker_params}"


def infer_ebook_format(title: str) -> str:
    """Infer ebook file format from torrent title when present."""
    match = _FORMAT_RE.search(title or "")
    if match:
        return match.group(1).lower()
    lower = (title or "").lower()
    if ".rar" in lower:
        return "rar"
    if ".zip" in lower:
        return "zip"
    return "pdf"


def _is_likely_ebook(title: str, size_bytes: int, category: str = "") -> bool:
    if not title or _JUNK_RE.search(title):
        return False
    # Reject tiny fake files (<20KB) or huge multi-GB non-book bundles (>300MB)
    if size_bytes > 0 and (size_bytes < 20 * 1024 or size_bytes > 300 * 1024 * 1024):
        return False
    if category and not _BOOK_CATEGORY_RE.search(category) and not _FORMAT_RE.search(title):
        return False
    return True


def _extract_hash(raw_hash: Any, magnet_url: str | None = None) -> str:
    if isinstance(raw_hash, str):
        m = _INFOHASH_RE.search(raw_hash)
        if m:
            return m.group(1).upper()
    if magnet_url:
        m = _INFOHASH_RE.search(magnet_url)
        if m:
            return m.group(1).upper()
    return ""


def _search_knaben(query: str, limit: int = 15) -> list[MagnetRecord]:
    try:
        resp = network.get_public_session().post(
            "https://api.knaben.org/v1",
            json={
                "query": query,
                "size": limit,
                "order_by": "seeders",
                "order_direction": "desc",
                "hide_unsafe": True,
            },
            headers=_HEADERS,
            timeout=(3, 5),
        )
        if resp.status_code != 200:
            return []
        hits = resp.json().get("hits") or []
    except (requests.exceptions.RequestException, ValueError):
        return []

    records: list[MagnetRecord] = []
    for hit in hits:
        title = str(hit.get("title") or "").strip()
        size_bytes = int(hit.get("bytes") or 0)
        category = str(hit.get("category") or "")
        seeders = int(hit.get("seeders") or 0)
        leechers = int(hit.get("peers") or 0)
        magnet_raw = hit.get("magnetUrl") or ""
        info_hash = _extract_hash(hit.get("hash"), magnet_raw)
        if not info_hash or seeders <= 0:
            continue
        if not _is_likely_ebook(title, size_bytes, category):
            continue
        origin = str(hit.get("cachedOrigin") or "Knaben").split("(")[0].strip()
        records.append(
            MagnetRecord(
                info_hash=info_hash,
                title=title,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                format=infer_ebook_format(title),
                indexer=f"BT/{origin}" if origin else "BT/Knaben",
                magnet_url=build_magnet_uri(info_hash, title, magnet_raw),
                info_url=hit.get("details") or None,
            )
        )
    return records


def _search_apibay(query: str, limit: int = 15) -> list[MagnetRecord]:
    try:
        resp = network.get_public_session().get(
            f"https://apibay.org/q.php?q={quote(query)}&cat=601",
            headers=_HEADERS,
            timeout=(3, 5),
        )
        if resp.status_code != 200:
            return []
        items = resp.json()
        if not isinstance(items, list):
            return []
    except (requests.exceptions.RequestException, ValueError):
        return []

    records: list[MagnetRecord] = []
    for item in items[:limit]:
        if str(item.get("id") or "0") == "0":
            continue
        title = str(item.get("name") or "").strip()
        size_bytes = int(item.get("size") or 0)
        seeders = int(item.get("seeders") or 0)
        leechers = int(item.get("leechers") or 0)
        info_hash = _extract_hash(item.get("info_hash"))
        if not info_hash or seeders <= 0:
            continue
        if not _is_likely_ebook(title, size_bytes, "E-books"):
            continue
        records.append(
            MagnetRecord(
                info_hash=info_hash,
                title=title,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                format=infer_ebook_format(title),
                indexer="BT/TPB",
                magnet_url=build_magnet_uri(info_hash, title),
            )
        )
    return records


def _search_solidtorrents(query: str, limit: int = 15) -> list[MagnetRecord]:
    try:
        resp = network.get_public_session().get(
            f"https://solidtorrents.to/api/v1/search?q={quote(query)}&category=eBook&sort=seeders",
            headers=_HEADERS,
            timeout=(3, 5),
        )
        if resp.status_code != 200:
            return []
        results = resp.json().get("results") or []
    except (requests.exceptions.RequestException, ValueError):
        return []

    records: list[MagnetRecord] = []
    for item in results[:limit]:
        title = str(item.get("title") or "").strip()
        size_bytes = int(item.get("size") or 0)
        seeders = int(item.get("seeders") or 0)
        leechers = int(item.get("leechers") or 0)
        info_hash = _extract_hash(item.get("infohash"))
        if not info_hash or seeders <= 0:
            continue
        if not _is_likely_ebook(title, size_bytes, "eBook"):
            continue
        # SolidTorrents seeder counts can lag slightly compared to live Knaben/TPB; keep conservative cap.
        records.append(
            MagnetRecord(
                info_hash=info_hash,
                title=title,
                size_bytes=size_bytes,
                seeders=seeders,
                leechers=leechers,
                format=infer_ebook_format(title),
                indexer="BT/Solid",
                magnet_url=build_magnet_uri(info_hash, title),
            )
        )
    return records


def search_magnets(query: str, max_results: int = 20) -> list[MagnetRecord]:
    """Concurrently search public ebook torrent APIs and deduplicate by infohash (with 5m cache)."""
    cleaned = (query or "").strip()
    if len(cleaned) < 2:
        return []

    cache_key = f"{cleaned.lower()}|{max_results}"
    now = time.monotonic()
    with _SEARCH_CACHE_LOCK:
        cached = _SEARCH_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _SEARCH_CACHE_TTL_SECONDS:
            return list(cached[1])

    by_hash: dict[str, MagnetRecord] = {}
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(_search_knaben, cleaned, max_results),
            executor.submit(_search_apibay, cleaned, max_results),
            executor.submit(_search_solidtorrents, cleaned, max_results),
        ]
        for future in as_completed(futures):
            try:
                rows = future.result()
            except Exception:
                continue
            for row in rows:
                prev = by_hash.get(row.info_hash)
                if prev is None:
                    by_hash[row.info_hash] = row
                else:
                    # Prefer Knaben/TPB live seeder counts over stale Solid counts, or higher live seeders.
                    prev_is_solid = prev.indexer == "BT/Solid"
                    curr_is_solid = row.indexer == "BT/Solid"
                    if (prev_is_solid and not curr_is_solid) or (
                        prev_is_solid == curr_is_solid and row.seeders > prev.seeders
                    ):
                        by_hash[row.info_hash] = row

    sorted_rows = sorted(
        by_hash.values(),
        key=lambda r: (0 if r.indexer != "BT/Solid" else 1, -r.seeders),
    )[:max_results]

    with _SEARCH_CACHE_LOCK:
        if len(_SEARCH_CACHE) > 256:
            _SEARCH_CACHE.clear()
        _SEARCH_CACHE[cache_key] = (time.monotonic(), list(sorted_rows))
    return sorted_rows


def fetch_cached_torrent_bytes(info_hash: str) -> bytes | None:
    """Concurrently race public torrent caches to skip slow BEP-9 magnet wait."""
    h = info_hash.upper().strip()
    if not _INFOHASH_RE.fullmatch(h):
        return None
    cache_urls = [
        f"https://itorrents.org/torrent/{h}.torrent",
        f"https://torrage.info/torrent.php?h={h}",
    ]

    def _fetch_one(url: str) -> bytes | None:
        try:
            resp = network.get_public_session().get(
                url,
                headers={"User-Agent": _HEADERS["User-Agent"]},
                timeout=(2, 3.5),
                allow_redirects=True,
            )
            if resp.status_code == 200 and len(resp.content) > 100 and resp.content.startswith(b"d"):
                return resp.content
        except requests.exceptions.RequestException:
            return None
        return None

    executor = ThreadPoolExecutor(max_workers=len(cache_urls))
    try:
        futures = [executor.submit(_fetch_one, u) for u in cache_urls]
        for future in as_completed(futures):
            try:
                data = future.result()
            except Exception:
                continue
            if data:
                for pending in futures:
                    pending.cancel()
                return data
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return None
