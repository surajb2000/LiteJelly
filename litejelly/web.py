"""HTTP layer: route table, static serving, streaming and the JSON API."""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import hmac
import html as html_mod
import http.server
import json
import logging
import math
import mimetypes
import os
import queue
import secrets
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from email.utils import formatdate
from http import HTTPStatus
from pathlib import Path

from . import admin as admin_auth
from . import auth as admin_accounts
from . import logs as log_setup
from . import playback
from . import streaming
from .admin_routes import AdminRoutes, apply_library_identify, get_local_ip, get_local_ips
from .enrich import Enricher
from .ffmpeg import FFmpegTools
from .library import (
    Library, build_continue_watching, episode_order, next_episode,
    previous_episode,
)
from .metadata import VALID_CATEGORIES
from .paths import is_within
from .providers import MetadataProviders, artwork_digest
from .qr import qr_svg
from .store import ALL_USER_CATEGORIES, ProgressStore, UnknownProfile
from .streaming import CHUNK_SIZE
from .subtitles import (SubtitleService, discover as discover_subtitles,
                        language_from_name, save_sidecar,
                        track_id_for)
from .opensubtitles import OpenSubtitles, OpenSubtitlesError, movie_hash
from .thumbnails import ThumbnailService
from .trackers import AniListClient, MalClient, TRACKER_PROVIDERS, TrackerError, TraktClient
from .tracker_sync import (
    TrackerSyncWorker, applicable_providers, classify_media_kind, item_key_for_video,
)
from .trickplay import TrickplayService

log = logging.getLogger("litejelly.web")

# Python's table predates web fonts, so without this they would be served as
# application/octet-stream and some browsers refuse to use them.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")

MAX_BODY_BYTES = 64 * 1024
# Only the subtitle upload may be larger, and only because base64 inflates a
# 2 MB file by a third. Raising the shared limit would loosen every other route.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
# A forced rescan re-walks every media folder; this is how often that is free.
RESCAN_COOLDOWN = 30.0
MAX_HTTP_CONNECTIONS = 64
MAX_SSE_SUBSCRIBERS = 16
# Below this, compressing costs more than it saves on a LAN.
GZIP_MIN_BYTES = 8 * 1024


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


def _refuse_constant(name: str):
    """json.loads accepts Infinity and NaN; nothing here should."""
    raise ValueError(f"{name} is not a number")
DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "script-src 'self'; "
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


def _public_user(viewer: dict | None) -> dict | None:
    if viewer is None:
        return None
    return {
        "id": int(viewer.get("id", 0)),
        "username": viewer.get("username", ""),
        "display_name": viewer.get("display_name") or viewer.get("username", ""),
        "profile_id": int(viewer.get("profile_id", 1)),
        "role": viewer.get("role", "member"),
        "allow_all_dirs": bool(viewer.get("allow_all_dirs", True)),
        "allowed_categories": list(viewer.get("allowed_categories") or ALL_USER_CATEGORIES),
    }


_DUMMY_PW_HASH = admin_accounts.hash_password("litejelly-timing-pad", iterations=1000)


def _remembered_accounts(h, *, override_tokens: list[str] | None = None,
                         active_token: str | None = None) -> tuple[list[dict], list[str]]:
    app = h.app
    active_tok = admin_auth.viewer_session_token(h.headers) if active_token is None else active_token
    if override_tokens is not None:
        candidates = list(override_tokens)
    else:
        candidates = admin_auth.viewer_vault_tokens(h.headers)
        if active_tok and active_tok not in candidates:
            candidates.append(active_tok)
    accounts: list[dict] = []
    valid_tokens: list[str] = []
    seen_users: set[int] = set()
    lifetime = admin_accounts.VIEWER_SESSION_LIFETIME
    for tok in candidates:
        if not tok:
            continue
        info = app.progress.validate_session(admin_accounts.token_hash(tok), lifetime=lifetime)
        if info is None or int(info.get("id", 0)) <= 0:
            continue
        uid = int(info["id"])
        if uid in seen_users:
            continue
        seen_users.add(uid)
        valid_tokens.append(tok)
        prefs = app.progress.get_preferences(int(info["profile_id"]))
        accounts.append({
            "sid": admin_accounts.token_hash(tok)[:12],
            "username": info["username"],
            "display_name": info["display_name"],
            "role": info["role"],
            "active": bool(active_tok and tok == active_tok),
            "theme": prefs.get("theme"),
        })
    return accounts, valid_tokens


def _vault_add_token(h, new_tok: str, new_user_id: int) -> list[str]:
    app = h.app
    existing = admin_auth.viewer_vault_tokens(h.headers)
    active_tok = admin_auth.viewer_session_token(h.headers)
    if active_tok and active_tok not in existing:
        existing.append(active_tok)
    kept: list[str] = []
    lifetime = admin_accounts.VIEWER_SESSION_LIFETIME
    for tok in existing:
        if not tok or tok == new_tok:
            continue
        info = app.progress.validate_session(admin_accounts.token_hash(tok), lifetime=lifetime)
        if info is None or int(info.get("id", 0)) <= 0:
            continue
        if int(info["id"]) == int(new_user_id):
            app.progress.revoke_session(admin_accounts.token_hash(tok))
            continue
        kept.append(tok)
    kept.append(new_tok)
    return kept[-admin_accounts.MAX_VAULT_TOKENS:]


def _viewer_is_unrestricted(viewer: dict | None) -> bool:
    if viewer is None:
        return True
    return (
        bool(viewer.get("allow_all_dirs", True))
        and set(viewer.get("allowed_categories") or ()) >= set(ALL_USER_CATEGORIES)
    )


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
    return providers, Enricher(providers)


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
        self._last_rescan: float | None = None
        self._streams: set = set()
        self._streams_lock = threading.Lock()
        self._closing = False
        if self.enricher is not None:
            self.enricher.on_updated = self._on_enriched

        self.routes = {
            ("GET", "/"): Routes.index,
            ("GET", "/index.html"): Routes.index,
            ("GET", "/favicon.ico"): Routes.favicon,
            ("GET", "/admin"): AdminRoutes.admin_page,
            ("GET", "/admin/"): AdminRoutes.admin_page,
            ("GET", "/api/config"): Routes.config,
            ("GET", "/api/auth/session"): Routes.auth_session,
            ("POST", "/api/auth/login"): Routes.auth_login,
            ("POST", "/api/auth/switch"): Routes.auth_switch,
            ("POST", "/api/auth/logout"): Routes.auth_logout,
            ("POST", "/api/auth/quick-connect"): Routes.quick_connect_start,
            ("GET", "/api/auth/quick-connect"): Routes.quick_connect_status,
            ("POST", "/api/auth/quick-connect/approve"): Routes.quick_connect_approve,
            ("GET", "/api/auth/preferences"): Routes.preferences_get,
            ("POST", "/api/auth/preferences"): Routes.preferences_post,
            ("GET", "/api/events"): Routes.events,
            ("GET", "/api/library"): Routes.library,
            ("GET", "/api/library/search"): Routes.library_search,
            ("POST", "/api/library/identify"): Routes.library_identify,
            ("POST", "/api/rescan"): Routes.rescan,
            ("GET", "/api/playback"): Routes.playback,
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
            ("POST", "/api/subtitles/upload"): Routes.subtitle_upload,
            ("GET", "/api/subtitles/search"): Routes.subtitle_search,
            ("POST", "/api/subtitles/fetch"): Routes.subtitle_fetch,
            ("GET", "/api/admin/opensubtitles"): AdminRoutes.admin_opensubtitles,
            ("POST", "/api/admin/opensubtitles"): AdminRoutes.admin_opensubtitles_save,
            ("POST", "/api/admin/opensubtitles/test"): AdminRoutes.admin_opensubtitles_test,
            ("GET", "/api/progress"): Routes.progress_get,
            ("POST", "/api/progress"): Routes.progress_post,
            ("GET", "/api/trackers"): Routes.trackers_list,
            ("POST", "/api/trackers/connect"): Routes.trackers_connect,
            ("POST", "/api/trackers/poll"): Routes.trackers_poll,
            ("GET", "/api/trackers/callback"): Routes.trackers_callback,
            ("POST", "/api/trackers/disconnect"): Routes.trackers_disconnect,
            ("GET", "/api/trackers/search"): Routes.trackers_search,
            ("GET", "/api/trackers/item"): Routes.trackers_item,
            ("POST", "/api/trackers/match"): Routes.trackers_match,
            ("POST", "/api/trackers/sync"): Routes.trackers_sync,
            ("GET", "/api/profiles"): Routes.profiles,
            ("POST", "/api/admin/profiles"): AdminRoutes.admin_profile_create,
            ("POST", "/api/admin/profiles/rename"): AdminRoutes.admin_profile_rename,
            ("POST", "/api/admin/profiles/delete"): AdminRoutes.admin_profile_delete,
            ("GET", "/api/admin/settings"): AdminRoutes.admin_settings_get,
            ("POST", "/api/admin/settings"): AdminRoutes.admin_settings_post,
            ("GET", "/api/admin/settings/export"): AdminRoutes.admin_settings_export,
            ("POST", "/api/admin/settings/import"): AdminRoutes.admin_settings_import,
            ("POST", "/api/admin/metadata/clear"): AdminRoutes.admin_metadata_clear,
            ("POST", "/api/admin/metadata/forget"): AdminRoutes.admin_metadata_forget,
            ("POST", "/api/admin/metadata/test"): AdminRoutes.admin_metadata_test,
            ("GET", "/api/admin/library/items"): AdminRoutes.admin_library_items,
            ("POST", "/api/admin/library/identify"): AdminRoutes.admin_library_identify,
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
            ("GET", "/media/stream"): Routes.stream,
            ("GET", "/media/transcode"): Routes.transcode,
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
            self.tools = tools
            self.metadata = metadata
            self.search_providers = search_providers
            self.enricher = enricher
            self.subtitles = subtitles
            self.thumbnails = thumbnails
            self.trickplay = trickplay
            self.static_dir = static_dir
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

        # Verbosity applies to the live handlers; the file settings only take
        # effect on restart because reopening the file would lose buffered lines.
        log_setup.set_verbosity(new_config.log_verbosity, new_config.log_to_console)

    def viewer_auth_required(self) -> bool:
        """True when User Mode is enabled and at least one account exists."""
        if not getattr(self.config, "require_viewer_login", True):
            return False
        return self.credentials is not None or self.progress.has_users()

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
            "require_viewer_login": bool(getattr(h.app.config, "require_viewer_login", True)),
            "viewer_auth_required": h.app.viewer_auth_required(),
            "is_admin": h.is_admin(),
        })
        h.send_json(payload)

    @staticmethod
    def _profile(h, value, viewer: dict | None = None) -> int | None:
        """The viewer a request is for; locked to the signed-in account when present."""
        if viewer is not None:
            return int(viewer["profile_id"])
        profile = h.app.progress.resolve_profile(value)
        if profile is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Unknown profile")
        return profile

    @staticmethod
    def auth_session(h, query):
        app = h.app
        viewer = h.current_viewer()
        if viewer is not None and int(viewer.get("id", 0)) <= 0:
            viewer = None
        prefs = app.progress.get_preferences(int(viewer["profile_id"])) if viewer is not None else {}
        accounts, _tokens = _remembered_accounts(h)
        h.send_json({
            "authenticated": viewer is not None,
            "auth_required": app.viewer_auth_required(),
            "has_users": app.progress.has_users(),
            "user": _public_user(viewer),
            "preferences": prefs,
            "accounts": accounts,
        })

    @staticmethod
    def auth_login(h, query):
        if h.cross_site_write():
            return
        app = h.app
        client = h.client_address[0] if h.client_address else ""
        locked = app.viewer_throttle.locked_for(client)
        if locked > 0:
            h.send_json(
                {"ok": False, "errors": [f"Too many attempts. Try again in {int(locked // 60) + 1} minutes."]},
                status=HTTPStatus.TOO_MANY_REQUESTS,
            )
            return

        body = h.read_json_body()
        if body is None:
            return
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        device_label = str(body.get("device") or h.headers.get("User-Agent") or "")[:80]

        user_record = app.progress.get_user_by_username(username)
        matched_user = None
        if user_record is not None and not user_record.get("disabled"):
            if admin_accounts.verify_password(password, user_record.get("password_hash", "")):
                matched_user = user_record
        else:
            # Spend the same verification cost even when unknown or master admin.
            admin_accounts.verify_password(password, _DUMMY_PW_HASH)

        if matched_user is None:
            app.viewer_throttle.record_failure(client)
            remaining = app.viewer_throttle.remaining_attempts(client)
            log.warning("Failed viewer sign-in from %s (%d attempts left)", client, remaining)
            h.send_json(
                {"ok": False, "errors": ["Incorrect username or password."],
                 "remaining_attempts": remaining},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return

        app.viewer_throttle.record_success(client)
        raw_token = secrets.token_urlsafe(32)
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        app.progress.create_session(
            admin_accounts.token_hash(raw_token),
            user_id=int(matched_user["id"]),
            profile_id=int(matched_user["profile_id"]),
            username=matched_user["username"],
            display_name=matched_user["display_name"],
            role=matched_user["role"],
            lifetime=lifetime,
            device_label=device_label,
        )
        vault_tokens = _vault_add_token(h, raw_token, int(matched_user["id"]))
        cookies = [
            admin_auth.build_viewer_cookie(raw_token, lifetime),
            admin_auth.build_vault_cookie(vault_tokens, lifetime),
        ]
        prefs = app.progress.get_preferences(int(matched_user["profile_id"]))
        accounts, _ = _remembered_accounts(h, override_tokens=vault_tokens, active_token=raw_token)
        h.send_json(
            {
                "ok": True,
                "user": _public_user(matched_user),
                "preferences": prefs,
                "accounts": accounts,
            },
            extra_headers={"Set-Cookie": cookies},
        )

    @staticmethod
    def auth_switch(h, query):
        if h.cross_site_write():
            return
        body = h.read_json_body()
        if body is None:
            return
        sid = str(body.get("sid") or "").strip()
        if not sid:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Account sid is required")
            return
        _, valid_tokens = _remembered_accounts(h)
        target_tok = next(
            (tok for tok in valid_tokens if admin_accounts.token_hash(tok)[:12] == sid),
            None,
        )
        if target_tok is None:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Session expired. Please sign in again.")
            return
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        target_viewer = h.app.progress.validate_session(
            admin_accounts.token_hash(target_tok),
            lifetime=lifetime,
        )
        if target_viewer is None:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Session expired. Please sign in again.")
            return
        cookies = [
            admin_auth.build_viewer_cookie(target_tok, lifetime),
            admin_auth.build_vault_cookie(valid_tokens, lifetime),
        ]
        prefs = h.app.progress.get_preferences(int(target_viewer["profile_id"]))
        accounts, _ = _remembered_accounts(h, override_tokens=valid_tokens, active_token=target_tok)
        h.send_json(
            {
                "ok": True,
                "user": _public_user(target_viewer),
                "preferences": prefs,
                "accounts": accounts,
            },
            extra_headers={"Set-Cookie": cookies},
        )

    @staticmethod
    def auth_logout(h, query):
        if h.cross_site_write():
            return
        try:
            length = int(h.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = h.read_json_body() if length > 0 else {}
        if body is None:
            return

        app = h.app
        active_tok = admin_auth.viewer_session_token(h.headers)
        vault_toks = admin_auth.viewer_vault_tokens(h.headers)
        if active_tok and active_tok not in vault_toks:
            vault_toks.append(active_tok)

        logout_all = bool(body.get("all"))
        target_sid = str(body.get("sid") or "").strip()
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        cookies: list[str] = []

        if logout_all:
            for tok in vault_toks:
                app.progress.revoke_session(admin_accounts.token_hash(tok))
            cookies = [admin_auth.clear_viewer_cookie(), admin_auth.clear_vault_cookie()]
            h.send_json({"ok": True, "accounts": []}, extra_headers={"Set-Cookie": cookies})
            return

        if target_sid:
            remaining_toks = []
            removed_active = False
            for tok in vault_toks:
                if admin_accounts.token_hash(tok)[:12] == target_sid:
                    app.progress.revoke_session(admin_accounts.token_hash(tok))
                    if tok == active_tok:
                        removed_active = True
                else:
                    remaining_toks.append(tok)
            if removed_active:
                cookies.append(admin_auth.clear_viewer_cookie())
                next_active = ""
            else:
                next_active = active_tok
            cookies.append(admin_auth.build_vault_cookie(remaining_toks, lifetime))
            accounts, _ = _remembered_accounts(
                h, override_tokens=remaining_toks, active_token=next_active)
            h.send_json(
                {"ok": True, "accounts": accounts, "signed_out_active": removed_active},
                extra_headers={"Set-Cookie": cookies},
            )
            return

        if active_tok:
            app.progress.revoke_session(admin_accounts.token_hash(active_tok))
        remaining_toks = [t for t in vault_toks if t != active_tok]
        cookies = [
            admin_auth.clear_viewer_cookie(),
            admin_auth.build_vault_cookie(remaining_toks, lifetime),
        ]
        accounts, _ = _remembered_accounts(h, override_tokens=remaining_toks, active_token="")
        h.send_json({"ok": True, "accounts": accounts}, extra_headers={"Set-Cookie": cookies})

    @staticmethod
    def quick_connect_start(h, query):
        if h.cross_site_write():
            return
        code, secret, expires_at = h.app.quick_connect.create()
        raw_host = (h.headers.get("Host") or "").strip()
        if not raw_host:
            raw_host = f"{get_local_ip()}:{h.app.config.port}"
        scheme = "https" if (h.headers.get("X-Forwarded-Proto") or "").lower() == "https" else "http"
        pair_url = f"{scheme}://{raw_host}/?pair={urllib.parse.quote(code)}"
        h.send_json({
            "ok": True,
            "code": code,
            "secret": secret,
            "expires_at": expires_at,
            "pair_url": pair_url,
            "qr_svg": qr_svg(pair_url),
        })

    @staticmethod
    def quick_connect_status(h, query):
        code = (query.get("code", [""])[0] or "").strip().upper()
        secret = (query.get("secret", [""])[0] or "").strip()
        state, approval = h.app.quick_connect.claim(code, secret)
        if state == "invalid":
            h.send_api_error(HTTPStatus.NOT_FOUND, "Quick-Connect code expired or invalid")
            return
        if state == "pending" or approval is None:
            h.send_json({"status": "pending"})
            return

        app = h.app
        raw_token = secrets.token_urlsafe(32)
        lifetime = int(admin_accounts.VIEWER_SESSION_LIFETIME)
        app.progress.create_session(
            admin_accounts.token_hash(raw_token),
            user_id=int(approval["user_id"]),
            profile_id=int(approval["profile_id"]),
            username=str(approval["username"]),
            display_name=str(approval["display_name"]),
            role=str(approval["role"]),
            lifetime=lifetime,
            device_label="TV Quick-Connect",
        )
        vault_tokens = _vault_add_token(h, raw_token, int(approval["user_id"]))
        cookies = [
            admin_auth.build_viewer_cookie(raw_token, lifetime),
            admin_auth.build_vault_cookie(vault_tokens, lifetime),
        ]
        user_obj = (
            app.progress.get_user(int(approval["user_id"]))
            if int(approval["user_id"]) > 0
            else {
                "id": 0,
                "username": approval["username"],
                "display_name": approval["display_name"],
                "profile_id": approval["profile_id"],
                "role": "admin",
                "allow_all_dirs": True,
                "allowed_categories": list(ALL_USER_CATEGORIES),
            }
        )
        prefs = app.progress.get_preferences(int(approval["profile_id"]))
        accounts, _ = _remembered_accounts(h, override_tokens=vault_tokens, active_token=raw_token)
        h.send_json(
            {
                "status": "approved",
                "authenticated": True,
                "user": _public_user(user_obj),
                "preferences": prefs,
                "accounts": accounts,
            },
            extra_headers={"Set-Cookie": cookies},
        )

    @staticmethod
    def quick_connect_approve(h, query):
        if h.cross_site_write():
            return
        app = h.app
        viewer = h.current_viewer()
        if viewer is None or int(viewer.get("id", 0)) <= 0:
            h.send_api_error(HTTPStatus.UNAUTHORIZED, "Sign in with a viewer account before linking a TV.")
            return
        body = h.read_json_body()
        if body is None:
            return
        code = str(body.get("code") or "").strip().upper()
        if not code:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Quick-Connect code is required.")
            return
        approval = {
            "user_id": int(viewer["id"]),
            "profile_id": int(viewer["profile_id"]),
            "username": viewer["username"],
            "display_name": viewer["display_name"],
            "role": viewer["role"],
        }
        if not app.quick_connect.approve(code, approval):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Quick-Connect code expired or invalid.")
            return
        h.send_json({"ok": True})

    @staticmethod
    def preferences_get(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        h.send_json({"ok": True, "preferences": h.app.progress.get_preferences(profile)})

    # -- Watch-progress trackers (AniList / MAL / Trakt) -----------------
    @staticmethod
    def _tracker_capabilities(app) -> dict:
        cfg = app.config
        return {
            "anilist": {
                "oauth": bool(getattr(cfg, "anilist_client_id", "") and getattr(cfg, "anilist_client_secret", "")),
                "manual": True,
            },
            "mal": {
                "oauth": bool(getattr(cfg, "mal_client_id", "")),
            },
            "trakt": {
                "device": bool(getattr(cfg, "trakt_client_id", "") and getattr(cfg, "trakt_client_secret", "")),
            },
        }

    @staticmethod
    def _request_origin(h) -> str:
        host = (h.headers.get("Host") or "").strip()
        if not host:
            host = f"127.0.0.1:{getattr(h.app.config, 'port', 8000)}"
        proto = (h.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
        if proto not in ("http", "https"):
            proto = "http"
        return f"{proto}://{host}"

    @staticmethod
    def trackers_list(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        h.send_json({
            "accounts": h.app.progress.list_tracker_accounts(profile, include_secrets=False),
            "capabilities": Routes._tracker_capabilities(h.app),
            "scrobble_percent": int(getattr(h.app.config, "tracker_scrobble_percent", 85)),
            "queue_count": h.app.progress.count_tracker_queue(profile),
        })

    @staticmethod
    def trackers_connect(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        action = str(body.get("action") or "token").strip().lower()
        cfg = h.app.config

        if action == "toggle":
            existing = h.app.progress.get_tracker_account(profile, provider, include_secrets=True)
            if not existing or not existing.get("access_token"):
                h.send_api_error(HTTPStatus.BAD_REQUEST, "Tracker account is not connected")
                return
            saved = h.app.progress.upsert_tracker_account(
                profile,
                provider,
                external_user_id=existing["external_user_id"],
                external_username=existing["external_username"],
                access_token=existing["access_token"],
                refresh_token=existing["refresh_token"],
                expires_at=existing["expires_at"],
                meta=existing.get("meta") or {},
                enabled=bool(body.get("enabled", True)),
            )
            h.send_json({"ok": True, "account": saved})
            return

        try:
            if action == "token":
                if provider != "anilist":
                    h.send_api_error(HTTPStatus.BAD_REQUEST, f"{provider} requires OAuth sign-in")
                    return
                token = str(body.get("token") or "").strip()
                if not token:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Access token is required")
                    return
                info = AniListClient.verify_token(token)
                saved = h.app.progress.upsert_tracker_account(
                    profile,
                    "anilist",
                    external_user_id=info["external_user_id"],
                    external_username=info["external_username"],
                    access_token=token,
                    enabled=True,
                )
                h.send_json({"ok": True, "account": saved})
                return

            if action == "oauth":
                redirect_uri = f"{Routes._request_origin(h)}/api/trackers/callback?provider={provider}"
                oauth_state = secrets.token_urlsafe(24)
                verifier = ""
                if provider == "anilist":
                    cid = getattr(cfg, "anilist_client_id", "")
                    csec = getattr(cfg, "anilist_client_secret", "")
                    if not cid or not csec:
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "AniList OAuth client is not configured in Admin")
                        return
                    auth_url = AniListClient.build_auth_url(cid, redirect_uri, oauth_state)
                elif provider == "mal":
                    cid = getattr(cfg, "mal_client_id", "")
                    if not cid:
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "MyAnimeList Client ID is not configured in Admin")
                        return
                    verifier = MalClient.create_pkce_verifier()
                    auth_url = MalClient.build_auth_url(cid, redirect_uri, verifier, oauth_state)
                else:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Use device flow for Trakt")
                    return

                now = time.time()
                with h.app._tracker_lock:
                    h.app._tracker_oauth = {
                        k: v for k, v in h.app._tracker_oauth.items() if v["expires_at"] > now
                    }
                    h.app._tracker_oauth[oauth_state] = {
                        "provider": provider,
                        "profile_id": profile,
                        "verifier": verifier,
                        "redirect_uri": redirect_uri,
                        "expires_at": now + 900,
                    }
                h.send_json({"ok": True, "auth_url": auth_url, "redirect_uri": redirect_uri})
                return

            if action == "start_device":
                if provider != "trakt":
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Device code flow is for Trakt")
                    return
                started = TraktClient.start_device_code(getattr(cfg, "trakt_client_id", ""))
                code = started["device_code"]
                now = time.time()
                with h.app._tracker_lock:
                    h.app._tracker_devices = {
                        k: v for k, v in h.app._tracker_devices.items() if v["expires_at"] > now
                    }
                    h.app._tracker_devices[code] = {
                        "profile_id": profile,
                        "expires_at": now + started["expires_in"],
                    }
                h.send_json({
                    "ok": True,
                    "device_code": code,
                    "user_code": started["user_code"],
                    "verification_url": started["verification_url"],
                    "expires_in": started["expires_in"],
                    "interval": started["interval"],
                    "qr_svg": qr_svg(started["verification_url"]),
                })
                return
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))
            return

        h.send_api_error(HTTPStatus.BAD_REQUEST, "Unsupported tracker action")

    @staticmethod
    def trackers_poll(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        provider = str(body.get("provider") or "trakt").strip().lower()
        device_code = str(body.get("device_code") or "").strip()
        if provider != "trakt" or not device_code:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Trakt device_code is required")
            return
        now = time.time()
        with h.app._tracker_lock:
            pending = h.app._tracker_devices.get(device_code)
            if not pending or pending["expires_at"] <= now or pending["profile_id"] != profile:
                h.app._tracker_devices.pop(device_code, None)
                h.send_json({"ok": True, "status": "expired"})
                return
        cfg = h.app.config
        try:
            res = TraktClient.poll_device_token(
                getattr(cfg, "trakt_client_id", ""),
                getattr(cfg, "trakt_client_secret", ""),
                device_code,
            )
            if res["status"] != "authorized":
                if res["status"] == "expired":
                    with h.app._tracker_lock:
                        h.app._tracker_devices.pop(device_code, None)
                h.send_json({"ok": True, "status": res["status"]})
                return
            user_info = TraktClient.verify_token(getattr(cfg, "trakt_client_id", ""), res["access_token"])
            saved = h.app.progress.upsert_tracker_account(
                profile,
                "trakt",
                external_user_id=user_info["external_user_id"],
                external_username=user_info["external_username"],
                access_token=res["access_token"],
                refresh_token=res.get("refresh_token") or "",
                expires_at=res.get("expires_at") or 0.0,
                enabled=True,
            )
            with h.app._tracker_lock:
                h.app._tracker_devices.pop(device_code, None)
            h.send_json({"ok": True, "status": "authorized", "account": saved})
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))

    @staticmethod
    def trackers_callback(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        state_val = query.get("state", [""])[0]
        code_val = query.get("code", [""])[0]
        err_val = query.get("error", [""])[0]
        now = time.time()
        with h.app._tracker_lock:
            pending = h.app._tracker_oauth.pop(state_val, None) if state_val else None

        def send_popup_result(success: bool, title: str, message: str, provider_name: str = "") -> None:
            safe_title = html_mod.escape(title)
            safe_msg = html_mod.escape(message)
            payload_js = json.dumps({
                "type": "litejelly-tracker-auth",
                "ok": success,
                "provider": provider_name,
                "message": message,
            })
            doc = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                f"<title>{safe_title}</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#07090e;color:#f8fafc;"
                "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center}"
                ".box{max-width:420px;padding:28px;border-radius:16px;background:#111827;border:1px solid #1e293b}</style>"
                f"</head><body><div class='box'><h2>{safe_title}</h2><p>{safe_msg}</p>"
                "<script>try{if(window.opener){window.opener.postMessage("
                f"{payload_js},window.location.origin);}}"
                "setTimeout(function(){window.close();},1200);}catch(e){}</script></div></body></html>"
            ).encode("utf-8")
            h.send_bytes(doc, "text/html; charset=utf-8")

        if err_val:
            send_popup_result(False, "Authorization declined", err_val)
            return
        if not pending or pending["expires_at"] <= now or not code_val:
            send_popup_result(False, "Authorization expired", "Session state expired or code missing. Please retry.")
            return
        if viewer is not None and int(viewer["profile_id"]) != int(pending["profile_id"]):
            send_popup_result(False, "Account mismatch", "Signed-in account does not match the authorization request.")
            return

        provider = pending["provider"]
        cfg = h.app.config
        try:
            if provider == "anilist":
                tok = AniListClient.exchange_code(
                    getattr(cfg, "anilist_client_id", ""),
                    getattr(cfg, "anilist_client_secret", ""),
                    code_val,
                    pending["redirect_uri"],
                )
                user = AniListClient.verify_token(tok["access_token"])
            elif provider == "mal":
                tok = MalClient.exchange_code(
                    getattr(cfg, "mal_client_id", ""),
                    code_val,
                    pending["verifier"],
                    pending["redirect_uri"],
                )
                user = MalClient.verify_token(tok["access_token"])
            else:
                send_popup_result(False, "Unsupported provider", provider)
                return
            h.app.progress.upsert_tracker_account(
                pending["profile_id"],
                provider,
                external_user_id=user["external_user_id"],
                external_username=user["external_username"],
                access_token=tok["access_token"],
                refresh_token=tok.get("refresh_token") or "",
                expires_at=tok.get("expires_at") or 0.0,
                enabled=True,
            )
            send_popup_result(True, "Connected", f"Signed in as {user['external_username']}.", provider)
        except TrackerError as exc:
            send_popup_result(False, "Connection failed", str(exc), provider)

    @staticmethod
    def trackers_disconnect(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        removed = h.app.progress.delete_tracker_account(profile, provider)
        h.send_json({"ok": True, "removed": removed})

    @staticmethod
    def trackers_search(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        provider = str(query.get("provider", [""])[0] or "").strip().lower()
        search_q = str(query.get("q", [""])[0] or "").strip()
        kind = str(query.get("kind", ["movie"])[0] or "movie").strip().lower()
        imdb_id = str(query.get("imdb_id", [""])[0] or "").strip()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        if not search_q and not imdb_id:
            h.send_json({"results": []})
            return
        cfg = h.app.config
        account = h.app.progress.get_tracker_account(profile, provider, include_secrets=True) or {}
        try:
            if provider == "anilist":
                results = AniListClient.search(search_q)
            elif provider == "mal":
                results = MalClient.search(
                    search_q,
                    access_token=account.get("access_token") or "",
                    client_id=getattr(cfg, "mal_client_id", ""),
                )
            else:
                results = TraktClient.search(
                    getattr(cfg, "trakt_client_id", ""),
                    search_q,
                    kind=kind,
                    imdb_id=imdb_id,
                )
            h.send_json({"results": results})
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))

    @staticmethod
    def _resolve_item_videos(app, viewer, item_id: str) -> tuple[str, list]:
        vid = app.library.get(item_id)
        if vid is not None:
            if not _user_allows_video(app, viewer, vid):
                return "", []
            return item_key_for_video(vid), [vid]
        eps = [v for v in app.library.videos if v.series_id == item_id and _user_allows_video(app, viewer, v)]
        if eps:
            eps.sort(key=episode_order)
            return item_id, eps
        return "", []

    @staticmethod
    def trackers_item(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        item_id = str(query.get("id", [""])[0] or "").strip()
        item_key, vids = Routes._resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        first = vids[0]
        kind = classify_media_kind(first)
        mappings = h.app.progress.list_tracker_mappings(item_key)
        synced = h.app.progress.list_tracker_synced_for_videos(profile, [v.id for v in vids])
        h.send_json({
            "item_key": item_key,
            "media_kind": kind,
            "providers": list(applicable_providers(kind)),
            "mappings": mappings,
            "synced": synced,
        })

    @staticmethod
    def trackers_match(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        item_id = str(body.get("id") or "").strip()
        item_key, vids = Routes._resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        ext_id = str(body.get("external_id") or "").strip()
        if not ext_id:
            removed = h.app.progress.delete_tracker_mapping(item_key, provider)
            h.send_json({"ok": True, "removed": removed})
            return
        year_val = body.get("year")
        try:
            year = int(year_val) if year_val not in (None, "") else None
        except (TypeError, ValueError):
            year = None
        saved = h.app.progress.set_tracker_mapping(
            item_key,
            provider,
            ext_id,
            media_type=classify_media_kind(vids[0]),
            title=str(body.get("title") or ""),
            year=year,
        )
        h.send_json({"ok": True, "mapping": saved})

    @staticmethod
    def trackers_sync(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        item_id = str(body.get("id") or "").strip()
        _item_key, vids = Routes._resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider and provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        providers = (provider,) if provider else None
        target_video = vids[-1] if len(vids) > 1 and body.get("episode_id") is None else vids[0]
        ep_id = str(body.get("episode_id") or "").strip()
        if ep_id:
            match = next((v for v in vids if v.id == ep_id), None)
            if match is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Episode not found")
                return
            target_video = match
        elif len(vids) > 1:
            prog = h.app.progress.all(profile)
            watched = [v for v in vids if (prog.get(v.id) or {}).get("finished")]
            target_video = watched[-1] if watched else vids[0]

        queued = h.app.trackers.record_progress(
            profile, target_video, 1, 1, finished=True, manual=True, providers=providers,
        )
        h.send_json({
            "ok": True,
            "queued": queued,
            "queue_count": h.app.progress.count_tracker_queue(profile),
        })

    @staticmethod
    def preferences_post(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        updates = body.get("preferences") if isinstance(body.get("preferences"), dict) else body
        for key, value in list(updates.items())[:20]:
            if key == "profile":
                continue
            try:
                encoded = json.dumps(value)
            except (TypeError, ValueError):
                continue
            if len(encoded) <= 4096:
                h.app.progress.set_preference(profile, str(key), value)
        h.send_json({"ok": True, "preferences": h.app.progress.get_preferences(profile)})

    # -- Watch-progress trackers (AniList / MAL / Trakt) -----------------
    @staticmethod
    def _tracker_capabilities(app) -> dict:
        cfg = app.config
        return {
            "anilist": {
                "oauth": bool(getattr(cfg, "anilist_client_id", "") and getattr(cfg, "anilist_client_secret", "")),
                "manual": True,
            },
            "mal": {
                "oauth": bool(getattr(cfg, "mal_client_id", "")),
            },
            "trakt": {
                "device": bool(getattr(cfg, "trakt_client_id", "") and getattr(cfg, "trakt_client_secret", "")),
            },
        }

    @staticmethod
    def _request_origin(h) -> str:
        host = (h.headers.get("Host") or "").strip()
        if not host:
            host = f"127.0.0.1:{getattr(h.app.config, 'port', 8000)}"
        proto = (h.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
        if proto not in ("http", "https"):
            proto = "http"
        return f"{proto}://{host}"

    @staticmethod
    def trackers_list(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        h.send_json({
            "accounts": h.app.progress.list_tracker_accounts(profile, include_secrets=False),
            "capabilities": Routes._tracker_capabilities(h.app),
            "scrobble_percent": int(getattr(h.app.config, "tracker_scrobble_percent", 85)),
            "queue_count": h.app.progress.count_tracker_queue(profile),
        })

    @staticmethod
    def trackers_connect(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        action = str(body.get("action") or "token").strip().lower()
        cfg = h.app.config

        if action == "toggle":
            existing = h.app.progress.get_tracker_account(profile, provider, include_secrets=True)
            if not existing or not existing.get("access_token"):
                h.send_api_error(HTTPStatus.BAD_REQUEST, "Tracker account is not connected")
                return
            saved = h.app.progress.upsert_tracker_account(
                profile,
                provider,
                external_user_id=existing["external_user_id"],
                external_username=existing["external_username"],
                access_token=existing["access_token"],
                refresh_token=existing["refresh_token"],
                expires_at=existing["expires_at"],
                meta=existing.get("meta") or {},
                enabled=bool(body.get("enabled", True)),
            )
            h.send_json({"ok": True, "account": saved})
            return

        try:
            if action == "token":
                if provider != "anilist":
                    h.send_api_error(HTTPStatus.BAD_REQUEST, f"{provider} requires OAuth sign-in")
                    return
                token = str(body.get("token") or "").strip()
                if not token:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Access token is required")
                    return
                info = AniListClient.verify_token(token)
                saved = h.app.progress.upsert_tracker_account(
                    profile,
                    "anilist",
                    external_user_id=info["external_user_id"],
                    external_username=info["external_username"],
                    access_token=token,
                    enabled=True,
                )
                h.send_json({"ok": True, "account": saved})
                return

            if action == "oauth":
                redirect_uri = f"{Routes._request_origin(h)}/api/trackers/callback?provider={provider}"
                oauth_state = secrets.token_urlsafe(24)
                verifier = ""
                if provider == "anilist":
                    cid = getattr(cfg, "anilist_client_id", "")
                    csec = getattr(cfg, "anilist_client_secret", "")
                    if not cid or not csec:
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "AniList OAuth client is not configured in Admin")
                        return
                    auth_url = AniListClient.build_auth_url(cid, redirect_uri, oauth_state)
                elif provider == "mal":
                    cid = getattr(cfg, "mal_client_id", "")
                    if not cid:
                        h.send_api_error(HTTPStatus.BAD_REQUEST, "MyAnimeList Client ID is not configured in Admin")
                        return
                    verifier = MalClient.create_pkce_verifier()
                    auth_url = MalClient.build_auth_url(cid, redirect_uri, verifier, oauth_state)
                else:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Use device flow for Trakt")
                    return

                now = time.time()
                with h.app._tracker_lock:
                    h.app._tracker_oauth = {
                        k: v for k, v in h.app._tracker_oauth.items() if v["expires_at"] > now
                    }
                    h.app._tracker_oauth[oauth_state] = {
                        "provider": provider,
                        "profile_id": profile,
                        "verifier": verifier,
                        "redirect_uri": redirect_uri,
                        "expires_at": now + 900,
                    }
                h.send_json({"ok": True, "auth_url": auth_url, "redirect_uri": redirect_uri})
                return

            if action == "start_device":
                if provider != "trakt":
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Device code flow is for Trakt")
                    return
                started = TraktClient.start_device_code(getattr(cfg, "trakt_client_id", ""))
                code = started["device_code"]
                now = time.time()
                with h.app._tracker_lock:
                    h.app._tracker_devices = {
                        k: v for k, v in h.app._tracker_devices.items() if v["expires_at"] > now
                    }
                    h.app._tracker_devices[code] = {
                        "profile_id": profile,
                        "expires_at": now + started["expires_in"],
                    }
                h.send_json({
                    "ok": True,
                    "device_code": code,
                    "user_code": started["user_code"],
                    "verification_url": started["verification_url"],
                    "expires_in": started["expires_in"],
                    "interval": started["interval"],
                    "qr_svg": qr_svg(started["verification_url"]),
                })
                return
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))
            return

        h.send_api_error(HTTPStatus.BAD_REQUEST, "Unsupported tracker action")

    @staticmethod
    def trackers_poll(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        provider = str(body.get("provider") or "trakt").strip().lower()
        device_code = str(body.get("device_code") or "").strip()
        if provider != "trakt" or not device_code:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Trakt device_code is required")
            return
        now = time.time()
        with h.app._tracker_lock:
            pending = h.app._tracker_devices.get(device_code)
            if not pending or pending["expires_at"] <= now or pending["profile_id"] != profile:
                h.app._tracker_devices.pop(device_code, None)
                h.send_json({"ok": True, "status": "expired"})
                return
        cfg = h.app.config
        try:
            res = TraktClient.poll_device_token(
                getattr(cfg, "trakt_client_id", ""),
                getattr(cfg, "trakt_client_secret", ""),
                device_code,
            )
            if res["status"] != "authorized":
                if res["status"] == "expired":
                    with h.app._tracker_lock:
                        h.app._tracker_devices.pop(device_code, None)
                h.send_json({"ok": True, "status": res["status"]})
                return
            user_info = TraktClient.verify_token(getattr(cfg, "trakt_client_id", ""), res["access_token"])
            saved = h.app.progress.upsert_tracker_account(
                profile,
                "trakt",
                external_user_id=user_info["external_user_id"],
                external_username=user_info["external_username"],
                access_token=res["access_token"],
                refresh_token=res.get("refresh_token") or "",
                expires_at=res.get("expires_at") or 0.0,
                enabled=True,
            )
            with h.app._tracker_lock:
                h.app._tracker_devices.pop(device_code, None)
            h.send_json({"ok": True, "status": "authorized", "account": saved})
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))

    @staticmethod
    def trackers_callback(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        state_val = query.get("state", [""])[0]
        code_val = query.get("code", [""])[0]
        err_val = query.get("error", [""])[0]
        now = time.time()
        with h.app._tracker_lock:
            pending = h.app._tracker_oauth.pop(state_val, None) if state_val else None

        def send_popup_result(success: bool, title: str, message: str, provider_name: str = "") -> None:
            safe_title = html_mod.escape(title)
            safe_msg = html_mod.escape(message)
            payload_js = json.dumps({
                "type": "litejelly-tracker-auth",
                "ok": success,
                "provider": provider_name,
                "message": message,
            })
            doc = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                f"<title>{safe_title}</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#07090e;color:#f8fafc;"
                "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center}"
                ".box{max-width:420px;padding:28px;border-radius:16px;background:#111827;border:1px solid #1e293b}</style>"
                f"</head><body><div class='box'><h2>{safe_title}</h2><p>{safe_msg}</p>"
                "<script>try{if(window.opener){window.opener.postMessage("
                f"{payload_js},window.location.origin);}}"
                "setTimeout(function(){window.close();},1200);}catch(e){}</script></div></body></html>"
            ).encode("utf-8")
            h.send_bytes(doc, "text/html; charset=utf-8")

        if err_val:
            send_popup_result(False, "Authorization declined", err_val)
            return
        if not pending or pending["expires_at"] <= now or not code_val:
            send_popup_result(False, "Authorization expired", "Session state expired or code missing. Please retry.")
            return
        if viewer is not None and int(viewer["profile_id"]) != int(pending["profile_id"]):
            send_popup_result(False, "Account mismatch", "Signed-in account does not match the authorization request.")
            return

        provider = pending["provider"]
        cfg = h.app.config
        try:
            if provider == "anilist":
                tok = AniListClient.exchange_code(
                    getattr(cfg, "anilist_client_id", ""),
                    getattr(cfg, "anilist_client_secret", ""),
                    code_val,
                    pending["redirect_uri"],
                )
                user = AniListClient.verify_token(tok["access_token"])
            elif provider == "mal":
                tok = MalClient.exchange_code(
                    getattr(cfg, "mal_client_id", ""),
                    code_val,
                    pending["verifier"],
                    pending["redirect_uri"],
                )
                user = MalClient.verify_token(tok["access_token"])
            else:
                send_popup_result(False, "Unsupported provider", provider)
                return
            h.app.progress.upsert_tracker_account(
                pending["profile_id"],
                provider,
                external_user_id=user["external_user_id"],
                external_username=user["external_username"],
                access_token=tok["access_token"],
                refresh_token=tok.get("refresh_token") or "",
                expires_at=tok.get("expires_at") or 0.0,
                enabled=True,
            )
            send_popup_result(True, "Connected", f"Signed in as {user['external_username']}.", provider)
        except TrackerError as exc:
            send_popup_result(False, "Connection failed", str(exc), provider)

    @staticmethod
    def trackers_disconnect(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        removed = h.app.progress.delete_tracker_account(profile, provider)
        h.send_json({"ok": True, "removed": removed})

    @staticmethod
    def trackers_search(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        provider = str(query.get("provider", [""])[0] or "").strip().lower()
        search_q = str(query.get("q", [""])[0] or "").strip()
        kind = str(query.get("kind", ["movie"])[0] or "movie").strip().lower()
        imdb_id = str(query.get("imdb_id", [""])[0] or "").strip()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        if not search_q and not imdb_id:
            h.send_json({"results": []})
            return
        cfg = h.app.config
        account = h.app.progress.get_tracker_account(profile, provider, include_secrets=True) or {}
        try:
            if provider == "anilist":
                results = AniListClient.search(search_q)
            elif provider == "mal":
                results = MalClient.search(
                    search_q,
                    access_token=account.get("access_token") or "",
                    client_id=getattr(cfg, "mal_client_id", ""),
                )
            else:
                results = TraktClient.search(
                    getattr(cfg, "trakt_client_id", ""),
                    search_q,
                    kind=kind,
                    imdb_id=imdb_id,
                )
            h.send_json({"results": results})
        except TrackerError as exc:
            h.send_api_error(HTTPStatus.BAD_GATEWAY if exc.retryable else HTTPStatus.BAD_REQUEST, str(exc))

    @staticmethod
    def _resolve_item_videos(app, viewer, item_id: str) -> tuple[str, list]:
        vid = app.library.get(item_id)
        if vid is not None:
            if not _user_allows_video(app, viewer, vid):
                return "", []
            return item_key_for_video(vid), [vid]
        eps = [v for v in app.library.videos if v.series_id == item_id and _user_allows_video(app, viewer, v)]
        if eps:
            eps.sort(key=episode_order)
            return item_id, eps
        return "", []

    @staticmethod
    def trackers_item(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
            return
        item_id = str(query.get("id", [""])[0] or "").strip()
        item_key, vids = Routes._resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        first = vids[0]
        kind = classify_media_kind(first)
        mappings = h.app.progress.list_tracker_mappings(item_key)
        synced = h.app.progress.list_tracker_synced_for_videos(profile, [v.id for v in vids])
        h.send_json({
            "item_key": item_key,
            "media_kind": kind,
            "providers": list(applicable_providers(kind)),
            "mappings": mappings,
            "synced": synced,
        })

    @staticmethod
    def trackers_match(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        item_id = str(body.get("id") or "").strip()
        item_key, vids = Routes._resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        ext_id = str(body.get("external_id") or "").strip()
        if not ext_id:
            removed = h.app.progress.delete_tracker_mapping(item_key, provider)
            h.send_json({"ok": True, "removed": removed})
            return
        year_val = body.get("year")
        try:
            year = int(year_val) if year_val not in (None, "") else None
        except (TypeError, ValueError):
            year = None
        saved = h.app.progress.set_tracker_mapping(
            item_key,
            provider,
            ext_id,
            media_type=classify_media_kind(vids[0]),
            title=str(body.get("title") or ""),
            year=year,
        )
        h.send_json({"ok": True, "mapping": saved})

    @staticmethod
    def trackers_sync(h, query):
        if h.cross_site_write():
            return
        ok, viewer = h.require_viewer()
        if not ok:
            return
        body = h.read_json_body()
        if body is None:
            return
        profile = Routes._profile(h, body.get("profile"), viewer=viewer)
        if profile is None:
            return
        item_id = str(body.get("id") or "").strip()
        _item_key, vids = Routes._resolve_item_videos(h.app, viewer, item_id)
        if not vids:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Item not found")
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider and provider not in TRACKER_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown tracker provider")
            return
        providers = (provider,) if provider else None
        target_video = vids[-1] if len(vids) > 1 and body.get("episode_id") is None else vids[0]
        ep_id = str(body.get("episode_id") or "").strip()
        if ep_id:
            match = next((v for v in vids if v.id == ep_id), None)
            if match is None:
                h.send_api_error(HTTPStatus.NOT_FOUND, "Episode not found")
                return
            target_video = match
        elif len(vids) > 1:
            prog = h.app.progress.all(profile)
            watched = [v for v in vids if (prog.get(v.id) or {}).get("finished")]
            target_video = watched[-1] if watched else vids[0]

        queued = h.app.trackers.record_progress(
            profile, target_video, 1, 1, finished=True, manual=True, providers=providers,
        )
        h.send_json({
            "ok": True,
            "queued": queued,
            "queue_count": h.app.progress.count_tracker_queue(profile),
        })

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
        video = h.app.library.get(video_id) if video_id else None
        if not video_id or video is None or not _user_allows_video(h.app, viewer, video):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown video id")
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
    def playback(h, query):
        ok, viewer = h.require_viewer()
        if not ok:
            return
        profile = Routes._profile(h, query.get("profile", [""])[0], viewer=viewer)
        if profile is None:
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
        h.pump_process(cmd, label=label)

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
            h.serve_static_file(thumb, cache_control="public, max-age=604800",
                                content_type="image/jpeg")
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

        h.serve_static_file(target, cache_control="public, max-age=604800")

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
            if not is_admin and video.category != "unrecognized":
                h.send_api_error(
                    HTTPStatus.FORBIDDEN,
                    "Only unrecognized items can be searched by viewers",
                )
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
        video_id = str(body.get("id") or "")
        if video_id:
            video = app.library.get(video_id)
            if video is not None and not _user_allows_video(app, viewer, video):
                h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
                return
        status, err, result = apply_library_identify(
            app, body, require_unrecognized=not is_admin)
        if result is None:
            h.send_api_error(status, err)
            return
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
        h.serve_static_file(target, cache_control="public, max-age=604800")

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
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        track_id = query.get("track", [""])[0]
        offset = _query_seconds(h, query, "offset")
        if offset is None:
            return

        fmt = (query.get("format", ["vtt"])[0] or "vtt").strip().lower()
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
        video, path = h.app.resolve_video(query, viewer=viewer)
        if path is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Video not found")
            return
        tracks = discover_subtitles(path, h.app.tools.probe(path))
        h.send_json({"id": video.id, "subtitles": [t.to_dict() for t in tracks]})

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
    def subtitle_search(h, query):
        """Ask OpenSubtitles what it has for this file.

        Admin-only like the upload, because the result of picking one is a
        file written into a media folder, and because searching spends the
        account's own rate limit.
        """
        if not h.require_admin(query, write=False):
            return
        video, path = h.app.resolve_video(query)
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
        h.send_json({"ok": True, "query": text, "language": language,
                     "results": [c.to_dict() for c in found]})

    @staticmethod
    def subtitle_fetch(h, query):
        """Download one of those results and keep it beside the video."""
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        video, path = h.app.resolve_video({"id": [str(body.get("id") or "")]})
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


class RequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15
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
        log.info("%s - %s", self.address_string(), fmt % args)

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
            handler = self.app.routes.get((lookup, path))
            if handler is not None:
                handler(self, query)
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

    def start_session(self, username: str) -> None:
        token = self.app.sessions.create(username)
        cookie = admin_auth.build_cookie(token, int(self.app.sessions.lifetime))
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
            payload = path.read_bytes()
        except OSError:
            self.send_api_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self.begin_response(HTTPStatus.NOT_MODIFIED, {"ETag": etag, "Cache-Control": cache_control})
            return

        if content_type is None:
            content_type, _ = mimetypes.guess_type(str(path))
            content_type = content_type or "application/octet-stream"
            if content_type.startswith("text/") or "javascript" in content_type or "json" in content_type:
                content_type += "; charset=utf-8"

        self.send_bytes(
            payload, content_type,
            cache_control=cache_control,
            extra={
                "ETag": etag,
                "Last-Modified": formatdate(stat.st_mtime, usegmt=True),
            },
        )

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
        super().__init__(address, handler_cls)

    def process_request(self, request, client_address):
        """Bound active connection threads and fail fast when every slot is occupied."""
        if not self._request_slots.acquire(blocking=False):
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
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        """Release capacity even when request handling or connection cleanup fails."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, DISCONNECT_ERRORS):
            return
        log.debug("Connection error from %s: %s", client_address, exc)


def create_server(app: Application) -> LiteJellyHTTPServer:
    return LiteJellyHTTPServer((app.config.host, app.config.port), RequestHandler, app)
