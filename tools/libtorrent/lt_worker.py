"""Standalone BitTorrent download worker powered by arvidn/libtorrent (qBittorrent core).

Emits newline-delimited JSON progress updates to stdout so Shelfmark can stream live
speed, downloaded/total bytes, peer/seed counts, and ETA while supporting selective
ebook-only file downloading and automatic SOCKS5/HTTP proxy acceleration.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from pathlib import Path

import libtorrent as lt

_EBOOK_PRIORITY: dict[str, int] = {
    ".pdf": 100,
    ".epub": 95,
    ".azw3": 80,
    ".mobi": 75,
    ".djvu": 60,
    ".fb2": 50,
    ".cbz": 45,
    ".cbr": 40,
    ".zip": 30,
    ".rar": 25,
}

_DHT_BOOTSTRAP = (
    "dht.libtorrent.org:25401,"
    "router.bittorrent.com:6881,"
    "router.utorrent.com:6881,"
    "dht.transmissionbt.com:6881,"
    "dht.aelitis.com:6881"
)


def _emit(payload: dict) -> None:
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except OSError:
        pass


def _probe_socks5(host: str, port: int, timeout: float = 0.6) -> bool:
    """Return True if host:port accepts a SOCKS5 no-auth greeting (e.g. Clash/v2rayN mixed port)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"\x05\x01\x00")
            reply = sock.recv(2)
            return len(reply) == 2 and reply[0] == 5 and reply[1] == 0
    except OSError:
        return False


def _select_best_ebook_file(handle: lt.torrent_handle) -> tuple[int | None, str]:
    """In multi-file torrents, download ONLY the best ebook file to skip junk/covers/extras."""
    info = handle.torrent_file()
    if info is None:
        return None, ""

    files = info.files()
    num_files = files.num_files()
    if num_files <= 1:
        name = files.file_path(0) if num_files == 1 else info.name()
        return (0 if num_files == 1 else None), name

    best_idx: int | None = None
    best_rank = (-1, -1)
    for idx in range(num_files):
        fpath = files.file_path(idx)
        ext = Path(fpath).suffix.lower()
        prio = _EBOOK_PRIORITY.get(ext, -1)
        size = int(files.file_size(idx))
        if prio >= 0 and size > 4096:
            rank = (prio, size)
            if rank > best_rank:
                best_rank = rank
                best_idx = idx

    if best_idx is None:
        # Fallback: pick the largest non-tiny file
        best_idx = max(range(num_files), key=lambda i: int(files.file_size(i)))

    priorities = [4 if i == best_idx else 0 for i in range(num_files)]
    handle.prioritize_files(priorities)
    return best_idx, files.file_path(best_idx)


def main() -> int:
    parser = argparse.ArgumentParser(description="libtorrent ebook download worker")
    parser.add_argument("--magnet", default="", help="Magnet URI")
    parser.add_argument("--torrent-file", default="", help="Optional cached .torrent file path")
    parser.add_argument("--output-dir", required=True, help="Staging output directory")
    parser.add_argument("--trackers-file", default="", help="Optional newline-delimited trackers")
    parser.add_argument("--proxy-host", default="", help="Optional local proxy hostname")
    parser.add_argument("--proxy-port", type=int, default=0, help="Optional local proxy port")
    parser.add_argument("--metadata-timeout", type=float, default=30.0)
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cancel_evt = threading.Event()

    def _watch_stdin() -> None:
        try:
            for line in sys.stdin:
                if line.strip().lower() == "cancel":
                    cancel_evt.set()
                    return
        except OSError:
            pass
        # Stdin closed by parent -> cancel cleanly
        cancel_evt.set()

    stdin_thread = threading.Thread(target=_watch_stdin, daemon=True)
    stdin_thread.start()

    proxy_mode = "direct"
    proxy_settings: dict = {}
    if args.proxy_host and args.proxy_port > 0:
        if _probe_socks5(args.proxy_host, args.proxy_port):
            proxy_mode = "socks5"
            proxy_settings = {
                "proxy_type": lt.proxy_type_t.socks5,
                "proxy_hostname": args.proxy_host,
                "proxy_port": args.proxy_port,
                "proxy_peer_connections": True,
                "proxy_tracker_connections": True,
                "proxy_hostnames": True,
            }
        else:
            proxy_mode = "http_tracker"
            proxy_settings = {
                "proxy_type": lt.proxy_type_t.http,
                "proxy_hostname": args.proxy_host,
                "proxy_port": args.proxy_port,
                "proxy_peer_connections": False,
                "proxy_tracker_connections": True,
                "proxy_hostnames": True,
            }

    settings: dict = {
        "user_agent": "qBittorrent/4.6.5",
        "enable_dht": True,
        "enable_lsd": True,
        "enable_upnp": True,
        "enable_natpmp": True,
        "dht_bootstrap_nodes": _DHT_BOOTSTRAP,
        "connections_limit": 200,
        "active_downloads": 4,
        "out_enc_policy": lt.enc_policy.enabled,
        "in_enc_policy": lt.enc_policy.enabled,
        "allowed_enc_level": lt.enc_level.both,
        "prefer_rc4": True,
        "announce_to_all_trackers": True,
        "announce_to_all_tiers": True,
        "enable_incoming_utp": True,
        "enable_outgoing_utp": True,
        "enable_incoming_tcp": True,
        "enable_outgoing_tcp": True,
        **proxy_settings,
    }

    ses = lt.session(settings)
    _emit({"event": "started", "libtorrent": lt.__version__, "proxy_mode": proxy_mode})

    params = lt.add_torrent_params()
    torrent_path = Path(args.torrent_file) if args.torrent_file else None
    if torrent_path and torrent_path.is_file():
        params.ti = lt.torrent_info(str(torrent_path))
    elif args.magnet:
        params = lt.parse_magnet_uri(args.magnet)
    else:
        _emit({"event": "error", "message": "No magnet URI or torrent file provided"})
        return 2

    params.save_path = str(out_dir)
    params.storage_mode = lt.storage_mode_t.storage_mode_sparse

    extra_trackers: list[str] = []
    if args.trackers_file:
        tf = Path(args.trackers_file)
        if tf.is_file():
            extra_trackers = [
                line.strip() for line in tf.read_text(encoding="utf-8").splitlines() if line.strip()
            ]
            existing = set(params.trackers)
            for tr in extra_trackers:
                if tr not in existing:
                    params.trackers.append(tr)
                    existing.add(tr)

    handle = ses.add_torrent(params)
    # In libtorrent 2.x, when `params.ti` is set, `params.trackers` is ignored; always
    # register live trackers directly on the handle so every torrent gets full swarm discovery.
    for tr in extra_trackers:
        try:
            handle.add_tracker({"url": tr, "tier": 0})
        except Exception:
            pass
    handle.force_reannounce()
    # Use default rarest-first piece picking (NOT sequential_download) so fast peers
    # pipeline pieces in parallel instead of stalling behind a slow peer on piece #0.

    metadata_applied = False
    selected_rel_path = ""
    start_time = time.monotonic()

    try:
        while True:
            if cancel_evt.is_set():
                ses.remove_torrent(handle, lt.session.delete_files)
                _emit({"event": "cancelled"})
                return 130

            s = handle.status()

            if not metadata_applied and s.has_metadata:
                _idx, selected_rel_path = _select_best_ebook_file(handle)
                metadata_applied = True
                _emit(
                    {
                        "event": "metadata",
                        "name": s.name,
                        "selected_file": selected_rel_path,
                        "total_bytes": int(s.total_wanted),
                    }
                )

            if not s.has_metadata and (time.monotonic() - start_time) > args.metadata_timeout:
                ses.remove_torrent(handle, lt.session.delete_files)
                _emit({"event": "error", "message": "获取种子元数据超时（当前无活跃节点）"})
                return 3

            wanted = int(s.total_wanted)
            done = int(s.total_wanted_done)
            pct = (done * 100.0 / wanted) if wanted > 0 else float(s.progress * 100.0)
            state_str = str(s.state)

            _emit(
                {
                    "event": "progress",
                    "state": state_str,
                    "has_metadata": bool(s.has_metadata),
                    "progress": round(min(100.0, pct), 2),
                    "done_bytes": done,
                    "total_bytes": wanted,
                    "speed_bps": float(s.download_payload_rate),
                    "raw_speed_bps": float(s.download_rate),
                    "peers": int(s.num_peers),
                    "seeds": int(s.num_seeds),
                    "proxy_mode": proxy_mode,
                }
            )

            is_complete = bool(
                s.has_metadata
                and (
                    s.is_seeding
                    or s.state == lt.torrent_status.seeding
                    or (wanted > 0 and done >= wanted)
                )
            )
            if is_complete:
                # Pause immediately (seed-time=0) and flush before handing off file path
                handle.pause()
                time.sleep(0.15)
                final_path = out_dir / selected_rel_path if selected_rel_path else out_dir
                _emit(
                    {
                        "event": "complete",
                        "file_path": str(final_path),
                        "total_bytes": wanted or done,
                    }
                )
                ses.remove_torrent(handle)
                return 0

            time.sleep(0.5)
    except KeyboardInterrupt:
        _emit({"event": "cancelled"})
        return 130
    except Exception as exc:
        _emit({"event": "error", "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
