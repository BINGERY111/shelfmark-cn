"""Smart adaptive multi-source release selection for one-click auto-download."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any

from shelfmark.core.author_match import search_surname
from shelfmark.core.config import config
from shelfmark.core.logger import setup_logger
from shelfmark.core.release_search import search_source_releases
from shelfmark.core.search_plan import clean_search_title
from shelfmark.release_sources import list_available_sources

if TYPE_CHECKING:
    from shelfmark.metadata_providers import BookMetadata
    from shelfmark.release_sources import Release

logger = setup_logger(__name__)

_SLOW_FALLBACK_SOURCES = frozenset({"irc"})

_SOURCE_PRIORITY_SCORE: dict[str, float] = {
    "magnet": 30.0,
    "prowlarr": 15.0,
    "jackett": 14.0,
    "newznab": 14.0,
    "slskd": 14.0,
    "webshare": 13.0,
    "direct_download": 11.0,
    "libgen": 9.0,
    "audiobookbay": 8.0,
    "irc": 4.0,
}

_FORMAT_SCORE: dict[str, float] = {
    "pdf": 20.0,
    "epub": 19.0,
    "azw3": 12.0,
    "mobi": 10.0,
    "djvu": 6.0,
    "fb2": 5.0,
    "cbz": 5.0,
    "cbr": 4.0,
}

_TOKEN_RE = re.compile(r"[a-z0-9\u4e00-\u9fff]+", re.IGNORECASE)
_EDITION_RE = re.compile(r"(?:_|\b)(\d{1,2})(?:st|nd|rd|th)?\b", re.IGNORECASE)
_SIZE_RE = re.compile(r"([\d.]+)\s*(B|KB|MB|GB|KIB|MIB|GIB)", re.IGNORECASE)
_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "edition", "ed", "by", "of", "in", "a", "an", "to"})


def _parse_size_bytes(size_text: str | None, size_bytes: int | None) -> int:
    if isinstance(size_bytes, int) and size_bytes > 0:
        return size_bytes
    if not size_text:
        return 0
    match = _SIZE_RE.search(size_text)
    if not match:
        return 0
    num = float(match.group(1))
    unit = match.group(2).upper()
    multipliers = {
        "B": 1,
        "KB": 1024,
        "KIB": 1024,
        "MB": 1024**2,
        "MIB": 1024**2,
        "GB": 1024**3,
        "GIB": 1024**3,
    }
    return int(num * multipliers.get(unit, 1))


def _significant_tokens(text: str) -> set[str]:
    return {
        tok.lower()
        for tok in _TOKEN_RE.findall(text or "")
        if len(tok) >= 2 and tok.lower() not in _STOPWORDS
    }


def _extract_edition_numbers(text: str) -> set[str]:
    return {
        m.group(1)
        for m in _EDITION_RE.finditer(text or "")
        if 1 <= int(m.group(1)) <= 20
    }


def score_release(
    release: Release,
    book: BookMetadata,
    supported_formats: set[str],
) -> float:
    """Rank a candidate release by relevance, format quality, size, and source speed."""
    score = _SOURCE_PRIORITY_SCORE.get(release.source, 5.0)

    fmt = (release.format or "").strip().lower().lstrip(".")
    if fmt in supported_formats:
        score += _FORMAT_SCORE.get(fmt, 6.0)
    elif fmt in _FORMAT_SCORE:
        score += _FORMAT_SCORE[fmt] * 0.4
    else:
        score -= 10.0

    # Title similarity
    clean_book_title = clean_search_title(book.title or "")
    book_tokens = _significant_tokens(clean_book_title)
    rel_title_text = release.title or ""
    rel_tokens = _significant_tokens(rel_title_text)
    title_overlap = 0.0
    if book_tokens and rel_tokens:
        title_overlap = len(book_tokens & rel_tokens) / len(book_tokens)
        score += title_overlap * 50.0
        if clean_book_title.lower() in rel_title_text.lower():
            score += 10.0

    # Exact MD5 bonus when user clicked a direct LibGen multilingual search result (`lg_<md5>`)
    exact_md5 = (
        book.provider_id[3:].strip().lower()
        if (book.provider_id or "").startswith("lg_")
        else ""
    )
    rel_md5 = str(release.extra.get("md5") or "").strip().lower()
    if exact_md5 and rel_md5 == exact_md5:
        score += 45.0

    # Edition number bonus (e.g. "C Primer Plus_6" prefers 6th edition releases)
    book_editions = _extract_edition_numbers(book.title or "")
    rel_editions = _extract_edition_numbers(rel_title_text)
    if book_editions and (book_editions & rel_editions):
        score += 12.0

    # Author surname match
    author_text = ""
    if book.authors:
        author_text = book.authors[0] if isinstance(book.authors, list) else str(book.authors)
    surname = search_surname(author_text).lower() if author_text else ""
    rel_author = str(release.extra.get("author") or "").lower()
    author_matched = False
    if surname and len(surname) >= 2:
        if surname in rel_author or surname in rel_title_text.lower():
            score += 24.0
            author_matched = True
        elif rel_author:
            score -= 6.0

    # Prevent completely unrelated high-seeder torrents from hijacking CJK/niche books
    if book_tokens and title_overlap == 0.0 and not author_matched and not (exact_md5 and rel_md5 == exact_md5):
        score -= 40.0

    # Healthy size heuristic (avoid broken tiny stubs or giant raw scans)
    size_bytes = _parse_size_bytes(release.size, release.size_bytes)
    if size_bytes > 0:
        if 120 * 1024 <= size_bytes <= 45 * 1024 * 1024:
            score += 8.0
        elif size_bytes < 80 * 1024:
            score -= 18.0
        elif size_bytes > 150 * 1024 * 1024:
            score -= 8.0

    # Torrent-first scoring powered by arvidn/libtorrent + SOCKS5 acceleration:
    # Any matching live torrent (>=1 seeder) is prioritized ahead of slow LibGen HTTP,
    # with higher seeder counts ranked first and LibGen kept as automatic failover backup.
    if release.source == "magnet":
        seeders = int(release.seeders or 0)
        is_solid = str(release.indexer or "") == "BT/Solid"
        if not is_solid and seeders >= 20:
            score += 24.0
        elif not is_solid and seeders >= 5:
            score += 18.0
        elif not is_solid and seeders >= 1:
            score += 12.0
        elif seeders >= 1:
            score += 4.0
        else:
            score -= 10.0
    elif isinstance(release.seeders, int) and release.seeders > 0:
        score += min(release.seeders, 20) * 0.5

    return score


def find_best_adaptive_releases(
    book: BookMetadata,
    *,
    content_type: str = "ebook",
    languages: list[str] | None = None,
    user_id: int | None = None,
    allowed_sources: list[str] | None = None,
    register_fallbacks: bool = True,
) -> tuple[list[Release], list[str]]:
    """Adaptively search enabled release sources (fast first, slow fallback) and rank matches.

    Returns ``(ranked_releases, searched_sources)``.
    """
    available = [
        src["name"]
        for src in list_available_sources()
        if src.get("enabled")
        and content_type in (src.get("supported_content_types") or ["ebook"])
    ]
    if allowed_sources is not None:
        allowed_set = set(allowed_sources)
        available = [name for name in available if name in allowed_set]

    if not available:
        return [], []

    fast_sources = [name for name in available if name not in _SLOW_FALLBACK_SOURCES]
    slow_sources = [name for name in available if name in _SLOW_FALLBACK_SOURCES]

    searched: list[str] = []
    collected: list[Release] = []

    def _run_batch(source_names: list[str]) -> list[Release]:
        batch_releases: list[Release] = []
        if not source_names:
            return batch_releases
        with ThreadPoolExecutor(max_workers=min(len(source_names), 4)) as executor:
            futures = {
                executor.submit(
                    search_source_releases,
                    source_name,
                    book,
                    languages=languages,
                    content_type=content_type,
                    user_id=user_id,
                    include_error_detail=False,
                ): source_name
                for source_name in source_names
            }
            for future in as_completed(futures):
                src_name = futures[future]
                searched.append(src_name)
                try:
                    _column_cfg, releases, err = future.result()
                    if err:
                        logger.info("Adaptive search source %s error: %s", src_name, err)
                    if releases:
                        batch_releases.extend(releases)
                except Exception as exc:
                    logger.info("Adaptive search source %s raised: %s", src_name, exc)
        return batch_releases

    # Stage 1: Fast sources concurrently (Magnet / Libgen / Prowlarr / Jackett / ...)
    collected.extend(_run_batch(fast_sources))

    # Guarantee direct match for LibGen multilingual search cards (`lg_<md5>`) even if
    # re-searching by a complex title missed the exact row.
    if (book.provider_id or "").startswith("lg_"):
        exact_md5 = book.provider_id[3:].strip().lower()
        already_has_exact = any(
            str(rel.extra.get("md5") or "").strip().lower() == exact_md5
            for rel in collected
        )
        if exact_md5 and not already_has_exact:
            from shelfmark.metadata_providers.openlibrary import get_cached_libgen_record
            from shelfmark.release_sources import Release as ReleaseCls
            from shelfmark.release_sources import ReleaseProtocol

            cached = get_cached_libgen_record(exact_md5) or {}
            collected.append(
                ReleaseCls(
                    source="libgen",
                    source_id=f"libgen:{exact_md5}",
                    title=str(cached.get("title") or book.title),
                    format=str(cached.get("format") or "pdf"),
                    language=str(cached.get("language") or book.language or ""),
                    size=str(cached.get("size") or ""),
                    download_url=None,
                    info_url=str(cached.get("source_url") or book.source_url or "") or None,
                    protocol=ReleaseProtocol.HTTP,
                    indexer="Libgen",
                    content_type=content_type,
                    extra={
                        "author": str(
                            cached.get("author")
                            or (", ".join(book.authors) if book.authors else "")
                        ),
                        "year": str(cached.get("year") or book.publish_year or ""),
                        "md5": exact_md5,
                        "language": str(cached.get("language") or book.language or ""),
                    },
                )
            )
            if "libgen" not in searched:
                searched.append("libgen")

    # Stage 2: Only hit slow sources (e.g. IRC) automatically when Stage 1 found nothing.
    if not collected and slow_sources:
        logger.info("Adaptive search: fast sources returned 0 results, falling back to %s", slow_sources)
        collected.extend(_run_batch(slow_sources))

    if not collected:
        return [], searched

    raw_formats = config.get("SUPPORTED_FORMATS", ["pdf", "epub", "mobi", "azw3", "djvu"])
    supported_formats = {
        str(f).strip().lower().lstrip(".")
        for f in (raw_formats if isinstance(raw_formats, list) else [])
        if str(f).strip()
    } or {"pdf", "epub", "mobi", "azw3", "djvu"}

    ranked = sorted(
        collected,
        key=lambda rel: score_release(rel, book, supported_formats),
        reverse=True,
    )

    # Register a diverse multi-source backup chain for the #1 release so any handler
    # (Magnet, LibGen, IRC) can automatically fail over if the primary source fails or crawls.
    if register_fallbacks and ranked:
        from shelfmark.core.download_failover import (
            build_diverse_fallback_candidates,
            register_fallback_chain,
        )

        primary = ranked[0]
        backups = build_diverse_fallback_candidates(primary, ranked, max_candidates=4)
        register_fallback_chain(primary.source_id, backups)
        if backups:
            primary.extra["fallback_count"] = len(backups)
            primary.extra["fallback_sources"] = [c.source for c in backups]

        # Always attach the best available magnet link onto the primary release so the UI
        # download card offers one-click Copy / Open in system magnet client even during LibGen downloads!
        best_magnet = next(
            (
                rel
                for rel in ranked
                if rel.source == "magnet"
                and isinstance(rel.download_url, str)
                and rel.download_url.startswith("magnet:?")
            ),
            None,
        )
        if best_magnet is not None:
            primary.extra["magnet_url"] = best_magnet.download_url
            primary.extra["magnet_title"] = best_magnet.title
            primary.extra["magnet_seeders"] = best_magnet.seeders

    return ranked, searched
