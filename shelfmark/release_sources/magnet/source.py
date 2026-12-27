"""Magnet (BitTorrent) release source plugin - zero-config public ebook magnet search."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from shelfmark.core.author_match import search_surname
from shelfmark.core.logger import setup_logger
from shelfmark.core.search_plan import clean_search_title
from shelfmark.release_sources import (
    ColumnAlign,
    ColumnColorHint,
    ColumnRenderType,
    ColumnSchema,
    Release,
    ReleaseColumnConfig,
    ReleaseProtocol,
    ReleaseSource,
    register_source,
)
from shelfmark.release_sources.magnet import scraper

if TYPE_CHECKING:
    from shelfmark.core.search_plan import ReleaseSearchPlan
    from shelfmark.metadata_providers import BookMetadata

logger = setup_logger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def _bundle_roots() -> list[Path]:
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(_PROJECT_ROOT)
    return roots


def resolve_libtorrent_worker_path() -> str | None:
    """Locate bundled standalone arvidn/libtorrent worker executable."""
    for root in _bundle_roots():
        candidate = root / "tools" / "libtorrent" / "lt_worker.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_aria2c_path() -> str | None:
    """Locate bundled portable aria2c.exe or system aria2c on PATH (legacy fallback)."""
    for root in _bundle_roots():
        bundled = root / "tools" / "aria2" / "aria2c.exe"
        if bundled.is_file():
            return str(bundled)
    return shutil.which("aria2c")


def _build_queries(plan: ReleaseSearchPlan, book: BookMetadata) -> list[str]:
    candidates: list[str] = []
    if plan.manual_query:
        candidates.append(plan.manual_query.strip())
    else:
        raw_title = (
            plan.title_variants[0].title
            if plan.title_variants and plan.title_variants[0].title
            else (book.title or "")
        ).strip()
        raw_author = (
            plan.title_variants[0].author
            if plan.title_variants and plan.title_variants[0].author
            else (plan.author or "")
        ).strip()
        clean_title = clean_search_title(raw_title)
        surname = search_surname(raw_author) if raw_author else ""
        if clean_title and surname:
            candidates.append(f"{clean_title} {surname}")
        if clean_title:
            candidates.append(clean_title)

    deduped: list[str] = []
    seen: set[str] = set()
    for q in candidates:
        k = q.strip().lower()
        if k and k not in seen:
            seen.add(k)
            deduped.append(q.strip())
    return deduped


@register_source("magnet")
class MagnetSource(ReleaseSource):
    """Zero-config BitTorrent engine powered by arvidn/libtorrent (qBittorrent core)."""

    name = "magnet"
    display_name = "Torrent (BT)"
    supported_content_types: ClassVar[list[str]] = ["ebook"]

    def is_available(self) -> bool:
        """Automatically enabled whenever bundled libtorrent worker or aria2c is available."""
        return bool(resolve_libtorrent_worker_path() or resolve_aria2c_path())

    def search(
        self,
        book: BookMetadata,
        plan: ReleaseSearchPlan,
        *,
        expand_search: bool = False,
        content_type: str = "ebook",
    ) -> list[Release]:
        if content_type != "ebook" or not self.is_available():
            return []

        queries = _build_queries(plan, book)
        for query in queries:
            logger.info("Searching Magnet/BT indexers for: %s", query)
            records = scraper.search_magnets(query, max_results=20)
            if records:
                return [self._to_release(rec) for rec in records]
        return []

    def _to_release(self, rec: scraper.MagnetRecord) -> Release:
        return Release(
            source="magnet",
            source_id=f"magnet:{rec.info_hash.lower()}",
            title=rec.title,
            format=rec.format,
            size=scraper.format_bytes_human(rec.size_bytes),
            size_bytes=rec.size_bytes,
            download_url=rec.magnet_url,
            info_url=rec.info_url,
            protocol=ReleaseProtocol.TORRENT,
            indexer=rec.indexer,
            seeders=rec.seeders,
            peers=f"{rec.seeders}/{rec.leechers}",
            content_type="ebook",
            extra={
                "info_hash": rec.info_hash,
                "magnet_url": rec.magnet_url,
                "seeders": rec.seeders,
                "leechers": rec.leechers,
                "tracker_source": rec.indexer,
            },
        )

    def get_column_config(self) -> ReleaseColumnConfig:
        return ReleaseColumnConfig(
            columns=[
                ColumnSchema(
                    key="indexer",
                    label="Source",
                    render_type=ColumnRenderType.INDEXER_PROTOCOL,
                    align=ColumnAlign.LEFT,
                    width="110px",
                ),
                ColumnSchema(
                    key="peers",
                    label="S/L",
                    render_type=ColumnRenderType.PEERS,
                    align=ColumnAlign.CENTER,
                    width="75px",
                ),
                ColumnSchema(
                    key="format",
                    label="Format",
                    render_type=ColumnRenderType.BADGE,
                    align=ColumnAlign.CENTER,
                    width="75px",
                    color_hint=ColumnColorHint(type="map", value="format"),
                    uppercase=True,
                ),
                ColumnSchema(
                    key="size",
                    label="Size",
                    render_type=ColumnRenderType.SIZE,
                    align=ColumnAlign.CENTER,
                    width="85px",
                ),
            ],
            grid_template="minmax(0,2fr) 110px 75px 75px 85px",
            supported_filters=["format"],
        )
