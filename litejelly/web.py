"""HTTP layer: route table, static serving, streaming and the JSON API."""

from __future__ import annotations

import base64
import binascii
from collections import deque
import gzip
import hashlib
import hmac
import http.server
import ipaddress
import json
import logging
import math
import mimetypes
import os
import queue
import re
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from email.utils import formatdate
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

from . import admin as admin_auth
from . import auth as admin_accounts
from . import ext_proxy
from . import logs as log_setup
from . import playback
from . import streaming
from .admin_routes import AdminRoutes, apply_library_identify, get_local_ip, get_local_ips
from .auth_routes import AuthRoutes
from .config import is_trusted_proxy
from .enrich import Enricher
from .ext_crypto import ExtensionDependencyError
from .ext_routes import ExtRoutes, enrich_extension_playback_payload
from .extensions import ExtensionAccessError, ExtensionManager
from .ffmpeg import FFmpegTools
from .hls import HlsManager, HlsSupersededError
from .library import (
    Library, build_continue_watching, episode_order, next_episode,
    previous_episode,
)
from .book_routes import BookRoutes
from .books import BookLibrary
from .mdns import MdnsResponder
from .metadata import VALID_CATEGORIES
from .music import MusicLibrary
from .music_routes import MusicRoutes
from .paths import is_within
from .providers import MetadataProviders, artwork_digest
from .store import ALL_USER_CATEGORIES, ProgressStore, UnknownProfile
from .streaming import CHUNK_SIZE
from .subtitles import (SubtitleService, discover as discover_subtitles,
                        language_from_name, save_sidecar,
                        track_id_for)
from .opensubtitles import OpenSubtitles, OpenSubtitlesError, movie_hash
from .thumbnails import ThumbnailService
from .images import ImageService
from .tracker_routes import TrackerRoutes
from .tracker_sync import TrackerSyncWorker
from .trickplay import TrickplayService

log = logging.getLogger("litejelly.web")

# Python's table predates web fonts, so without this they would be served as
# application/octet-stream and some browsers refuse to use them.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("font/ttf", ".ttf")
mimetypes.add_type("font/otf", ".otf")
mimetypes.add_type("font/collection", ".ttc")
mimetypes.add_type("application/wasm", ".wasm")

MAX_BODY_BYTES = 64 * 1024
# Only the subtitle upload may be larger, and only because base64 inflates a
# 2 MB file by a third. Raising the shared limit would loosen every other route.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
# A forced rescan re-walks every media folder; this is how often that is free.
RESCAN_COOLDOWN = 30.0
BULK_PROGRESS_LIMIT = 500  # keeps a full batch well under the 64 KB body cap
MAX_HTTP_CONNECTIONS = 64
MAX_PER_IP_CONNECTIONS = 32
HEADER_TIMEOUT_SECONDS = 5
MAX_SSE_SUBSCRIBERS = 16
# Below this, compressing costs more than it saves on a LAN.
GZIP_MIN_BYTES = 8 * 1024
_STATIC_GZIP_EXTS = frozenset({".js", ".css", ".html", ".svg", ".json", ".wasm", ".xml", ".txt"})
_static_gzip_lock = threading.Lock()
_static_gzip_cache: dict[tuple[str, int, int], bytes] = {}


class EventBroker:
    """Bounded pure-stdlib Server-Sent Events pub/sub for UI updates."""

    def __init__(self, limit: int = MAX_SSE_SUBSCRIBERS):
        self._limit = limit
        self._subscribers: set[queue.Queue] = set()
        self._lock = threading.Lock()
        self._closed = False

    def subscribe(self) -> queue.Queue | None:
        with self._lock:
            if self._closed or len(self._subscribers) >= self._limit:
                return None
            q: queue.Queue = queue.Queue(maxsize=32)
            self._subscribers.add(q)
            return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, data: dict) -> None:
        message = (event_type, data)
        with self._lock:
            if self._closed:
                return
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(message)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(message)
                except (queue.Empty, queue.Full):
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            targets = list(self._subscribers)
            self._subscribers.clear()
        for q in targets:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass


def _accepts_gzip(header: str | None) -> bool:
    """True when Accept-Encoding lists gzip without refusing it via q=0."""
    for part in (header or "").split(","):
        name, *params = [piece.strip() for piece in part.split(";")]
        if name.lower() != "gzip":
            continue
        for param in params:
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    return float(value) > 0
                except ValueError:
                    return False
        return True
    return False


def _query_seconds(handler, query, name: str) -> float | None:
    """Validate bounded finite media time before probing or starting a process."""
    from .store import MAX_SECONDS

    try:
        value = float(query.get(name, ["0"])[0])
        if not math.isfinite(value) or value > MAX_SECONDS:
            raise ValueError("Time out of range")
    except (TypeError, ValueError, OverflowError):
        handler.send_api_error(HTTPStatus.BAD_REQUEST, f"{name} must be finite media seconds")
        return None
    return max(0.0, value)


_HLS_CLIENT_RE = re.compile(r"^[a-z0-9]{8,64}$")


def _hls_client(client, seq) -> tuple[str, int]:
    """A player's id and request number, or ("", 0) when either is unusable."""
    try:
        number = int(seq)
    except (TypeError, ValueError, OverflowError):
        return "", 0
    client = str(client or "")
    if number < 0 or not _HLS_CLIENT_RE.match(client):
        return "", 0
    return client, number


def _refuse_constant(name: str):
    """json.loads accepts Infinity and NaN; nothing here should."""
    raise ValueError(f"{name} is not a number")
DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError, ssl.SSLZeroReturnError)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "script-src 'self' 'wasm-unsafe-eval'; "
        "worker-src 'self' blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'"
    ),
}

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/vtt", ".vtt")
mimetypes.add_type("application/manifest+json", ".webmanifest")


def _viewer_is_unrestricted(viewer: dict | None) -> bool:
    if viewer is None:
        return True
    return (
        bool(viewer.get("allow_all_dirs", True))
        and set(viewer.get("allowed_categories") or ()) >= set(ALL_USER_CATEGORIES)
    )


def _identify_targets(app, body: dict) -> list:
    """Library videos an identify request would rewrite, resolved like the writer does."""
    scope = str(body.get("scope") or "").strip().lower()
    video_id = str(body.get("video_id") or body.get("id") or "")
    if scope == "file" or (scope == "folder" and body.get("dir_index") in (None, "")):
        anchor = app.library.get(video_id) if video_id else None
        if anchor is None:
            return []
        if scope == "file":
            return [anchor]
        dir_index, folder = anchor.dir_index, anchor.folder
    elif scope == "folder":
        try:
            dir_index = int(body.get("dir_index"))
        except (TypeError, ValueError):
            return []
        folder = str(body.get("folder") or "").strip().strip("/\\")
    else:
        return []
    if not folder:
        return []
    return [v for v in app.library.videos if v.dir_index == dir_index and v.folder == folder]


def _user_allows_video(app, viewer: dict | None, video) -> bool:
    if viewer is None or video is None:
        return True
    cats = viewer.get("allowed_categories")
    if cats is not None:
        cat = (getattr(video, "category", "") or "unrecognized").lower()
        if cat not in cats:
            return False
    if viewer.get("allow_all_dirs", True):
        return True
    allowed = viewer.get("allowed_roots") or []
    if not allowed:
        return False
    allowed_set: set[str] = set()
    for root in allowed:
        raw = str(root or "").strip()
        if not raw:
            continue
        allowed_set.add(os.path.normcase(raw.rstrip("/\\")))
        try:
            allowed_set.add(os.path.normcase(str(Path(raw).resolve())))
        except OSError:
            pass
    video_roots: set[str] = set()
    if getattr(video, "root_path", ""):
        video_roots.add(video.root_path)
    media_root = app.media_root(video)
    if media_root is not None:
        video_roots.add(os.path.normcase(str(media_root)))
        try:
            video_roots.add(os.path.normcase(str(media_root.resolve())))
        except OSError:
            pass
    return bool(allowed_set & video_roots)


def _viewer_scope_key(viewer: dict | None) -> str:
    if viewer is None or _viewer_is_unrestricted(viewer):
        return "all"
    roots = ",".join(sorted(str(r) for r in (viewer.get("allowed_roots") or [])))
    cats = ",".join(sorted(str(c) for c in (viewer.get("allowed_categories") or [])))
    return f"u{viewer.get('id', 0)}:{int(bool(viewer.get('allow_all_dirs', True)))}:{roots}:{cats}"


def _build_metadata(config):
    """Online lookups are opt-in: they send your titles to a third party."""
    if not getattr(config, "online_metadata", False):
        return None, None
    providers = MetadataProviders(config.cache_dir,
                                  tmdb_key=getattr(config, "tmdb_api_key", ""),
                                  omdb_key=getattr(config, "omdb_api_key", ""))
    return providers, Enricher(providers, workers=2)


def _build_search_providers(config) -> MetadataProviders:
    """Providers instance used for explicit viewer/admin online searches."""
    return MetadataProviders(
        config.cache_dir,
        tmdb_key=getattr(config, "tmdb_api_key", ""),
        omdb_key=getattr(config, "omdb_api_key", ""),
    )


class Application:
    """Holds every service and maps request paths to handlers."""
    def __init__(self, config):
        self.config = config
        self._config_lock = threading.RLock()
        self.events = EventBroker()
        self._library_reply_lock = threading.Lock()
        self._library_reply_cache: dict[tuple[int, str], tuple] = {}
        self.progress = ProgressStore(config.db_path, config.legacy_db_path)
        self.metadata, self.enricher = _build_metadata(config)
        self.search_providers = self.metadata or _build_search_providers(config)
        self.library = Library(
            config.media_dirs, config.scan_interval,
            metadata=self.metadata, enricher=self.enricher,
            identify=self.progress.identify_media,
            auto_scan=getattr(config, "auto_scan", True),
            save_catalog=self.progress.save_catalog,
            on_scan=lambda count, version: self.events.publish(
                "scan", {"count": count, "version": version}),
        )
        self.library.load_cached(self.progress.load_catalog())
        self.tools = FFmpegTools(
            config.app_dir,
            transcode_slots=config.transcode.max_concurrent,
            thumbnail_slots=config.thumbnail_workers,
            ffmpeg_path=config.ffmpeg_path,
            ffprobe_path=config.ffprobe_path,
        )
        self.music = MusicLibrary(
            config.media_dirs,
            cache_dir=config.cache_dir,
            ffprobe_bin=self.tools.ffprobe or "",
            ffmpeg_bin=self.tools.ffmpeg or "",
        )
        if self.music.has_dirs:
            threading.Thread(target=self.music.scan, name="litejelly-music-scan", daemon=True).start()
        self.books = BookLibrary(config.media_dirs, cache_dir=config.cache_dir)
        if self.books.has_dirs:
            threading.Thread(target=self.books.scan, name="litejelly-books-scan", daemon=True).start()
        self.subtitles = SubtitleService(self.tools, config.cache_dir)
        half_cache = max(16 * 1024 * 1024, (getattr(config, "max_cache_mb", 512) * 1024 * 1024) // 2)
        self.thumbnails = ThumbnailService(
            self.tools, config.cache_dir,
            config.thumbnail_workers,
            max_cache_bytes=half_cache,
            on_ready=self._on_thumbnail_ready,
        )
        self.trickplay = TrickplayService(
            self.tools, config.cache_dir,
            config.trickplay, config.trickplay_interval,
            max_cache_bytes=half_cache,
        )
        image_bytes = max(32 * 1024 * 1024, getattr(config, "image_max_cache_mb", 256) * 1024 * 1024)
        self.images = ImageService(config.cache_dir, max_cache_bytes=image_bytes)
        self.static_dir = config.static_dir.resolve()

        self.sessions = admin_accounts.SessionStore()
        self.throttle = admin_accounts.LoginThrottle()
        self.viewer_throttle = admin_accounts.LoginThrottle()
        self.quick_connect = admin_accounts.QuickConnectStore()
        self.credentials = admin_accounts.load_credentials(config.app_dir)
        self.credentials_damaged = (self.credentials is None
                                    and admin_accounts.credentials_damaged(config.app_dir))
        if self.credentials_damaged:
            log.error("%s exists but cannot be read; admin setup stays closed until "
                      "'python server.py --reset-admin' repairs it",
                      admin_accounts.CREDENTIALS_FILE)
        self.opensubtitles = OpenSubtitles(config.app_dir)
        self._tracker_lock = threading.Lock()
        self._tracker_oauth: dict[str, dict] = {}
        self._tracker_devices: dict[str, dict] = {}
        self.trackers = TrackerSyncWorker(
            self.progress,
            lambda: self.config,
            on_event=lambda ev: self.events.publish("tracker", ev),
        )
        self.extensions = ExtensionManager(self.progress, config)
        self.mdns = MdnsResponder(ip_provider=get_local_ips)
        self.mdns.start(
            server_name=config.server_name,
            port=config.port,
            host=config.host,
            enabled=getattr(config, "mdns_enabled", True),
            scheme="https" if getattr(config, "tls_enabled", False) else "http",
        )
        self._last_rescan: float | None = None
        self.cli_args = None
        self._streams: set = set()
        self._streams_lock = threading.Lock()
        self.playback_diag: deque[dict] = deque(maxlen=50)
        self.playback_diag_lock = threading.Lock()
        self._closing = False
        hls_bytes = max(64 * 1024 * 1024, getattr(config, "hls_max_cache_mb", 1024) * 1024 * 1024)
        self.hls = HlsManager(
            config.cache_dir,
            self.tools,
            max_cache_bytes=hls_bytes,
            track_stream=self.track_stream,
            forget_stream=self.forget_stream,
        )
        if self.enricher is not None:
            self.enricher.on_updated = self._on_enriched

        self.routes = {
            ("GET", "/"): Routes.index,
            ("GET", "/index.html"): Routes.index,
            ("GET", "/favicon.ico"): Routes.favicon,
            ("GET", "/admin"): AdminRoutes.admin_page,
            ("GET", "/admin/"): AdminRoutes.admin_page,
            ("GET", "/user"): AuthRoutes.user_page,
            ("GET", "/user/"): AuthRoutes.user_page,
            ("GET", "/api/config"): Routes.config,
            ("GET", "/api/auth/session"): AuthRoutes.auth_session,
            ("POST", "/api/auth/login"): AuthRoutes.auth_login,
            ("POST", "/api/auth/switch"): AuthRoutes.auth_switch,
            ("POST", "/api/auth/logout"): AuthRoutes.auth_logout,
            ("POST", "/api/auth/profile"): AuthRoutes.auth_profile_update,
            ("POST", "/api/auth/password"): AuthRoutes.auth_password,
            ("POST", "/api/auth/quick-connect"): AuthRoutes.quick_connect_start,
            ("GET", "/api/auth/quick-connect"): AuthRoutes.quick_connect_status,
            ("POST", "/api/auth/quick-connect/approve"): AuthRoutes.quick_connect_approve,
            ("GET", "/api/auth/preferences"): AuthRoutes.preferences_get,
            ("POST", "/api/auth/preferences"): AuthRoutes.preferences_post,
            ("GET", "/api/events"): Routes.events,
            ("GET", "/api/library"): Routes.library,
            ("GET", "/api/library/search"): Routes.library_search,
            ("POST", "/api/library/identify"): Routes.library_identify,
            ("POST", "/api/rescan"): Routes.rescan,
            ("GET", "/api/playback"): Routes.playback,
            ("POST", "/api/playback/diag"): Routes.playback_diag,
            ("GET", "/api/seekpoint"): Routes.seekpoint,
            ("GET", "/api/skip"): Routes.skip,
            ("GET", "/api/thumbnail"): Routes.thumbnail,
            ("GET", "/api/trickplay"): Routes.trickplay,
            ("GET", "/media/trickplay"): Routes.trickplay_sheet,
            ("GET", "/api/artwork"): Routes.artwork,
            ("GET", "/api/image"): Routes.image,
            ("GET", "/api/series"): Routes.series,
            ("GET", "/api/details"): Routes.details,
            ("GET", "/api/subtitle"): Routes.subtitle,
            ("GET", "/api/subtitles"): Routes.subtitle_list,
            ("GET", "/api/subtitle/fonts"): Routes.subtitle_fonts,
            ("GET", "/media/subfont"): Routes.subtitle_font,
            ("POST", "/api/subtitles/upload"): Routes.subtitle_upload,
            ("GET", "/api/subtitles/search"): Routes.subtitle_search,
            ("POST", "/api/subtitles/fetch"): Routes.subtitle_fetch,
            ("GET", "/api/admin/opensubtitles"): AdminRoutes.admin_opensubtitles,
            ("POST", "/api/admin/opensubtitles"): AdminRoutes.admin_opensubtitles_save,
            ("POST", "/api/admin/opensubtitles/test"): AdminRoutes.admin_opensubtitles_test,
            ("GET", "/api/progress"): Routes.progress_get,
            ("POST", "/api/progress"): Routes.progress_post,
            ("POST", "/api/progress/bulk"): Routes.progress_bulk,
            ("GET", "/api/trackers"): TrackerRoutes.trackers_list,
            ("POST", "/api/trackers/connect"): TrackerRoutes.trackers_connect,
            ("POST", "/api/trackers/poll"): TrackerRoutes.trackers_poll,
            ("GET", "/api/trackers/callback"): TrackerRoutes.trackers_callback,
            ("POST", "/api/trackers/disconnect"): TrackerRoutes.trackers_disconnect,
            ("GET", "/api/trackers/search"): TrackerRoutes.trackers_search,
            ("GET", "/api/trackers/sheet"): TrackerRoutes.trackers_sheet,
            ("POST", "/api/trackers/bind"): TrackerRoutes.trackers_bind,
            ("POST", "/api/trackers/entry"): TrackerRoutes.trackers_entry,
            ("POST", "/api/trackers/unbind"): TrackerRoutes.trackers_unbind,
            ("GET", "/api/profiles"): Routes.profiles,
            ("POST", "/api/admin/profiles"): AdminRoutes.admin_profile_create,
            ("POST", "/api/admin/profiles/rename"): AdminRoutes.admin_profile_rename,
            ("POST", "/api/admin/profiles/delete"): AdminRoutes.admin_profile_delete,
            ("GET", "/api/admin/settings"): AdminRoutes.admin_settings_get,
            ("POST", "/api/admin/settings"): AdminRoutes.admin_settings_post,
            ("GET", "/api/admin/settings/export"): AdminRoutes.admin_settings_export,
            ("POST", "/api/admin/settings/import"): AdminRoutes.admin_settings_import,
            ("GET", "/api/admin/backup/export"): AdminRoutes.admin_backup_export,
            ("POST", "/api/admin/backup/import"): AdminRoutes.admin_backup_import,
            ("GET", "/api/admin/updates"): AdminRoutes.admin_updates,
            ("POST", "/api/admin/metadata/clear"): AdminRoutes.admin_metadata_clear,
            ("POST", "/api/admin/metadata/forget"): AdminRoutes.admin_metadata_forget,
            ("POST", "/api/admin/metadata/test"): AdminRoutes.admin_metadata_test,
            ("POST", "/api/admin/providers/check"): AdminRoutes.admin_provider_check,
            ("POST", "/api/admin/hls/clear"): AdminRoutes.admin_hls_clear,
            ("GET", "/api/admin/playback/diag"): AdminRoutes.admin_playback_diag,
            ("POST", "/api/admin/playback/diag/clear"): AdminRoutes.admin_playback_diag_clear,
            ("POST", "/api/admin/images/clear"): AdminRoutes.admin_images_clear,
            ("GET", "/api/admin/library/items"): AdminRoutes.admin_library_items,
            ("POST", "/api/admin/library/identify"): AdminRoutes.admin_library_identify,
            ("GET", "/api/admin/suggestions"): AdminRoutes.admin_suggestions,
            ("POST", "/api/admin/suggestions/resolve"): AdminRoutes.admin_suggestions_resolve,
            ("POST", "/api/admin/encoder/test"): AdminRoutes.admin_encoder_test,
            ("GET", "/api/admin/session"): AdminRoutes.admin_session,
            ("POST", "/api/admin/setup"): AdminRoutes.admin_setup,
            ("POST", "/api/admin/login"): AdminRoutes.admin_login,
            ("POST", "/api/admin/logout"): AdminRoutes.admin_logout,
            ("POST", "/api/admin/password"): AdminRoutes.admin_password,
            ("GET", "/api/admin/browse"): AdminRoutes.admin_browse,
            ("GET", "/api/admin/logs"): AdminRoutes.admin_logs,
            ("POST", "/api/admin/logs/clear"): AdminRoutes.admin_logs_clear,
            ("GET", "/api/admin/users"): AdminRoutes.admin_users_list,
            ("POST", "/api/admin/users"): AdminRoutes.admin_users_create,
            ("POST", "/api/admin/users/update"): AdminRoutes.admin_users_update,
            ("POST", "/api/admin/users/delete"): AdminRoutes.admin_users_delete,
            ("POST", "/api/admin/sessions/revoke"): AdminRoutes.admin_sessions_revoke,
            ("GET", "/extensions"): ExtRoutes.extensions_page,
            ("GET", "/extensions/"): ExtRoutes.extensions_page,
            ("GET", "/api/extensions"): ExtRoutes.sources_list,
            ("GET", "/api/extensions/browse"): ExtRoutes.browse,
            ("GET", "/api/extensions/details"): ExtRoutes.details,
            ("GET", "/api/extensions/global-search"): ExtRoutes.global_search,
            ("GET", "/api/extensions/library"): ExtRoutes.library_get,
            ("POST", "/api/extensions/library"): ExtRoutes.library_post,
            ("POST", "/api/extensions/migrate"): ExtRoutes.migrate,
            ("GET", "/api/extensions/preferences"): ExtRoutes.stream_preferences_get,
            ("POST", "/api/extensions/preferences"): ExtRoutes.stream_preferences_post,
            ("GET", "/media/ext/stream"): ExtRoutes.proxy_stream,
            ("GET", "/media/ext/hls"): ExtRoutes.proxy_hls,
            ("GET", "/media/ext/hls-asset"): ExtRoutes.proxy_hls_asset,
            ("GET", "/media/ext/sub"): ExtRoutes.proxy_sub,
            ("GET", "/media/ext/art"): ExtRoutes.proxy_art,
            ("GET", "/api/admin/extensions"): AdminRoutes.admin_extensions_get,
            ("POST", "/api/admin/extensions/repo"): AdminRoutes.admin_extensions_repo,
            ("POST", "/api/admin/extensions/install"): AdminRoutes.admin_extensions_install,
            ("POST", "/api/admin/extensions/toggle"): AdminRoutes.admin_extensions_toggle,
            ("POST", "/api/admin/extensions/uninstall"): AdminRoutes.admin_extensions_uninstall,
            ("GET", "/media/stream"): Routes.stream,
            ("GET", "/media/transcode"): Routes.transcode,
            ("GET", "/media/hls/session"): Routes.hls_session,
            ("POST", "/api/hls/release"): Routes.hls_release,
            ("GET", "/music"): MusicRoutes.music_page,
            ("GET", "/music/"): MusicRoutes.music_page,
            ("GET", "/api/music/library"): MusicRoutes.library,
            ("GET", "/api/music/cover"): MusicRoutes.cover,
            ("GET", "/api/music/lyrics"): MusicRoutes.lyrics,
            ("GET", "/api/music/playlists"): MusicRoutes.playlists_get,
            ("POST", "/api/music/playlists"): MusicRoutes.playlists_post,
            ("POST", "/api/music/playlists/items"): MusicRoutes.playlist_items_post,
            ("GET", "/api/music/state"): MusicRoutes.state_get,
            ("POST", "/api/music/state"): MusicRoutes.state_post,
            ("GET", "/media/music"): MusicRoutes.stream,
            ("GET", "/books"): BookRoutes.books_page,
            ("GET", "/books/"): BookRoutes.books_page,
            ("GET", "/api/books/library"): BookRoutes.library,
            ("GET", "/api/books/info"): BookRoutes.info,
            ("GET", "/api/books/cover"): BookRoutes.cover,
            ("GET", "/api/books/comic/page"): BookRoutes.comic_page,
            ("GET", "/api/books/epub/chapter"): BookRoutes.epub_chapter,
            ("GET", "/api/books/epub/asset"): BookRoutes.epub_asset,
            ("GET", "/api/books/bookmarks"): BookRoutes.bookmarks_get,
            ("GET", "/media/book/file"): BookRoutes.file,
            ("POST", "/api/books/bookmarks"): BookRoutes.bookmarks_post,
            ("POST", "/api/books/progress"): BookRoutes.progress_post,
        }

    def apply_config(self, new_config) -> None:
        """Swap in a reloaded config and rebuild everything derived from it.

        Rebuilding matters: the ffmpeg tools, subtitle and thumbnail services
        all captured values from the previous config, so replacing only
        ``self.config`` would leave them pointing at the old binaries and
        concurrency limits.
        """
        with self._config_lock:
            if self._closing:
                raise RuntimeError("Server is shutting down")
            # Build everything first, so a failure leaves the running services untouched.
            built = []
            try:
                tools = FFmpegTools(
                    new_config.app_dir,
                    transcode_slots=new_config.transcode.max_concurrent,
                    thumbnail_slots=new_config.thumbnail_workers,
                    ffmpeg_path=new_config.ffmpeg_path,
                    ffprobe_path=new_config.ffprobe_path,
                )
                built.append(tools.close)
                metadata, enricher = _build_metadata(new_config)
                search_providers = metadata or _build_search_providers(new_config)
                if enricher is not None:
                    built.append(enricher.stop)
                    enricher.on_updated = self._on_enriched
                subtitles = SubtitleService(tools, new_config.cache_dir)
                half_cache = max(
                    16 * 1024 * 1024,
                    (getattr(new_config, "max_cache_mb", 512) * 1024 * 1024) // 2,
                )
                thumbnails = ThumbnailService(
                    tools, new_config.cache_dir,
                    new_config.thumbnail_workers,
                    max_cache_bytes=half_cache,
                    on_ready=self._on_thumbnail_ready,
                )
                built.append(thumbnails.close)
                trickplay = TrickplayService(
                    tools, new_config.cache_dir,
                    new_config.trickplay,
                    new_config.trickplay_interval,
                    max_cache_bytes=half_cache,
                )
                built.append(trickplay.close)
                static_dir = new_config.static_dir.resolve()
            except BaseException:
                for close in reversed(built):
                    close()
                raise

            old_tools = self.tools
            old_thumbnails = self.thumbnails
            old_trickplay = self.trickplay
            old_enricher = self.enricher
            tools.transcode_sem = old_tools.transcode_sem
            tools.transcode_sem.resize(new_config.transcode.max_concurrent)
            self.config = new_config
            self.extensions.config = new_config
            self.mdns.reconfigure(
                server_name=new_config.server_name,
                port=new_config.port,
                host=new_config.host,
                enabled=getattr(new_config, "mdns_enabled", True),
                scheme="https" if getattr(new_config, "tls_enabled", False) else "http",
            )
            self.tools = tools
            self.metadata = metadata
            self.search_providers = search_providers
            self.enricher = enricher
            self.subtitles = subtitles
            self.thumbnails = thumbnails
            self.trickplay = trickplay
            self.static_dir = static_dir
            image_bytes = max(32 * 1024 * 1024, getattr(new_config, "image_max_cache_mb", 256) * 1024 * 1024)
            self.images.cache_dir = new_config.cache_dir / "images"
            self.images.update_quota(image_bytes)
            hls_bytes = max(64 * 1024 * 1024, getattr(new_config, "hls_max_cache_mb", 1024) * 1024 * 1024)
            self.hls.tools = tools
            self.hls.hls_dir = new_config.cache_dir / "hls"
            self.hls.update_quota(hls_bytes)
            self.library.metadata = metadata
            self.library.enricher = enricher
            old_thumbnails.close()
            old_trickplay.close()
            if old_enricher is not None:
                old_enricher.stop()
            old_tools.close()
            self.library.set_media_dirs(
                new_config.media_dirs,
                new_config.scan_interval,
                auto_scan=getattr(new_config, "auto_scan", True),
            )
            self.music.reconfigure(
                new_config.media_dirs,
                cache_dir=new_config.cache_dir,
                ffprobe_bin=tools.ffprobe or "",
                ffmpeg_bin=tools.ffmpeg or "",
            )
            if self.music.has_dirs:
                threading.Thread(target=self.music.scan, name="litejelly-music-scan", daemon=True).start()
            self.books.reconfigure(new_config.media_dirs, cache_dir=new_config.cache_dir)
            if self.books.has_dirs:
                threading.Thread(target=self.books.scan, name="litejelly-books-scan", daemon=True).start()

        # Verbosity applies to the live handlers; the file settings only take
        # effect on restart because reopening the file would lose buffered lines.
        log_setup.set_verbosity(new_config.log_verbosity, new_config.log_to_console)

    def viewer_auth_required(self) -> bool:
        """True when User Mode is enabled and at least one account exists."""
        if not getattr(self.config, "require_viewer_login", True):
            return False
        return self.credentials is not None or self.progress.has_users()

    def user_allows_video(self, viewer: dict | None, video) -> bool:
        """True when ``viewer`` may access ``video`` under folder/category rules."""
        return _user_allows_video(self, viewer, video)

    def resolve_video(self, query: dict, viewer: dict | None = None):
        """Look up a video by opaque id and return (video, absolute_path)."""
        video_id = query.get("id", [""])[0]
        if not video_id:
            return None, None
        video = self.library.get(video_id)
        if video is None or not _user_allows_video(self, viewer, video):
            return None, None
        path = self.library.absolute_path(video)
        if path is None or not path.is_file():
            return video, None
        return video, path

    def media_root(self, video) -> Path | None:
        """The configured folder a video was found under."""
        return self.library.root_for(video)

    def rescan_cooldown_remaining(self) -> float:
        """Return remaining seconds before another public rescan is allowed."""
        if not self._last_rescan:
            return 0.0
        return max(0.0, RESCAN_COOLDOWN - (time.monotonic() - self._last_rescan))

    def note_rescan(self) -> None:
        self._last_rescan = time.monotonic()

    def track_stream(self, process) -> bool:
        """Register a spawned stream unless shutdown has already taken ownership."""
        with self._streams_lock:
            if self._closing:
                return False
            self._streams.add(process)
            return True

    def forget_stream(self, process) -> None:
        with self._streams_lock:
            self._streams.discard(process)

    def _on_enriched(self) -> None:
        self.events.publish("enrichment", {"ts": time.time()})
        self.library.request_scan(force=True)

    def _on_thumbnail_ready(self, video_path: Path) -> None:
        self.events.publish("thumbnail", {"name": video_path.name})

    def shutdown(self) -> None:
        """Reject new streams before cancelling background work and closing storage."""
        with self._config_lock, self._streams_lock:
            if self._closing:
                return
            self._closing = True
            live = list(self._streams)
            self._streams.clear()
        self.events.close()
        self.tools.transcode_sem.close()
        for process in live:
            streaming.terminate_process(process)
        self.tools.close()
        self.library.stop()
        if self.enricher is not None:
            self.enricher.stop()
        self.thumbnails.close()
        self.trickplay.close()
        self.hls.close()
        self.mdns.stop()
        self.trackers.stop()
        self.progress.close()


class Routes:
    """Request handlers. Each receives the active RequestHandler and query dict."""

    @staticmethod
    def index(h, query):
        h.serve_static_file(h.app.static_dir / "index.html")

    @staticmethod
    def favicon(h, query):
        icon = h.app.static_dir / "favicon.svg"
        if icon.is_file():
            h.serve_static_file(icon)
        else:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No favicon")

    @staticmethod
    def config(h, query):
        payload = h.app.config.to_public_dict()
        payload.update({
            "ffmpeg_available": h.app.tools.available,
            "ffprobe_available": h.app.tools.can_probe,
            "media_dir_count": len(h.app.config.media_dirs),
            "allow_viewer_identify": bool(getattr(h.app.config, "allow_viewer_identify", True)),
            "has_music": bool(h.app.music.has_dirs),
            "has_books": bool(h.app.books.has_dirs),
            "require_viewer_login": bool(getattr(h.app.config, "require_viewer_login", True)),
            "viewer_auth_required": h.app.viewer_auth_required(),
            "is_admin": h.is_admin(),
        })
        h.send_json(payload)

    @staticmethod
    def _profile(h, value, viewer: dict | None = None) -> int | None:
        return h.resolve_profile(value, viewer=viewer)

    @staticmethod
    def profiles(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        store = h.app.progress
        if viewer is not None:
            h.send_json({
                "profiles": [{"id": int(viewer["profile_id"]), "name": viewer["display_name"]}],
                "default": int(viewer["profile_id"]),
                "locked": True,
            })
            return
        h.send_json({
            "profiles": store.list_profiles(),
            "default": store.default_profile(),
            "locked": False,
        })

    @staticmethod
    def events(h, query):
        """Lightweight Server-Sent Events stream for scan/enrichment/thumbnail updates."""
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        q = h.app.events.subscribe()
        if q is None:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "Too many event listeners")
            return
        h.close_connection = True
        h.begin_response(HTTPStatus.OK, {
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "Connection": "close",
            "X-Accel-Buffering": "no",
        })
        if getattr(h, "_head_only", False):
            h.app.events.unsubscribe(q)
            return
        try:
            h.write_body(b": connected\n\n")
            h.wfile.flush()
            while True:
                try:
                    item = q.get(timeout=15.0)
                except queue.Empty:
                    if not h.write_body(b": ping\n\n"):
                        break
                    h.wfile.flush()
                    continue
                if item is None:
                    break
                event_type, data = item
                msg = (f"event: {event_type}\ndata: "
                       f"{json.dumps(data, ensure_ascii=False, allow_nan=False)}\n\n").encode("utf-8")
                if not h.write_body(msg):
                    break
                h.wfile.flush()
        except (OSError, ValueError):
            pass
        finally:
            h.app.events.unsubscribe(q)

    @staticmethod
    def library(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        app = h.app
        lib_ver = app.library.version
        prog_ver = app.progress.progress_version
        ff_flag = 1 if app.tools.available else 0
        scope_key = _viewer_scope_key(viewer)
        scope_hash = hashlib.sha1(scope_key.encode("utf-8")).hexdigest()[:8]
        key = (lib_ver, prog_ver, ff_flag)
        cache_key = (profile, scope_key)
        etag = f'W/"{lib_ver}-{prog_ver}-{profile}-{scope_hash}-{ff_flag}"'
        if h.headers.get("If-None-Match") == etag:
            h.begin_response(HTTPStatus.NOT_MODIFIED, {"ETag": etag, "Cache-Control": "no-cache"})
            return

        with app._library_reply_lock:
            cached = app._library_reply_cache.get(cache_key)
        if cached is not None and cached[0] == key:
            plain, gz = cached[1], cached[2]
        else:
            if _viewer_is_unrestricted(viewer):
                entries = app.library.videos
                listing = app.library.listing()
            else:
                entries = [v for v in app.library.videos if _user_allows_video(app, viewer, v)]
                listing = [v.to_dict() for v in entries]
            progress = app.progress.all(profile)
            if not _viewer_is_unrestricted(viewer):
                allowed_ids = {v.id for v in entries}
                progress = {vid: row for vid, row in progress.items() if vid in allowed_ids}
            payload = {
                "videos": listing,
                "progress": progress,
                "continue_watching": build_continue_watching(entries, progress),
                "status": app.library.status,
                "ffmpeg_available": bool(ff_flag),
            }
            plain = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            gz = gzip.compress(plain, compresslevel=1) if len(plain) >= GZIP_MIN_BYTES else None
            with app._library_reply_lock:
                if len(app._library_reply_cache) > 32:
                    app._library_reply_cache.clear()
                app._library_reply_cache[cache_key] = (key, plain, gz)

        extra = {"ETag": etag}
        body = plain
        if gz is not None:
            extra["Vary"] = "Accept-Encoding"
            if _accepts_gzip(h.headers.get("Accept-Encoding")):
                body = gz
                extra["Content-Encoding"] = "gzip"
        h.send_bytes(body, "application/json; charset=utf-8", cache_control="no-cache", extra=extra)

    @staticmethod
    def rescan(h, query):
        if h.cross_site_write():
            return
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        # A forced rescan walks every media folder, so it cannot be free to
        # ask for: without this one page could keep the disk busy for ever.
        wait = app.rescan_cooldown_remaining()
        if wait > 0 and not h.is_admin():
            h.send_api_error(HTTPStatus.TOO_MANY_REQUESTS,
                             f"A rescan just ran. Try again in {wait:.0f}s.",
                             extra={"Retry-After": str(int(wait) + 1)})
            return
        # Forced: the button says rescan, so it should not quietly do nothing
        # when the folder fingerprint happens to be unchanged.
        app.note_rescan()
        app.library.request_scan(force=True)
        if app.music.has_dirs:
            threading.Thread(target=app.music.scan, name="litejelly-music-scan", daemon=True).start()
        if app.books.has_dirs:
            threading.Thread(target=app.books.scan, name="litejelly-books-scan", daemon=True).start()
        h.send_json({"ok": True, "status": app.library.status})

    @staticmethod
    def progress_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        video_id = query.get("id", [""])[0]
        if video_id:
            if video_id.startswith("ext:"):
                idx = h.app.progress.get_ext_episode_index(video_id)
                if idx is None or not h.app.progress.user_can_access_extension(profile, idx["ext_id"]):
                    h.send_json({})
                    return
                h.send_json(h.app.progress.get_ext_progress(profile, video_id) or {})
                return
            video = h.app.library.get(video_id)
            if video is not None and not _user_allows_video(h.app, viewer, video):
                h.send_json({})
                return
            h.send_json(h.app.progress.get(video_id, profile) or {})
        else:
            all_prog = h.app.progress.all(profile)
            if not _viewer_is_unrestricted(viewer):
                allowed_ids = {v.id for v in h.app.library.videos if _user_allows_video(h.app, viewer, v)}
                all_prog = {vid: row for vid, row in all_prog.items() if vid in allowed_ids}
            h.send_json({"progress": all_prog})

    @staticmethod
    def progress_post(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        video_id = str(body.get("id") or "")
        is_ext = video_id.startswith("ext:")
        video = None if is_ext else (h.app.library.get(video_id) if video_id else None)
        ext_idx = h.app.progress.get_ext_episode_index(video_id) if is_ext else None
        if not video_id or (not is_ext and (video is None or not _user_allows_video(h.app, viewer, video))):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown video id")
            return
        if is_ext and ext_idx is None:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown extension episode id")
            return
        try:
            position = float(body.get("position", 0))
            duration = float(body.get("duration", 0))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "position/duration must be numbers")
            return
        if not (math.isfinite(position) and math.isfinite(duration)):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "position/duration must be finite")
            return
        finished = body.get("finished")
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        if is_ext and ext_idx is not None:
            try:
                h.app.extensions.require_profile_access(profile, ext_idx["ext_id"])
            except ExtensionAccessError as exc:
                h.send_api_error(HTTPStatus.FORBIDDEN, str(exc))
                return
            item_key = ext_idx.get("item_key") or f"ext:{ext_idx['ext_id']}:{ext_idx['item_id']}"
            saved = h.app.progress.upsert_ext_progress(
                profile,
                ext_item_key=item_key,
                episode_id=ext_idx["episode_id"],
                video_id=video_id,
                position=position,
                duration=duration,
                finished=bool(finished) if finished is not None else False,
                title=ext_idx.get("title") or "",
                series_title=ext_idx.get("series_title") or "",
                season=int(ext_idx.get("season") or 1),
                episode=float(ext_idx.get("episode") or 0.0),
            )
            proxy_video = SimpleNamespace(
                id=video_id,
                series_id=item_key,
                series_title=ext_idx.get("series_title") or "",
                title=ext_idx.get("title") or "",
                category="anime",
                season=int(ext_idx.get("season") or 1),
                episode=float(ext_idx.get("episode") or 1),
                mal_id=None,
                year=None,
                meta={},
            )
            h.app.trackers.record_progress(
                profile, proxy_video, saved["position"], saved["duration"], finished=saved["finished"],
            )
            h.send_json({"ok": True, **saved})
            return
        saved = h.app.progress.save(
            video_id, position, duration,
            bool(finished) if finished is not None else None,
            profile=profile,
        )
        h.app.trackers.record_progress(
            profile, video, saved["position"], saved["duration"], finished=saved["finished"],
        )
        h.send_json({"ok": True, **saved})

    @staticmethod
    def progress_bulk(h, query):
        """Mark many local videos watched or unwatched at once (a season, a show)."""
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        items = body.get("items")
        if not isinstance(items, list) or not items or len(items) > BULK_PROGRESS_LIMIT:
            h.send_api_error(HTTPStatus.BAD_REQUEST,
                             f"items must list 1-{BULK_PROGRESS_LIMIT} videos")
            return
        finished = bool(body.get("finished"))
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        updated = []
        for item in items:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "")
            try:
                duration = float(item.get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0.0
            if not math.isfinite(duration) or duration < 0:
                duration = 0.0
            if vid.startswith("ext:"):
                ext_idx = h.app.progress.get_ext_episode_index(vid)
                if ext_idx is None:
                    continue
                try:
                    h.app.extensions.require_profile_access(profile, ext_idx["ext_id"])
                except ExtensionAccessError:
                    continue
                eff_dur = duration or float(ext_idx.get("duration") or 0.0)
                item_key = ext_idx.get("item_key") or f"ext:{ext_idx['ext_id']}:{ext_idx['item_id']}"
                saved = h.app.progress.upsert_ext_progress(
                    profile,
                    ext_item_key=item_key,
                    episode_id=ext_idx["episode_id"],
                    video_id=vid,
                    position=eff_dur if finished else 0.0,
                    duration=eff_dur,
                    finished=finished,
                    title=ext_idx.get("title") or "",
                    series_title=ext_idx.get("series_title") or "",
                    season=int(ext_idx.get("season") or 1),
                    episode=float(ext_idx.get("episode") or 0.0),
                )
                proxy_video = SimpleNamespace(
                    id=vid,
                    series_id=item_key,
                    series_title=ext_idx.get("series_title") or "",
                    title=ext_idx.get("title") or "",
                    category="anime",
                    season=int(ext_idx.get("season") or 1),
                    episode=float(ext_idx.get("episode") or 1),
                    mal_id=None,
                    year=None,
                    meta={},
                )
                h.app.trackers.record_progress(
                    profile, proxy_video, saved["position"], saved["duration"], finished=saved["finished"])
                updated.append(vid)
                continue
            video = h.app.library.get(vid)
            if video is None or not _user_allows_video(h.app, viewer, video):
                continue
            saved = h.app.progress.save(
                video.id, duration if finished else 0.0, duration, finished, profile=profile)
            h.app.trackers.record_progress(
                profile, video, saved["position"], saved["duration"], finished=saved["finished"])
            updated.append(video.id)
        h.send_json({"ok": True, "updated": updated, "finished": finished})

    @staticmethod
    def playback(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        raw_id = query.get("id", [""])[0]
        if raw_id.startswith("ext:"):
            try:
                ext_payload = playback.build_extension_payload(
                    h.app.extensions, profile, raw_id, query, h.app.progress,
                )
                enrich_extension_playback_payload(h.app, ext_payload)
                h.send_json(ext_payload)
            except ExtensionAccessError as exc:
                h.send_api_error(HTTPStatus.FORBIDDEN, str(exc))
            except ExtensionDependencyError as exc:
                h.send_api_error(
                    HTTPStatus.FAILED_DEPENDENCY,
                    str(exc),
                    extra={"package": exc.package, "install_hint": exc.install_hint},
                )
            except KeyError as exc:
                h.send_api_error(HTTPStatus.NOT_FOUND, str(exc).strip("'"))
            except Exception as exc:
                h.send_api_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if video is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        if path is None:
            h.send_api_error(HTTPStatus.GONE, "File is no longer on disk")
            return

        app = h.app
        payload = playback.build_payload(app.tools, app.config, video, path, query)
        visible_videos = (
            app.library.videos if _viewer_is_unrestricted(viewer)
            else [v for v in app.library.videos if _user_allows_video(app, viewer, v)]
        )
        h.send_json({
            **payload,
            "resume": app.progress.get(video.id, profile) or {},
            "next_id": (following.id if (following := next_episode(visible_videos, video))
                        else ""),
            "prev_id": (earlier.id if (earlier := previous_episode(visible_videos, video))
                        else ""),
            **playback.skip_payload(*playback.skip_segments(
                app.tools, app.metadata, app.enricher, video, path, payload["duration"])),
        })

    @staticmethod
    def playback_diag(h, query):
        """Record a bounded, PII-free playback fallback summary in memory."""
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if not isinstance(body, dict):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Expected JSON object")
            return
        allowed_modes = {"", "hls", "mse", "classic", "direct", "transcode", "remux", "failed"}
        from_mode = str(body.get("from_mode") or "")[:24].lower()
        to_mode = str(body.get("to_mode") or "")[:24].lower()
        if from_mode not in allowed_modes or to_mode not in allowed_modes:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Invalid playback mode")
            return
        try:
            resume_sec = float(body.get("resume_sec") or 0.0)
        except (TypeError, ValueError):
            resume_sec = 0.0
        if not math.isfinite(resume_sec) or resume_sec < 0:
            resume_sec = 0.0
        entry = {
            "at": int(time.time()),
            "from_mode": from_mode,
            "to_mode": to_mode,
            "reason": str(body.get("reason") or "")[:120],
            "codec": str(body.get("codec") or "")[:32],
            "resume_sec": round(min(resume_sec, 86400.0), 1),
        }
        with h.app.playback_diag_lock:
            h.app.playback_diag.append(entry)
        h.send_json({"ok": True})

    @staticmethod
    def skip(h, query):
        """Re-ask for skip times once a queued lookup has had time to land.

        Playback must not wait on a third party, so the first answer can be
        empty while the lookup is still in flight.
        """
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        duration = app.tools.probe(path).duration
        if app.metadata is None:
            h.send_json(playback.skip_payload([], False))
            return
        h.send_json(playback.skip_payload(*playback.cached_skip(app.metadata, video, duration)))

    @staticmethod
    def seekpoint(h, query):
        """Where a restarted stream will really begin for a given seek target."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        target = _query_seconds(h, query, "t")
        if target is None:
            return

        h.send_json(playback.seek_payload(app.tools, app.config, path, query, target))

    @staticmethod
    def stream(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        h.serve_file_range(path)

    @staticmethod
    def transcode(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        if not app.tools.available:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is not available")
            return

        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        start = _query_seconds(h, query, "ss")
        if start is None:
            return

        cmd, label = playback.build_stream(app.tools, app.config, video, path, query, start)
        app.hls.reclaim_if_full()
        h.pump_process(cmd, label=label)

    @staticmethod
    def hls_session(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        if not getattr(app.config, "hls_enabled", True):
            h.send_api_error(HTTPStatus.NOT_FOUND, "HLS streaming is disabled")
            return
        if not app.tools.available:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is not available")
            return

        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        start = _query_seconds(h, query, "ss") if "ss" in query else 0.0
        if start is None:
            return
        anchor = _query_seconds(h, query, "anchor") if "anchor" in query else start
        if anchor is None:
            return

        stream_key, info, quality, audio_index, audio_mode, plan, burn_index, delay_ms = (
            playback.hls_stream_key(app.tools, app.config, video, path, query)
        )
        client, seq = _hls_client(query.get("client", [""])[0], query.get("seq", [""])[0])
        caps = playback.caps_from_query(query)
        try:
            sess = app.hls.ensure_session(
                video.id, stream_key, anchor,
                lambda out_dir: app.tools.build_hls_command(
                    path, plan, app.config.transcode, out_dir, start=start,
                    burn_subtitle_index=burn_index, quality=quality,
                    audio_delay_ms=delay_ms, info=info,
                    audio_index=audio_index, audio_mode=audio_mode,
                    caps=caps,
                ),
                client=client, seq=seq,
            )
        except HlsSupersededError as exc:
            h.send_api_error(HTTPStatus.CONFLICT, str(exc))
            return
        except RuntimeError as exc:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
            return

        sess, playlist = app.hls.wait_playlist(sess.run_id, timeout=15.0)
        if sess is None or playlist is None:
            msg = (sess.error if sess and sess.error else "HLS stream timed out")
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, msg)
            return

        h.send_json({
            "ok": True,
            "run_id": sess.run_id,
            "anchor": sess.anchor,
            "playlist_url": f"/media/hls/{sess.run_id}/stream.m3u8",
            "video_start_pts": sess.video_start_pts,
            "audio_start_pts": sess.audio_start_pts,
            "av_delta_ms": sess.av_delta_ms,
        })

    @staticmethod
    def hls_release(h, query):
        """A player has left its HLS stream, so the encoder need not keep its slot."""
        if h.cross_site_write():
            return
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        client, seq = _hls_client(body.get("client"), body.get("seq"))
        if client:
            h.app.hls.release(client, seq)
        h.send_json({"ok": True})

    @staticmethod
    def hls_asset(h, path: str, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        parts = path.strip("/").split("/")
        # Expected: ["media", "hls", "<run_id>", "<filename>"]
        if len(parts) != 4:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        run_id, filename = parts[2], parts[3]
        app = h.app
        sess = app.hls.get_session(run_id)
        if sess is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "HLS session not found")
            return
        video, _ = app.resolve_video({"id": [sess.video_id]}, viewer=viewer)
        if video is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        if filename == "stream.m3u8":
            _, playlist = app.hls.wait_playlist(run_id, timeout=10.0)
            if playlist is None:
                if sess.failed or (sess.done and not sess.complete):
                    h.send_api_error(HTTPStatus.GONE, "HLS session ended early")
                else:
                    h.send_api_error(HTTPStatus.NOT_FOUND, "Playlist not ready")
                return
            h.send_bytes(
                playlist.encode("utf-8"),
                "application/vnd.apple.mpegurl",
                cache_control="no-store",
            )
            return

        _, target = app.hls.wait_file(run_id, filename, timeout=15.0)
        if target is None:
            if sess.failed or (sess.done and not sess.complete):
                h.send_api_error(HTTPStatus.GONE, "HLS session ended early")
            else:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Segment not found")
            return
        h.serve_static_file(
            target,
            cache_control="public, max-age=3600",
            content_type="video/mp4",
        )

    @staticmethod
    def _serve_image_variant(h, target: Path, query, default_content_type: str | None = None):
        raw_width = query.get("w", [""])[0]
        if raw_width and getattr(h.app, "images", None) is not None:
            fmt = query.get("fmt", ["webp"])[0]
            resized = h.app.images.resize_for(target, raw_width, fmt=fmt)
            if resized is not None:
                resized_path, mime = resized
                h.serve_static_file(resized_path, cache_control="public, max-age=604800",
                                    content_type=mime)
                return
        if default_content_type:
            h.serve_static_file(target, cache_control="public, max-age=604800",
                                content_type=default_content_type)
        else:
            h.serve_static_file(target, cache_control="public, max-age=604800")

    @staticmethod
    def thumbnail(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        thumb = h.app.thumbnails.cached(path)
        if thumb is not None:
            Routes._serve_image_variant(h, thumb, query, default_content_type="image/jpeg")
            return

        # Not ready: queue it and answer at once. Blocking here would pin one of
        # the few connections a TV browser has while ffmpeg works.
        if h.app.thumbnails.request(path):
            h.send_json({"status": "generating"}, status=HTTPStatus.ACCEPTED)
        else:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No thumbnail available")

    @staticmethod
    def trickplay(h, query):
        """Where the scrub previews for a video are, building one if needed."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        if not app.trickplay.enabled:
            h.send_json({"status": "off"})
            return

        sheet = app.trickplay.cached(path)
        if sheet is not None:
            payload = sheet.to_dict()
            # The key is in the URL, so a rebuilt sheet is a different address
            # and the old one can be cached hard.
            payload["url"] = ("/media/trickplay?"
                              + urllib.parse.urlencode({"id": video.id, "k": sheet.key}))
            payload["status"] = "ready"
            h.send_json(payload)
            return

        duration = app.tools.probe(path).duration
        queued = app.trickplay.request(path, duration)
        h.send_json({"status": "building" if queued else "unavailable"},
                    status=HTTPStatus.ACCEPTED if queued else HTTPStatus.OK)

    @staticmethod
    def trickplay_sheet(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, path = app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        requested = query.get("k", [""])[0]
        # Recomputed rather than trusted: the key names a file in the cache.
        if requested != app.trickplay.key_for(path):
            h.send_api_error(HTTPStatus.NOT_FOUND, "No preview sheet")
            return
        target = app.trickplay.sheet_path(requested)
        if target is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No preview sheet")
            return
        h.serve_static_file(target, cache_control="public, max-age=604800",
                            content_type="image/jpeg")

    @staticmethod
    def artwork(h, query):
        """Serve a poster or backdrop found next to the media."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if video is None or path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        kind = query.get("kind", ["poster"])[0]
        source = video.backdrop_path if kind == "backdrop" else video.poster_path
        if not source:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No artwork")
            return

        # The path came from a scan, but a symlinked image could still point
        # outside the library, so check containment rather than trusting it.
        # Downloaded artwork lives in the cache, which is equally trusted.
        target = Path(source)
        roots = [h.app.config.cache_dir]
        media_root = h.app.media_root(video)
        if media_root is not None:
            roots.append(media_root)
        if not any(is_within(root, target) for root in roots) or not target.is_file():
            log.warning("Refusing artwork outside the media and cache folders: %s",
                        source)
            h.send_api_error(HTTPStatus.NOT_FOUND, "No artwork")
            return

        Routes._serve_image_variant(h, target, query)

    @staticmethod
    def series(h, query):
        """Everything the series page needs, in one request.

        Fetching a plot per episode would mean one request per row, so the
        whole season's text, the cast and the artwork all come back together.
        """
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        series_id = query.get("id", [""])[0]
        episodes = [v for v in app.library.videos
                    if v.series_id == series_id and _user_allows_video(app, viewer, v)]
        if not episodes:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Series not found")
            return

        episodes.sort(key=episode_order)
        first = episodes[0]
        meta = first.meta or {}

        info = None
        if app.metadata is not None:
            info = app.metadata.cached_series(first.title,
                                              first.category == "anime")

        cast = []
        for member in (info.cast if info else []):
            digest = artwork_digest(member.get("image") or "")
            if member.get("image") and app.metadata.cached_image(digest) is None:
                digest = ""
            cast.append({"name": member.get("name", ""),
                         "character": member.get("character", ""),
                         "image": digest})

        progress = app.progress.all(profile)
        h.send_json({
            "id": series_id,
            "title": (info.title if info and info.title else first.title),
            "category": first.category,
            "plot": meta.get("series_plot") or meta.get("plot") or "",
            "genres": meta.get("genres") or (info.genres if info else []),
            "rating": first.rating,
            "imdb_rating": first.imdb_rating,
            # An episode carries no year of its own; the show does.
            "year": first.year or (info.year if info else None),
            "poster_id": first.id if first.has_poster else "",
            "backdrop_id": next((v.id for v in episodes if v.backdrop_path), ""),
            "cast": cast,
            "episodes": [Routes._episode_row(video, progress.get(video.id) or {})
                         for video in episodes],
        })

    @staticmethod
    def _episode_row(video, progress):
        meta = video.meta or {}
        return {
            "id": video.id,
            "season": video.season,
            "episode": video.episode,
            "title": video.episode_title or "",
            "plot": meta.get("plot") or "",
            "aired": meta.get("aired") or "",
            "runtime": meta.get("runtime"),
            "rating": video.rating,
            "position": progress.get("position") or 0,
            "duration": progress.get("duration") or 0,
            "finished": bool(progress.get("finished")),
            "updated_at": progress.get("updated_at") or 0,
        }

    @staticmethod
    def library_search(h, query):
        """Search TMDb/TVmaze/AniList candidates for Identify without exposing API keys."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        is_admin = h.is_admin()
        if not getattr(app.config, "allow_viewer_identify", True) and not is_admin:
            h.send_api_error(HTTPStatus.FORBIDDEN, "Viewer identification is disabled")
            return
        video_id = (query.get("video_id", [""])[0] or "").strip()
        if video_id:
            video = app.library.get(video_id)
            if video is None or not _user_allows_video(app, viewer, video):
                h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
                return
        q = (query.get("q", [""])[0] or "").strip()[:300]
        if not q:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Search query is required")
            return
        kind = (query.get("kind", ["movies"])[0] or "movies").strip().lower()
        if kind not in VALID_CATEGORIES:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Kind must be movies, shows, or anime")
            return

        providers = app.search_providers or app.metadata
        if providers is None:
            h.send_json({"ok": True, "results": [], "needs_key": False, "message": ""})
            return
        outcome = providers.search_candidates(q, kind)
        results = []
        previewed = 0
        for row in outcome.get("results") or []:
            item = dict(row)
            poster_url = str(item.get("poster_url") or "")
            preview_url = ""
            if poster_url and previewed < 6:
                previewed += 1
                cached = providers.artwork(poster_url)
                if cached is not None:
                    preview_url = f"/api/image?h={artwork_digest(poster_url)}"
            item["preview_url"] = preview_url
            results.append(item)
        h.send_json({
            "ok": True,
            "results": results,
            "needs_key": bool(outcome.get("needs_key")),
            "message": str(outcome.get("message") or ""),
        })

    @staticmethod
    def library_identify(h, query):
        """Allow viewers to identify unrecognized items (or admins to identify any)."""
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        is_admin = h.is_admin()
        if not getattr(app.config, "allow_viewer_identify", True) and not is_admin:
            h.send_api_error(HTTPStatus.FORBIDDEN, "Viewer identification is disabled")
            return
        body = h.read_json_body()
        if body is None:
            return
        if not is_admin:
            targets = _identify_targets(app, body)
            # One uniform answer so restricted viewers cannot probe hidden folders.
            if not targets or not all(_user_allows_video(app, viewer, v) for v in targets):
                h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
                return
            if any(v.category != "unrecognized" for v in targets):
                scope = str(body.get("scope") or "").strip().lower()
                kind = str(body.get("kind") or "").strip().lower()
                title = str(body.get("title") or "").strip()[:300]
                if scope not in ("folder", "file"):
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Scope must be 'folder' or 'file'")
                    return
                if kind not in ("movies", "shows", "anime"):
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Kind must be movies, shows, or anime")
                    return
                if not title:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Title is required")
                    return
                year_val = None
                if body.get("year") not in (None, ""):
                    try:
                        parsed_year = int(body["year"])
                        if 1800 <= parsed_year <= 2200:
                            year_val = parsed_year
                        else:
                            raise ValueError
                    except (TypeError, ValueError):
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "Year must be between 1800 and 2200")
                        return
                poster_url = str(body.get("poster_url") or "").strip()
                backdrop_url = str(body.get("backdrop_url") or "").strip()
                if poster_url and not poster_url.startswith("https://"):
                    poster_url = ""
                if backdrop_url and not backdrop_url.startswith("https://"):
                    backdrop_url = ""
                anchor = targets[0]
                profile = Routes._profile(h, body.get("profile"), viewer=viewer)
                if profile is None:
                    return
                submitter = str(
                    (viewer or {}).get("display_name")
                    or (viewer or {}).get("username")
                    or "Viewer"
                )
                saved = app.progress.create_identify_suggestion(
                    profile,
                    submitted_by=submitter,
                    video_id=anchor.id,
                    dir_index=anchor.dir_index,
                    folder=anchor.folder or "",
                    scope=scope,
                    current_title=getattr(anchor, "series_title", "") or anchor.title or anchor.name or "",
                    current_kind=anchor.category or "",
                    current_year=anchor.year,
                    suggested_title=title,
                    suggested_kind=kind,
                    suggested_year=year_val,
                    poster_url=poster_url,
                    backdrop_url=backdrop_url,
                    note=str(body.get("note") or "").strip(),
                )
                h.send_json({
                    "ok": True,
                    "queued": True,
                    "suggestion": saved,
                    "message": "Edit submitted for admin approval",
                }, status=HTTPStatus.ACCEPTED)
                return
            wait = app.rescan_cooldown_remaining()
            if wait > 0:
                h.send_api_error(HTTPStatus.TOO_MANY_REQUESTS,
                                 f"Please wait {int(wait) + 1}s before identifying again")
                return
        status, err, result = apply_library_identify(
            app, body, require_unrecognized=not is_admin)
        if result is None:
            h.send_api_error(status, err)
            return
        if not is_admin:
            app.note_rescan()
        h.send_json(result)

    @staticmethod
    def image(h, query):
        """Serve a downloaded image by digest, for cast portraits and search previews."""
        ok, _viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        providers = app.metadata or app.search_providers
        if providers is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No artwork")
            return
        target = providers.cached_image(query.get("h", [""])[0])
        if target is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No artwork")
            return
        Routes._serve_image_variant(h, target, query)

    @staticmethod
    def details(h, query):
        """Everything about one item that is too bulky for the library list."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        app = h.app
        video, _path = app.resolve_video(query, viewer=viewer)
        if video is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        meta = video.meta or {}
        info = None
        if app.metadata is not None:
            if video.category == "movies":
                info = app.metadata.cached_movie(video.title, video.year)
            elif video.series_id:
                info = app.metadata.cached_series(video.title, video.category == "anime")

        cast = []
        for member in (info.cast if info else []):
            digest = artwork_digest(member.get("image") or "")
            if member.get("image") and app.metadata.cached_image(digest) is None:
                digest = ""
            cast.append({
                "name": member.get("name", ""),
                "character": member.get("character", ""),
                "image": digest,
            })
        if not cast and meta.get("actors"):
            cast = [
                {"name": actor.get("name", ""), "character": actor.get("character", ""), "image": ""}
                for actor in meta["actors"]
                if isinstance(actor, dict) and actor.get("name")
            ]

        progress = {}
        raw_profile = (query.get("profile", [""])[0] or "").strip()
        if raw_profile or viewer is not None:
            profile = Routes._profile(h, raw_profile, viewer=viewer)
            if profile is None:
                return
            progress = app.progress.all(profile).get(video.id) or {}

        h.send_json({
            "id": video.id,
            "title": (info.title if info and info.title else video.title),
            "category": video.category,
            "plot": meta.get("plot") or meta.get("series_plot") or (info.summary if info else ""),
            "genres": meta.get("genres") or (info.genres if info else []),
            "rating": video.rating,
            "imdb_rating": video.imdb_rating,
            "year": video.year or (info.year if info else None),
            "runtime": meta.get("runtime_minutes") or meta.get("runtime") or (info.runtime if info else None),
            "studio": meta.get("studio") or "",
            "size_human": video.size_human,
            "extension": video.extension,
            "poster_id": video.id if video.has_poster else "",
            "backdrop_id": video.id if video.backdrop_path else "",
            "has_poster": bool(video.poster_path),
            "has_backdrop": bool(video.backdrop_path),
            "cast": cast,
            "position": progress.get("position") or 0,
            "duration": progress.get("duration") or 0,
            "finished": bool(progress.get("finished")),
            "metadata": meta,
        })

    @staticmethod
    def subtitle(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        raw_id = query.get("id", [""])[0]
        track_id = query.get("track", [""])[0]
        offset = _query_seconds(h, query, "offset")
        if offset is None:
            return
        fmt = (query.get("format", ["vtt"])[0] or "vtt").strip().lower()
        if raw_id.startswith("ext:"):
            profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
            if profile is None:
                return
            try:
                resolved = h.app.extensions.resolve_video_sources(profile, raw_id)
            except ExtensionAccessError as exc:
                h.send_api_error(HTTPStatus.FORBIDDEN, str(exc))
                return
            except Exception:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Subtitle source unavailable")
                return
            all_srcs = resolved["sources"]
            chosen_sub = None
            if track_id.startswith("extsub:"):
                parts = track_id.split(":")
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    s_idx, sub_idx = int(parts[1]), int(parts[2])
                    if 0 <= s_idx < len(all_srcs):
                        s_subs = all_srcs[s_idx].get("subtitles") or ()
                        if 0 <= sub_idx < len(s_subs):
                            chosen_sub = s_subs[sub_idx]
            if chosen_sub is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Subtitle track not found")
                return
            ext_proxy.proxy_subtitle(
                h,
                chosen_sub["url"],
                chosen_sub.get("headers") or {},
                tuple(resolved.get("allowed_hosts") or ()),
                fmt=fmt,
                offset=offset,
                opener=h.app.extensions._remote_opener,
            )
            return

        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        video_start_time = 0.0
        if track_id.startswith("emb:") and h.app.tools.can_probe:
            video_start_time = h.app.tools.probe(path).video_start_time

        if fmt == "json":
            payload = h.app.subtitles.get_ass_json(
                path, track_id, video_start_time=video_start_time)
            if payload is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Structured subtitle unavailable")
                return
            h.send_bytes(
                payload.encode("utf-8"),
                content_type="application/json; charset=utf-8",
                cache_control="no-cache",
            )
            return

        if fmt == "ass":
            raw_ass = h.app.subtitles.get_ass(
                path, track_id, video_start_time=video_start_time)
            if raw_ass is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "ASS subtitle unavailable")
                return
            h.send_bytes(
                raw_ass.encode("utf-8"),
                content_type="text/plain; charset=utf-8",
                cache_control="no-cache",
            )
            return

        vtt = h.app.subtitles.get_vtt(
            path, track_id, offset, video_start_time=video_start_time)
        if vtt is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Subtitle track unavailable")
            return
        h.send_bytes(
            vtt.encode("utf-8"),
            content_type="text/vtt; charset=utf-8",
            cache_control="no-cache",
        )

    @staticmethod
    def subtitle_list(h, query):
        """The tracks available now, so adding one need not restart the stream."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        raw_id = query.get("id", [""])[0]
        if raw_id.startswith("ext:"):
            profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
            if profile is None:
                return
            try:
                payload = playback.build_extension_payload(
                    h.app.extensions, profile, raw_id, query, h.app.progress,
                )
                h.send_json({"id": raw_id, "subtitles": payload["subtitles"]})
            except ExtensionAccessError as exc:
                h.send_api_error(HTTPStatus.FORBIDDEN, str(exc))
            except ExtensionDependencyError as exc:
                h.send_api_error(
                    HTTPStatus.FAILED_DEPENDENCY,
                    str(exc),
                    extra={"package": exc.package, "install_hint": exc.install_hint},
                )
            except KeyError as exc:
                h.send_api_error(HTTPStatus.NOT_FOUND, str(exc).strip("'"))
            except Exception as exc:
                h.send_api_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        tracks = discover_subtitles(path, h.app.tools.probe(path))
        h.send_json({"id": video.id, "subtitles": [t.to_dict() for t in tracks]})

    @staticmethod
    def subtitle_fonts(h, query):
        """List extracted container and sidecar fonts for client ASS rendering."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        if query.get("id", [""])[0].startswith("ext:"):
            h.send_json({"fonts": []})
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if video is None or path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        fonts = h.app.subtitles.list_fonts(path)
        items = [
            {
                "name": name,
                "url": "/media/subfont?" + urllib.parse.urlencode({"id": video.id, "f": name}),
            }
            for name in sorted(fonts)
        ]
        h.send_json({"id": video.id, "fonts": items})

    @staticmethod
    def subtitle_font(h, query):
        """Serve an extracted container or sidecar font from the validated map."""
        ok, viewer = h.require_viewer()
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if video is None or path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        name = (query.get("f", [""])[0] or "").strip()
        if not name:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Font not found")
            return
        fonts = h.app.subtitles.list_fonts(path)
        target = fonts.get(name)
        if target is None or not target.is_file():
            h.send_api_error(HTTPStatus.NOT_FOUND, "Font not found")
            return
        h.serve_static_file(target, cache_control="public, max-age=604800")

    @staticmethod
    def subtitle_upload(h, query):
        """Save a subtitle file sent from the player, beside its video.

        This writes into a media folder, so it takes an admin session rather
        than the lighter Origin check the progress route uses. The name is
        built from the video's own path and a language tag matched against a
        short pattern, so nothing the client sends reaches the filesystem.
        """
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body(limit=MAX_UPLOAD_BYTES)
        if body is None:
            return

        video, path = h.app.resolve_video({"id": [str(body.get("id") or "")]})
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        try:
            data = base64.b64decode(str(body.get("data") or ""), validate=True)
        except (ValueError, binascii.Error):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "That upload was not readable")
            return

        name = str(body.get("name") or "")
        language = str(body.get("language") or "") or language_from_name(name)
        Routes._save_subtitle_response(h, video, path, data, language, "added")

    @staticmethod
    def _authorize_subtitle_remote(h, *, download: bool) -> tuple[bool, dict | None]:
        """Allow signed-in admins OR authorized viewers to use server-configured OpenSubtitles."""
        if download and h.cross_site_write():
            return False, None
        is_admin = bool(
            h.app.credentials is not None
            and h.app.sessions.validate(admin_auth.session_token(h.headers))
        )
        viewer = h.current_viewer()
        if is_admin:
            return True, viewer
        if h.app.viewer_auth_required() and viewer is None:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in to search OpenSubtitles.")
            return False, None
        if download and viewer is not None and not viewer.get("can_download_subtitles", True):
            h.send_api_error(HTTPStatus.FORBIDDEN,
                             "OpenSubtitles downloads are disabled for your account.")
            return False, None
        return True, viewer

    @staticmethod
    def subtitle_search(h, query):
        """Ask OpenSubtitles what it has for this file using the server account."""
        ok, viewer = Routes._authorize_subtitle_remote(h, download=False)
        if not ok:
            return
        video, path = h.app.resolve_video(query, viewer=viewer)
        if video is None or path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return

        language = (query.get("language", ["en"])[0] or "en").strip().lower()[:8]
        text = (query.get("q", [""])[0] or "").strip()[:200]
        if not text:
            text = video.title or video.name

        try:
            found = h.app.opensubtitles.search(
                text, language, movie_hash(path),
                season=video.season, episode=video.episode)
        except OpenSubtitlesError as exc:
            h.send_json({"ok": False, "error": str(exc)},
                        status=HTTPStatus.BAD_GATEWAY)
            return
        video_fps = 0.0
        if h.app.tools.can_probe:
            try:
                video_fps = round(float(h.app.tools.probe(path).fps or 0.0), 3)
            except Exception:
                video_fps = 0.0
        h.send_json({"ok": True, "query": text, "language": language,
                     "video_fps": video_fps,
                     "results": [c.to_dict() for c in found]})

    @staticmethod
    def subtitle_fetch(h, query):
        """Download one of those results and keep it beside the video."""
        del query
        ok, viewer = Routes._authorize_subtitle_remote(h, download=True)
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        video, path = h.app.resolve_video({"id": [str(body.get("id") or "")]}, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        try:
            file_id = int(body.get("file_id"))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Which subtitle?")
            return

        try:
            data, remote_name = h.app.opensubtitles.download(file_id)
        except OpenSubtitlesError as exc:
            h.send_json({"ok": False, "error": str(exc)},
                        status=HTTPStatus.BAD_GATEWAY)
            return

        # Nothing downloaded is trusted any more than something uploaded: it
        # goes through the same check before it reaches the folder.
        language = str(body.get("language") or "") or language_from_name(remote_name)
        Routes._save_subtitle_response(h, video, path, data, language, "fetched")

    @staticmethod
    def _save_subtitle_response(h, video, path: Path, data: bytes, language: str, verb: str):
        """Validate, save a sidecar subtitle beside its video, and return the refreshed list."""
        try:
            saved = save_sidecar(path, data, language)
        except ValueError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except (OSError, FileExistsError) as exc:
            log.warning("Could not save a subtitle for %s: %s", video.id, exc)
            h.send_api_error(HTTPStatus.INTERNAL_SERVER_ERROR,
                             "Could not write to that folder")
            return

        log.info("Subtitle %s for %s: %s", verb, video.id, saved.name)
        tracks = discover_subtitles(path, h.app.tools.probe(path))
        h.send_json({
            "ok": True,
            "id": video.id,
            "track": track_id_for(path, saved),
            "subtitles": [t.to_dict() for t in tracks],
        })


_SECRET_QUERY_RE = re.compile(
    r"([?&](?:tok|token|secret|code|state|key|api_key|password|access_token|refresh_token)=)[^&\s]*",
    re.IGNORECASE)


def _redact_query_secrets(line: str) -> str:
    """Keep request logs useful without writing bearer tokens or OAuth codes to disk."""
    return _SECRET_QUERY_RE.sub(r"\1***", line)


_LAN_HOST_SUFFIXES = (".local", ".localhost", ".lan", ".home", ".internal",
                      ".home.arpa", ".localdomain")


def host_header_allowed(host_header: str, config) -> bool:
    """Only answer to names a LAN client could use, so DNS rebinding fails.

    A rebinding attack needs a public domain the attacker controls; IP literals,
    single-label names and LAN-only suffixes cannot be one.
    """
    host = (host_header or "").strip().lower()
    if not host:
        return True
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return False
        rest = host[end + 1:]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return False
        try:
            ipaddress.IPv6Address(host[1:end])
            return True
        except ValueError:
            return False
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host or host.endswith(_LAN_HOST_SUFFIXES):
        return True
    for trusted in getattr(config, "trusted_hosts", None) or []:
        if trusted.startswith("*."):
            if host.endswith(trusted[1:]):
                return True
        elif host == trusted:
            return True
    return False


class RequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = HEADER_TIMEOUT_SECONDS
    server_version = "LiteJelly"
    sys_version = ""

    @property
    def app(self) -> Application:
        return self.server.app

    # -- logging ----------------------------------------------------------
    def log_message(self, fmt, *args):
        # The log viewer polls; logging its own requests would bury everything
        # else in the file it is displaying.
        if getattr(self, "path", "").startswith(
                ("/static/", "/api/thumbnail", "/api/admin/logs")):
            return
        log.info("%s - %s", self.address_string(), _redact_query_secrets(fmt % args))

    def log_error(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    # -- dispatch ---------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)
            query = urllib.parse.parse_qs(parsed.query)
            self._head_only = method == "HEAD"
            self._body_read = method not in ("POST", "PUT", "PATCH")
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
                self._body_read = True
                self.close_connection = True
                self.send_api_error(HTTPStatus.BAD_REQUEST, "Unsupported request framing")
                return

            lookup = "GET" if method == "HEAD" else method
            if not host_header_allowed(self.headers.get("Host", ""), self.app.config):
                # DNS rebinding: a hostile site's name resolved to this server.
                self.close_connection = True
                self.send_api_error(
                    HTTPStatus.MISDIRECTED_REQUEST,
                    "Unknown host name. Add it to trusted_hosts in config.json "
                    "to reach LiteJelly through it.")
                return
            handler = self.app.routes.get((lookup, path))
            if handler is not None:
                handler(self, query)
                return

            if lookup == "GET" and path.startswith("/media/hls/"):
                Routes.hls_asset(self, path, query)
                return

            if lookup == "GET" and path.startswith("/static/"):
                self.serve_static_asset(path)
                return

            self.send_api_error(HTTPStatus.NOT_FOUND, "Not found")
        except DISCONNECT_ERRORS:
            self.close_connection = True
        except UnknownProfile:
            # Deleted between resolving the request and using it.
            self.send_api_error(HTTPStatus.NOT_FOUND, "Unknown profile")
        except Exception as exc:
            log.exception("Unhandled error for %s %s", method, self.path)
            try:
                self.send_api_error(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error")
            except Exception:
                self.close_connection = True

    # -- response helpers -------------------------------------------------
    def begin_response(self, status, headers: dict):
        # Any part of the body the handler did not read is still queued on the
        # socket; with keep-alive the next read would treat it as a request
        # line. Drain it before replying, whatever the outcome.
        self.discard_body()
        self.send_response(status)
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        for key, value in headers.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                for item in value:
                    if item is not None:
                        self.send_header(key, str(item))
            else:
                self.send_header(key, str(value))
        self.end_headers()

    def send_bytes(self, payload: bytes, content_type: str,
                   status=HTTPStatus.OK, cache_control: str = "no-store",
                   extra: dict | None = None):
        headers = {
            "Content-Type": content_type,
            "Content-Length": len(payload),
            "Cache-Control": cache_control,
        }
        headers.update(extra or {})
        self.begin_response(status, headers)
        if not getattr(self, "_head_only", False):
            self.write_body(payload)

    def send_json(self, data, status=HTTPStatus.OK, extra_headers: dict | None = None):
        # allow_nan would emit bare Infinity, which no browser's JSON.parse
        # accepts, so one poisoned value would break the whole response.
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        extra = dict(extra_headers or {})
        # Measured: a 10,000-file library is 5.4 MB of JSON and 440 KB gzipped at level 1.
        if len(payload) >= GZIP_MIN_BYTES:
            extra["Vary"] = "Accept-Encoding"
            if _accepts_gzip(self.headers.get("Accept-Encoding")):
                payload = gzip.compress(payload, compresslevel=1)
                extra["Content-Encoding"] = "gzip"
        self.send_bytes(payload, "application/json; charset=utf-8", status, extra=extra)

    def send_api_error(self, status, message: str, extra: dict | None = None):
        self.send_json({"error": message, "status": int(status)}, status=status,
                       extra_headers=extra)

    def discard_body(self) -> None:
        """Consume an unread request body so the connection stays in sync."""
        if getattr(self, "_body_read", True):
            return
        self._body_read = True
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            # Too big to drain cheaply, or unknown: drop the connection instead.
            self.close_connection = True
            return
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, CHUNK_SIZE))
            if not chunk:
                self.close_connection = True
                return
            remaining -= len(chunk)

    # -- write guards -----------------------------------------------------
    def cross_site_write(self) -> bool:
        """Refuse a write a browser says came from another page.

        These routes take no account, so any site you happen to visit could
        otherwise post to the server on your network.
        """
        if admin_auth.foreign_origin(self.headers, self.headers.get("Host", "")):
            self.send_api_error(HTTPStatus.FORBIDDEN, "Cross-site request refused.")
            return True
        return False

    def is_admin(self) -> bool:
        return self.app.sessions.validate(admin_auth.session_token(self.headers)) is not None

    def current_viewer(self) -> dict | None:
        token = admin_auth.viewer_session_token(self.headers)
        if not token:
            return None
        info = self.app.progress.validate_session(
            admin_accounts.token_hash(token),
            lifetime=admin_accounts.VIEWER_SESSION_LIFETIME,
        )
        if info is None or int(info.get("id", 0)) <= 0:
            return None
        return info

    def require_viewer(self) -> tuple[bool, dict | None]:
        """Enforce persistent viewer auth when User Mode is enabled."""
        viewer = self.current_viewer()
        if not self.app.viewer_auth_required():
            return True, viewer
        if viewer is None:
            self.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in to continue.")
            return False, None
        return True, viewer

    def resolve_profile(self, value, viewer: dict | None = None) -> int | None:
        """The active profile id for a request, locked to the signed-in account."""
        if viewer is not None:
            return int(viewer["profile_id"])
        profile = self.app.progress.resolve_profile(value)
        if profile is None:
            self.send_api_error(HTTPStatus.NOT_FOUND, "Unknown profile")
        return profile

    def require_admin(self, query, write: bool = False) -> bool:
        """Gate every admin route. Sends the error response when denied."""
        app = self.app
        if app.credentials is None:
            self.send_api_error(HTTPStatus.UNAUTHORIZED,
                                "Admin setup has not been completed.")
            return False

        username = app.sessions.validate(admin_auth.session_token(self.headers))
        if username is None:
            self.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in to continue.")
            return False
        if write and not admin_auth.same_origin(self.headers, self.headers.get("Host", "")):
            self.send_api_error(HTTPStatus.FORBIDDEN, "Cross-site admin request refused.")
            return False
        return True

    def is_https(self) -> bool:
        """Return True when served directly over TLS or via a trusted HTTPS proxy."""
        if getattr(self.server, "is_tls", False):
            return True
        peer_ip = self.client_address[0] if getattr(self, "client_address", None) else ""
        if is_trusted_proxy(peer_ip, getattr(self.app.config, "trusted_proxies", ())):
            fwd_proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            if fwd_proto == "https":
                return True
        return False

    def start_session(self, username: str) -> None:
        token = self.app.sessions.create(username)
        cookie = admin_auth.build_cookie(token, int(self.app.sessions.lifetime), secure=self.is_https())
        self.send_json({"ok": True, "username": username},
                       extra_headers={"Set-Cookie": cookie})

    def read_json_body(self, limit: int = MAX_BODY_BYTES):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            self.send_api_error(HTTPStatus.BAD_REQUEST, "Missing or oversized body")
            return None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"),
                              parse_constant=_refuse_constant)
        except (ValueError, UnicodeDecodeError):
            self._body_read = True
            self.send_api_error(HTTPStatus.BAD_REQUEST, "Body must be valid JSON")
            return None
        self._body_read = True
        if not isinstance(body, dict):
            self.send_api_error(HTTPStatus.BAD_REQUEST, "Body must be a JSON object")
            return None
        return body

    def write_body(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            return True
        except DISCONNECT_ERRORS:
            self.close_connection = True
            return False
        except OSError:
            self.close_connection = True
            return False

    # -- static files -----------------------------------------------------
    def serve_static_asset(self, url_path: str):
        relative = url_path[len("/static/"):]
        from .paths import resolve_within

        target = resolve_within(self.app.static_dir, relative)
        if target is None or not target.is_file():
            self.send_api_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        # A font is nearly half a megabyte and never changes; revalidating it
        # on every page load is pure cost. Markup and code stay uncached so an
        # edit shows up on the next reload.
        cache = ("public, max-age=31536000, immutable"
                 if target.suffix.lower() in (".woff2", ".woff") else "no-cache")
        self.serve_static_file(target, cache_control=cache)

    def serve_static_file(self, path: Path, cache_control: str = "no-cache",
                          content_type: str | None = None):
        try:
            stat = path.stat()
        except OSError:
            self.send_api_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        ext = path.suffix.lower()
        accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
        want_gzip = (
            ext in _STATIC_GZIP_EXTS
            and stat.st_size >= GZIP_MIN_BYTES
            and "gzip" in accept_enc
        )
        base_etag = f"{stat.st_mtime_ns:x}-{stat.st_size:x}"
        etag = f'"{base_etag}-gz"' if want_gzip else f'"{base_etag}"'
        extra_hdrs = {
            "ETag": etag,
            "Last-Modified": formatdate(stat.st_mtime, usegmt=True),
        }
        if ext in _STATIC_GZIP_EXTS and stat.st_size >= GZIP_MIN_BYTES:
            extra_hdrs["Vary"] = "Accept-Encoding"

        if self.headers.get("If-None-Match") == etag:
            not_mod = {"ETag": etag, "Cache-Control": cache_control}
            if "Vary" in extra_hdrs:
                not_mod["Vary"] = extra_hdrs["Vary"]
            self.begin_response(HTTPStatus.NOT_MODIFIED, not_mod)
            return

        if content_type is None:
            content_type, _ = mimetypes.guess_type(str(path))
            content_type = content_type or "application/octet-stream"
            if content_type.startswith("text/") or "javascript" in content_type or "json" in content_type:
                content_type += "; charset=utf-8"

        if want_gzip:
            cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
            with _static_gzip_lock:
                payload = _static_gzip_cache.get(cache_key)
            if payload is None:
                try:
                    raw = path.read_bytes()
                except OSError:
                    self.send_api_error(HTTPStatus.NOT_FOUND, "File not found")
                    return
                import gzip
                payload = gzip.compress(raw, compresslevel=6)
                with _static_gzip_lock:
                    if len(_static_gzip_cache) >= 64:
                        _static_gzip_cache.clear()
                    _static_gzip_cache[cache_key] = payload
            extra_hdrs["Content-Encoding"] = "gzip"
            self.send_bytes(payload, content_type, cache_control=cache_control, extra=extra_hdrs)
            return

        try:
            payload = path.read_bytes()
        except OSError:
            self.send_api_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        self.send_bytes(payload, content_type, cache_control=cache_control, extra=extra_hdrs)

    # -- byte-range streaming ---------------------------------------------
    def serve_file_range(self, path: Path):
        streaming.serve_file_range(self, path)

    # -- ffmpeg pipe ------------------------------------------------------
    def pump_process(self, cmd: list[str], label: str):
        """Stream an ffmpeg process' stdout to the client, bounded by a semaphore."""
        streaming.pump_process(self, cmd, label)


class LiteJellyHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Long media streams must not block new requests.
    request_queue_size = 64

    def __init__(self, address, handler_cls, app: Application):
        self.app = app
        self._request_slots = threading.BoundedSemaphore(MAX_HTTP_CONNECTIONS)
        self._ip_lock = threading.Lock()
        self._ip_counts: dict[str, int] = {}
        super().__init__(address, handler_cls)

    def _reject_busy(self, request) -> None:
        try:
            request.settimeout(1)
            body = b'{"error": "Server is busy", "status": 503}'
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                            b"Content-Type: application/json; charset=utf-8\r\n"
                            b"Content-Length: " + str(len(body)).encode("ascii")
                            + b"\r\nRetry-After: 1\r\n\r\n" + body)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def process_request(self, request, client_address):
        """Bound active connection threads globally and per client IP."""
        ip = client_address[0] if client_address else ""
        with self._ip_lock:
            cur = self._ip_counts.get(ip, 0)
            if cur >= MAX_PER_IP_CONNECTIONS:
                self._reject_busy(request)
                return
            self._ip_counts[ip] = cur + 1
        if not self._request_slots.acquire(blocking=False):
            with self._ip_lock:
                self._release_ip(ip)
            self._reject_busy(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            with self._ip_lock:
                self._release_ip(ip)
            raise

    def _release_ip(self, ip: str) -> None:
        nxt = self._ip_counts.get(ip, 1) - 1
        if nxt <= 0:
            self._ip_counts.pop(ip, None)
        else:
            self._ip_counts[ip] = nxt

    def process_request_thread(self, request, client_address):
        """Release capacity even when request handling or connection cleanup fails."""
        ip = client_address[0] if client_address else ""
        try:
            if getattr(self, "is_tls", False) and isinstance(request, ssl.SSLSocket):
                try:
                    request.settimeout(HEADER_TIMEOUT_SECONDS)
                    request.do_handshake()
                except (ssl.SSLError, OSError, TimeoutError) as exc:
                    log.debug("TLS handshake failed from %s: %s", client_address, exc)
                    self.shutdown_request(request)
                    return
                finally:
                    try:
                        request.settimeout(None)
                    except OSError:
                        pass
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()
            with self._ip_lock:
                self._release_ip(ip)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, DISCONNECT_ERRORS):
            return
        log.debug("Connection error from %s: %s", client_address, exc)


def _build_ssl_context(cert_path: str, key_path: str) -> ssl.SSLContext:
    cert = Path(cert_path).expanduser()
    key = Path(key_path).expanduser()
    if not cert.is_file():
        raise FileNotFoundError(f"TLS certificate not found: {cert}")
    if not key.is_file():
        raise FileNotFoundError(f"TLS private key not found: {key}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    return ctx


def create_server(app: Application) -> LiteJellyHTTPServer:
    httpd = LiteJellyHTTPServer((app.config.host, app.config.port), RequestHandler, app)
    httpd.is_tls = False
    if getattr(app.config, "tls_enabled", False):
        try:
            ctx = _build_ssl_context(app.config.tls_cert, app.config.tls_key)
            # Defer TLS handshake into worker threads so a stalled/speculative
            # browser connection can never block the main accept() loop.
            httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
            httpd.is_tls = True
        except Exception:
            httpd.server_close()
            raise
    return httpd
