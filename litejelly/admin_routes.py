"""Admin and account routes: the handlers that decide what the server shares.

Every handler here except the page, session, setup, login and logout calls
``require_admin`` first; writes also require a same-origin request.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
from http import HTTPStatus
from pathlib import Path

from . import admin as admin_auth
from . import auth as admin_accounts
from . import logs as log_setup
from . import settings as user_settings
from .config import load_config
from .extensions import ExtensionInstallError
from .ffmpeg import HWACCEL_CHOICES
from .metadata import (
    BACKDROP_NAMES,
    POSTER_NAMES,
    VALID_CATEGORIES,
    ArtworkIndex,
    write_nfo,
)
from .opensubtitles import Account as OpenSubtitlesAccount, OpenSubtitlesError
from .paths import resolve_media_dir
from .providers import ALL_PROVIDERS, KEY_PROVIDERS, check_key, check_provider, download_local_artwork
from .store import ALL_USER_CATEGORIES, ProfileError, UnknownProfile

log = logging.getLogger("litejelly.admin")


def get_local_ip() -> str:
    """The LAN address to show; connecting a UDP socket sends no packets."""
    ips = get_local_ips()
    return ips[0] if ips else "127.0.0.1"


def get_local_ips() -> list[str]:
    """Non-loopback IPv4 addresses on this host, prioritizing private LAN/hotspot ranges."""
    found: list[str] = []
    seen: set[str] = set()
    iface_names: dict[str, str] = {}

    def add(addr: str, iface: str = "") -> None:
        text = str(addr or "").strip()
        if not text or text in seen:
            if text and iface and text not in iface_names:
                iface_names[text] = iface
            return
        try:
            ip_obj = ipaddress.IPv4Address(text)
        except ipaddress.AddressValueError:
            return
        if ip_obj.is_loopback or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_link_local:
            return
        seen.add(text)
        if iface:
            iface_names[text] = iface
        found.append(text)

    if os.name != "nt":
        # Discovers secondary interfaces (Android Termux hotspot ap0/wlan1/swlan0,
        # USB tethering rndis0, Ethernet) even when default route uses cellular data.
        ip_bin = shutil.which("ip") or ("/system/bin/ip" if Path("/system/bin/ip").is_file() else None)
        if ip_bin:
            try:
                proc = subprocess.run(
                    [ip_bin, "-4", "-o", "addr", "show"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                    check=False,
                )
                for line in proc.stdout.splitlines():
                    m = re.match(r"^\d+:\s+([^\s]+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/", line.strip())
                    if m:
                        add(m.group(2), m.group(1).lower())
            except (OSError, subprocess.SubprocessError):
                pass
        elif shutil.which("ifconfig"):
            try:
                proc = subprocess.run(
                    ["ifconfig"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                    check=False,
                )
                cur_iface = ""
                for line in proc.stdout.splitlines():
                    hdr = re.match(r"^([A-Za-z0-9_.:-]+):", line)
                    if hdr:
                        cur_iface = hdr.group(1).lower()
                        continue
                    m = re.search(r"\binet\s+(?:addr:)?(\d+\.\d+\.\d+\.\d+)\b", line)
                    if m:
                        add(m.group(1), cur_iface)
            except (OSError, subprocess.SubprocessError):
                pass

    for probe_target in ("8.8.8.8", "192.168.43.254", "192.168.137.254"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.2)
                sock.connect((probe_target, 80))
                add(sock.getsockname()[0])
        except OSError:
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass

    def _priority(ip: str) -> tuple[int, int, str]:
        iface = iface_names.get(ip, "")
        # Push cellular interfaces (rmnet/ccmni/pdp) below local Wi-Fi/hotspot NICs.
        is_cellular = 1 if iface.startswith(("rmnet", "ccmni", "pdp", "wwan")) else 0
        if ip.startswith("192.168."):
            return (is_cellular, 0, ip)
        if ip.startswith("172."):
            return (is_cellular, 1, ip)
        if ip.startswith("10."):
            return (is_cellular, 2, ip)
        return (is_cellular, 3, ip)

    found.sort(key=_priority)
    return found or ["127.0.0.1"]


def _cached_shows(app) -> list[dict]:
    """One entry per series, for the admin page's per-show cache reset."""
    seen: dict[str, dict] = {}
    for video in app.library.videos:
        if not video.series_id or video.series_id in seen:
            continue
        seen[video.series_id] = {
            "series_id": video.series_id,
            "title": video.title or video.name,
            "category": video.category,
        }
    return sorted(seen.values(), key=lambda row: row["title"].lower())


def _drive_roots() -> list[dict]:
    """Top level of the directory picker: drive letters on Windows, common roots elsewhere."""
    if os.name != "nt":
        roots: list[dict] = []
        seen: set[str] = set()
        candidates = [
            ("/", "/"),
            (f"Home ({Path.home().name})", str(Path.home())),
            ("Shared storage (~/storage/shared)", str(Path.home() / "storage" / "shared")),
            ("Shared storage (/storage/emulated/0)", "/storage/emulated/0"),
        ]
        for label, raw in candidates:
            if raw in seen:
                continue
            try:
                if os.path.isdir(raw):
                    seen.add(raw)
                    roots.append({"name": label, "path": raw})
            except OSError:
                continue
        return roots or [{"name": "/", "path": "/"}]
    roots = []
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{letter}:\\"
        if os.path.exists(candidate):
            roots.append({"name": candidate, "path": candidate})
    return roots


def _save_and_apply(app, app_dir: Path, previous: dict, updated: dict) -> list[str]:
    """Persist and apply settings together; a failed apply restores the previous file."""
    user_settings.save_overrides(app_dir, updated)
    try:
        # Startup flags (--local, --port, --dir) outrank saved settings for the whole run.
        new_config, warnings = load_config(app_dir, getattr(app, "cli_args", None))
        app.apply_config(new_config)
    except BaseException:
        user_settings.save_overrides(app_dir, previous)
        raise
    return warnings


def apply_library_identify(
    app,
    body: dict,
    *,
    require_unrecognized: bool = False,
) -> tuple[int, str, dict | None]:
    """Write a standard Kodi .nfo (+ optional artwork) and force-rescan.

    When ``require_unrecognized`` is True, refuses to modify anything whose
    library category is already recognized (enforcing viewer boundaries).
    """
    scope = str(body.get("scope") or "").strip().lower()
    kind = str(body.get("kind") or "").strip().lower()
    title = str(body.get("title") or "").strip()[:300]
    if scope not in ("folder", "file"):
        return (HTTPStatus.BAD_REQUEST, "Scope must be 'folder' or 'file'", None)
    if kind not in VALID_CATEGORIES:
        return (HTTPStatus.BAD_REQUEST, "Kind must be movies, shows, or anime", None)
    if not title:
        return (HTTPStatus.BAD_REQUEST, "Title is required", None)

    year = None
    if body.get("year") not in (None, ""):
        try:
            year_val = int(body["year"])
            if 1800 <= year_val <= 2200:
                year = year_val
            else:
                raise ValueError
        except (TypeError, ValueError):
            return (HTTPStatus.BAD_REQUEST, "Year must be between 1800 and 2200", None)

    poster_url = str(body.get("poster_url") or "").strip()
    backdrop_url = str(body.get("backdrop_url") or "").strip()
    art = ArtworkIndex()
    old_targets: list[tuple[str, str]] = []

    if scope == "folder":
        if body.get("dir_index") in (None, "") and body.get("video_id"):
            anchor = app.library.get(str(body.get("video_id") or ""))
            if anchor is None or not anchor.folder:
                return (HTTPStatus.BAD_REQUEST, "Video folder not found", None)
            dir_index = anchor.dir_index
            folder = anchor.folder
        else:
            try:
                dir_index = int(body.get("dir_index"))
            except (TypeError, ValueError):
                return (HTTPStatus.BAD_REQUEST, "Valid directory index is required", None)
            folder = str(body.get("folder") or "").strip().strip("/\\")
        if not folder or dir_index < 0 or dir_index >= len(app.config.media_dirs):
            return (HTTPStatus.BAD_REQUEST, "Valid subfolder is required", None)
        root = Path(app.config.media_dirs[dir_index].path).resolve()
        target_dir = (root / folder).resolve()
        if not target_dir.is_relative_to(root) or target_dir == root or not target_dir.is_dir():
            return (HTTPStatus.BAD_REQUEST, "Folder not found inside media directory", None)

        matching = [
            v for v in app.library.videos
            if v.dir_index == dir_index and v.folder == folder
        ]
        if require_unrecognized and (
            not matching or any(v.category != "unrecognized" for v in matching)
        ):
            return (
                HTTPStatus.FORBIDDEN,
                "Only unrecognized items can be identified by viewers",
                None,
            )
        for v in matching:
            old_targets.append((v.title, v.category))
        try:
            if kind in ("shows", "anime"):
                movie_nfo = target_dir / "movie.nfo"
                if movie_nfo.is_file():
                    movie_nfo.unlink()
                nfo_path = write_nfo(
                    target_dir / "tvshow.nfo",
                    root_tag="tvshow",
                    title=title,
                    showtitle=title,
                    category=kind,
                    year=year,
                )
            else:
                for old_name in ("tvshow.nfo", "series.nfo"):
                    old_path = target_dir / old_name
                    if old_path.is_file():
                        old_path.unlink()
                nfo_path = write_nfo(
                    target_dir / "movie.nfo",
                    root_tag="movie",
                    title=title,
                    category="movies",
                    year=year,
                )
        except OSError as exc:
            return (HTTPStatus.INTERNAL_SERVER_ERROR, f"Could not write .nfo: {exc}", None)

        if poster_url and art._match(target_dir, POSTER_NAMES) is None:
            download_local_artwork(poster_url, target_dir, "poster")
        if backdrop_url and art._match(target_dir, BACKDROP_NAMES) is None:
            download_local_artwork(backdrop_url, target_dir, "fanart")
    else:
        video = app.library.get(str(body.get("video_id") or ""))
        path = app.library.absolute_path(video) if video is not None else None
        if video is None or path is None:
            return (HTTPStatus.NOT_FOUND, "Video not found", None)
        if require_unrecognized and video.category != "unrecognized":
            return (
                HTTPStatus.FORBIDDEN,
                "Only unrecognized items can be identified by viewers",
                None,
            )
        old_targets.append((video.title, video.category))
        try:
            if kind == "movies":
                nfo_path = write_nfo(
                    path.with_suffix(".nfo"),
                    root_tag="movie",
                    title=title,
                    category="movies",
                    year=year if year is not None else video.year,
                )
            else:
                season = video.season
                if body.get("season") not in (None, ""):
                    season = max(0, int(body["season"]))
                episode = video.episode
                if body.get("episode") not in (None, ""):
                    episode = max(0, int(body["episode"]))
                ep_title = str(body.get("episode_title") or "").strip()[:300]
                nfo_path = write_nfo(
                    path.with_suffix(".nfo"),
                    root_tag="episodedetails",
                    title=ep_title or video.episode_title or title,
                    showtitle=title,
                    category=kind,
                    season=season if season is not None else 1,
                    episode=episode if episode is not None else 1,
                    year=year if year is not None else video.year,
                )
        except (TypeError, ValueError):
            return (HTTPStatus.BAD_REQUEST, "Season and episode must be whole numbers", None)
        except OSError as exc:
            return (HTTPStatus.INTERNAL_SERVER_ERROR, f"Could not write .nfo: {exc}", None)

        stem = path.stem
        if poster_url and art._match(path.parent, (f"{stem}-thumb", stem)) is None:
            download_local_artwork(poster_url, path.parent, f"{stem}-thumb")
        if backdrop_url and art._match(path.parent, (f"{stem}-fanart",)) is None:
            download_local_artwork(backdrop_url, path.parent, f"{stem}-fanart")

    if app.metadata is not None:
        for prev_title, prev_cat in set(old_targets + [(title, kind)]):
            if prev_cat in ("shows", "anime"):
                app.metadata.forget_series(prev_title, prev_cat == "anime")
        app.metadata.prune_artwork()

    app.library.scan(force=True)
    log.info("Wrote %s (%s: %s) and rescanned", nfo_path.name, kind, title)
    return (
        HTTPStatus.OK,
        "",
        {"ok": True, "nfo": nfo_path.name, "title": title, "category": kind},
    )


class AdminRoutes:
    """Admin handlers. Each receives the active RequestHandler and query dict."""

    @staticmethod
    def admin_page(h, query):
        # The page itself is public; it decides what to show from the session
        # state, and every endpoint behind it is guarded individually.
        h.serve_static_file(h.app.static_dir / "admin.html")

    @staticmethod
    def admin_session(h, query):
        """What the admin page should show: setup, login, or the settings."""
        app = h.app
        client = h.client_address[0] if h.client_address else ""
        if app.credentials is None and app.credentials_damaged:
            h.send_json({"state": "damaged"})
            return
        version = __import__("litejelly").__version__
        base_meta = {"server_name": app.config.server_name, "version": version}
        if app.credentials is None:
            can_here = admin_auth.is_loopback(client)
            payload = {
                **base_meta,
                "state": "setup",
                "can_set_up_here": can_here,
                "min_password_length": admin_accounts.MIN_PASSWORD_LENGTH,
            }
            if can_here:
                payload["port"] = app.config.port
            h.send_json(payload)
            return

        username = app.sessions.validate(admin_auth.session_token(h.headers))
        if username is None:
            locked = app.throttle.locked_for(client)
            h.send_json({
                **base_meta,
                "state": "login",
                "locked_seconds": int(locked),
            })
            return
        h.send_json({**base_meta, "state": "ready", "username": username})

    @staticmethod
    def admin_setup(h, query):
        """Create the first admin account. Only from the machine itself.

        Allowing this over the network would be a land grab: whoever reached a
        freshly started server first would own it.
        """
        app = h.app
        client = h.client_address[0] if h.client_address else ""
        if app.credentials is not None:
            h.send_api_error(HTTPStatus.CONFLICT, "An admin account already exists.")
            return
        if app.credentials_damaged:
            h.send_api_error(HTTPStatus.CONFLICT,
                             "The admin account file cannot be read. Run "
                             "'python server.py --reset-admin' on the server, then restart it.")
            return
        if not admin_auth.is_loopback(client):
            log.warning("Refused remote admin setup from %s", client)
            h.send_api_error(
                HTTPStatus.FORBIDDEN,
                "The first admin account must be created on the machine "
                "running LiteJelly.")
            return
        if not admin_auth.same_origin(h.headers, h.headers.get("Host", "")):
            h.send_api_error(HTTPStatus.FORBIDDEN, "Cross-site request refused.")
            return

        body = h.read_json_body()
        if body is None:
            return
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")

        errors = admin_accounts.check_username(username)
        errors += admin_accounts.check_password_strength(password)
        if errors:
            h.send_json({"ok": False, "errors": errors}, status=HTTPStatus.BAD_REQUEST)
            return

        credentials = admin_accounts.Credentials(
            username=username,
            password_hash=admin_accounts.hash_password(password),
            updated_at=time.time(),
        )
        try:
            admin_accounts.save_credentials(h.app.config.app_dir, credentials)
        except OSError as exc:
            h.send_api_error(HTTPStatus.INTERNAL_SERVER_ERROR,
                             f"Could not save the account: {exc}")
            return

        app.credentials = credentials
        log.info("Admin account created for %s", username)
        h.start_session(username)

    @staticmethod
    def admin_login(h, query):
        app = h.app
        client = h.client_address[0] if h.client_address else ""
        if app.credentials is None:
            h.send_api_error(HTTPStatus.CONFLICT, "No admin account exists yet.")
            return
        if not admin_auth.same_origin(h.headers, h.headers.get("Host", "")):
            h.send_api_error(HTTPStatus.FORBIDDEN, "Cross-site request refused.")
            return

        locked = app.throttle.locked_for(client)
        if locked > 0:
            h.send_json(
                {"ok": False, "errors": [f"Too many attempts. Try again in "
                                         f"{int(locked // 60) + 1} minutes."]},
                status=HTTPStatus.TOO_MANY_REQUESTS)
            return

        body = h.read_json_body()
        if body is None:
            return
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")

        # Compare both, and always run the hash, so a wrong username is not
        # measurably faster to reject than a wrong password.
        name_ok = hmac.compare_digest(
            username.encode("utf-8"),
            app.credentials.username.encode("utf-8"),
        )
        password_ok = admin_accounts.verify_password(password,
                                                     app.credentials.password_hash)
        if not (name_ok and password_ok):
            app.throttle.record_failure(client)
            remaining = app.throttle.remaining_attempts(client)
            log.warning("Failed admin sign-in from %s (%d attempts left)",
                        client, remaining)
            h.send_json({"ok": False, "errors": ["Incorrect username or password."],
                         "remaining_attempts": remaining},
                        status=HTTPStatus.UNAUTHORIZED)
            return

        app.throttle.record_success(client)
        log.info("Admin signed in from %s", client)
        h.start_session(username)

    @staticmethod
    def admin_logout(h, query):
        token = admin_auth.session_token(h.headers)
        h.app.sessions.revoke(token)
        h.send_json({"ok": True}, extra_headers={"Set-Cookie": admin_auth.clear_cookie(secure=h.is_https())})

    @staticmethod
    def admin_password(h, query):
        if not h.require_admin(query, write=True):
            return
        app = h.app
        body = h.read_json_body()
        if body is None:
            return

        current = str(body.get("current_password") or "")
        new_password = str(body.get("new_password") or "")
        username = str(body.get("username") or app.credentials.username).strip()

        if not admin_accounts.verify_password(current, app.credentials.password_hash):
            log.warning("Admin password change refused: current password wrong")
            h.send_json({"ok": False, "errors": ["Current password is incorrect."]},
                        status=HTTPStatus.UNAUTHORIZED)
            return

        errors = admin_accounts.check_username(username)
        errors += admin_accounts.check_password_strength(new_password)
        if errors:
            h.send_json({"ok": False, "errors": errors}, status=HTTPStatus.BAD_REQUEST)
            return

        credentials = admin_accounts.Credentials(
            username=username,
            password_hash=admin_accounts.hash_password(new_password),
            updated_at=time.time(),
        )
        try:
            admin_accounts.save_credentials(app.config.app_dir, credentials)
        except OSError as exc:
            h.send_api_error(HTTPStatus.INTERNAL_SERVER_ERROR,
                             f"Could not save the account: {exc}")
            return

        app.credentials = credentials
        # Every other session was authorised by the old password.
        app.sessions.revoke_all()
        log.info("Admin password changed; all sessions signed out")
        h.start_session(username)

    @staticmethod
    def admin_settings_get(h, query):
        if not h.require_admin(query):
            return
        config = h.app.config
        h.send_json({
            "settings": config.to_admin_dict(),
            "overrides": user_settings.load_overrides(config.app_dir),
            "content_types": list(user_settings.CONTENT_TYPES),
            "presets": list(user_settings.PRESETS),
            "hwaccels": list(HWACCEL_CHOICES),
            "restart_required_fields": list(user_settings.RESTART_REQUIRED),
            "settings_file": str(user_settings.settings_path(config.app_dir)),
            "library": h.app.library.status,
            "local_ip": get_local_ip(),
            "mdns": h.app.mdns.status() if getattr(h.app, "mdns", None) is not None else {
                "enabled": False, "active": False, "hostname": "litejelly.local", "url": "", "ips": [], "error": "",
            },
            "metadata": {
                "enabled": h.app.metadata is not None,
                "records": h.app.metadata.cache.count() if h.app.metadata else 0,
                "shows": _cached_shows(h.app),
            },
            "hls": h.app.hls.status() if getattr(h.app, "hls", None) is not None else {
                "bytes": 0, "max_bytes": config.hls_max_cache_mb * 1024 * 1024,
                "sessions": 0, "active": 0,
            },
            "images": h.app.images.status() if getattr(h.app, "images", None) is not None else {
                "available": False, "webp": False, "version": "",
                "bytes": 0, "max_bytes": config.image_max_cache_mb * 1024 * 1024, "files": 0,
            },
            "ffmpeg": {
                "available": h.app.tools.available,
                "can_probe": h.app.tools.can_probe,
                "ffmpeg_path": str(h.app.tools.ffmpeg or ""),
                "ffprobe_path": str(h.app.tools.ffprobe or ""),
            },
            "version": __import__("litejelly").__version__,
        })

    @staticmethod
    def admin_settings_post(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return

        clean, errors = user_settings.validate(body)
        if errors:
            h.send_json({"ok": False, "errors": errors}, status=HTTPStatus.BAD_REQUEST)
            return
        if not clean:
            h.send_json({"ok": False, "errors": ["Nothing to save"]},
                        status=HTTPStatus.BAD_REQUEST)
            return

        app_dir = h.app.config.app_dir
        existing = user_settings.load_overrides(app_dir)

        # The form posts every field, including ones the user never touched.
        # Compare the restart-required ones against what is actually running so
        # a no-op save neither persists a temporary CLI override nor claims a
        # restart is needed.
        running = {
            "port": h.app.config.port,
            "host": h.app.config.host,
            "log_to_file": h.app.config.log_to_file,
            "log_max_mb": h.app.config.log_max_mb,
            "log_backups": h.app.config.log_backups,
        }
        for key, current in running.items():
            if key in clean and clean[key] == current and key not in existing:
                del clean[key]
        needs_restart = user_settings.restart_required(running, clean)

        merged = dict(existing)
        for key, value in clean.items():
            if key == "transcode" and isinstance(existing.get("transcode"), dict):
                combined = dict(existing["transcode"])
                combined.update(value)
                merged["transcode"] = combined
            else:
                merged[key] = value

        try:
            warnings = _save_and_apply(h.app, app_dir, existing, merged)
        except Exception as exc:
            log.exception("Settings were not applied")
            h.send_json({"ok": False, "errors": [
                f"Settings were not applied, and the previous ones are still in use: {exc}"]},
                status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        h.send_json({
            "ok": True,
            "settings": h.app.config.to_admin_dict(),
            "warnings": warnings,
            "restart_required": needs_restart,
        })

    @staticmethod
    def admin_browse(h, query):
        """List subdirectories so the admin page can offer a picker."""
        if not h.require_admin(query):
            return
        raw = query.get("path", [""])[0]
        if not raw.strip():
            roots = _drive_roots()
            h.send_json({"path": "", "parent": None, "entries": roots})
            return

        target, kind, err = resolve_media_dir(raw)
        if target is None:
            status = (
                HTTPStatus.FORBIDDEN if kind == "permission"
                else HTTPStatus.BAD_REQUEST if kind == "not_dir"
                else HTTPStatus.NOT_FOUND
            )
            h.send_api_error(status, err or "No such directory")
            return

        entries = []
        try:
            for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                if child.name.startswith("."):
                    continue
                try:
                    if child.is_dir():
                        entries.append({"name": child.name, "path": str(child)})
                except OSError:
                    continue
        except OSError as exc:
            h.send_api_error(HTTPStatus.FORBIDDEN, f"Cannot list directory: {exc}")
            return

        parent = str(target.parent) if target.parent != target else ""
        h.send_json({"path": str(target), "parent": parent, "entries": entries})

    @staticmethod
    def admin_logs(h, query):
        if not h.require_admin(query):
            return
        config = h.app.config
        try:
            limit = int(query.get("lines", ["300"])[0])
        except (TypeError, ValueError):
            limit = 300
        limit = max(1, min(limit, 2000))
        level = query.get("level", [""])[0]

        path = log_setup.log_path(config.app_dir)
        h.send_json({
            "entries": log_setup.read_entries(config.app_dir, limit, level),
            # Name only. Whoever can reach this page knows where it installed
            # LiteJelly, so the absolute path just puts the host's layout on screen.
            "file": log_setup.LOG_FILE,
            "folder": log_setup.LOG_DIR,
            "exists": path.is_file(),
            "size": log_setup.file_size(),
            "to_file": config.log_to_file,
            "to_console": config.log_to_console,
            "verbosity": config.log_verbosity,
            "verbosity_options": list(log_setup.VERBOSITY),
            "view_levels": list(log_setup.VIEW_LEVELS),
        })

    @staticmethod
    def admin_logs_clear(h, query):
        if not h.require_admin(query, write=True):
            return
        path = log_setup.log_path(h.app.config.app_dir)
        try:
            if path.is_file():
                # Truncate rather than unlink: the handler holds it open.
                with open(path, "w", encoding="utf-8"):
                    pass
        except OSError as exc:
            h.send_api_error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Could not clear: {exc}")
            return
        log.info("Log file cleared from the admin page")
        h.send_json({"ok": True})

    @staticmethod
    def admin_settings_export(h, query):
        """Hand back settings.json so an install can be rebuilt after a wipe."""
        if not h.require_admin(query):
            return
        overrides = user_settings.load_overrides(h.app.config.app_dir)
        payload = json.dumps(overrides, indent=2, ensure_ascii=False).encode("utf-8")
        stamp = time.strftime("%Y%m%d")
        h.send_bytes(
            payload,
            content_type="application/json; charset=utf-8",
            cache_control="no-store",
            extra={"Content-Disposition":
                   f'attachment; filename="litejelly-settings-{stamp}.json"'},
        )

    @staticmethod
    def admin_settings_import(h, query):
        """Replace the saved settings with an exported file.

        Credentials are not part of settings.json, so a restore can never
        carry an account from one machine to another.
        """
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        incoming = body.get("settings") if isinstance(body.get("settings"), dict) else body

        clean, errors = user_settings.validate(incoming)
        if errors:
            h.send_json({"ok": False, "errors": errors}, status=HTTPStatus.BAD_REQUEST)
            return
        if not clean:
            h.send_json({"ok": False, "errors": ["That file has no settings in it"]},
                        status=HTTPStatus.BAD_REQUEST)
            return

        app_dir = h.app.config.app_dir
        needs_restart = user_settings.restart_required(
            {"port": h.app.config.port, "host": h.app.config.host}, clean)
        try:
            warnings = _save_and_apply(h.app, app_dir,
                                       user_settings.load_overrides(app_dir), clean)
        except Exception as exc:
            log.exception("Restored settings were not applied")
            h.send_json({"ok": False, "errors": [
                f"Settings were not applied, and the previous ones are still in use: {exc}"]},
                status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        log.info("Settings restored from a file on the admin page")
        h.send_json({
            "ok": True,
            "settings": h.app.config.to_admin_dict(),
            "warnings": warnings,
            "restart_required": needs_restart,
        })

    @staticmethod
    def admin_backup_export(h, query):
        """Download a consistent snapshot of the SQLite DB (redacted by default).

        Supports ``?mode=full`` to include every sensitive category, or
        ``?include=sessions,passwords,trackers,ext_secrets`` for selective export.
        """
        if not h.require_admin(query):
            return
        from .store import BACKUP_SECRET_CATEGORIES

        mode = str(query.get("mode", [""])[0] or "").strip().lower()
        raw_include = str(query.get("include", [""])[0] or "").strip().lower()
        if mode == "full":
            include = set(BACKUP_SECRET_CATEGORIES)
            suffix = "full"
        else:
            include = {
                part.strip()
                for part in raw_include.split(",")
                if part.strip() in BACKUP_SECRET_CATEGORIES
            }
            if not include:
                suffix = "redacted"
            elif include == BACKUP_SECRET_CATEGORIES:
                suffix = "full"
            else:
                suffix = "custom"
        try:
            payload = h.app.progress.backup_bytes(include_secrets=include)
        except Exception as exc:
            log.exception("Database backup failed")
            h.send_api_error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Backup failed: {exc}")
            return
        stamp = time.strftime("%Y%m%d")
        h.send_bytes(
            payload,
            content_type="application/x-sqlite3",
            cache_control="no-store",
            extra={"Content-Disposition":
                   f'attachment; filename="litejelly-backup-{stamp}-{suffix}.db"'},
        )

    @staticmethod
    def admin_updates(h, query):
        """Check-only git update status for the Admin panel."""
        if not h.require_admin(query):
            return
        from . import updater
        force = str(query.get("refresh", [""])[0] or "").strip().lower() in ("1", "true", "yes")
        repo_dir = Path(__file__).resolve().parent.parent
        status = updater.check_for_updates(repo_dir, force=force)
        h.send_json(status)

    @staticmethod
    def admin_backup_import(h, query):
        """Validate and restore an uploaded SQLite backup into the live store."""
        if not h.require_admin(query, write=True):
            return
        # Allow up to 24 MB raw database encoded in base64 (~32 MB JSON).
        body = h.read_json_body(limit=34 * 1024 * 1024)
        if body is None:
            return
        raw_b64 = str(body.get("data") or "").strip()
        if not raw_b64:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Missing backup data")
            return
        try:
            payload = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Invalid base64 backup data")
            return
        if len(payload) > 24 * 1024 * 1024:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Backup file exceeds 24 MB limit")
            return
        try:
            h.app.progress.restore_from_bytes(payload, backup_dir=h.app.config.app_dir)
        except ValueError as exc:
            h.send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:
            log.exception("Database restore failed")
            h.send_json({"ok": False, "error": f"Restore failed: {exc}"},
                        status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        log.info("SQLite database restored from backup on the admin page")
        h.send_json({"ok": True})

    @staticmethod
    def admin_encoder_test(h, query):
        """Try an encoder for real, because being listed proves nothing."""
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        choice = str(body.get("hwaccel") or "none").lower()
        if choice not in HWACCEL_CHOICES:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown encoder option")
            return
        result = h.app.tools.test_encoder(choice if choice != "auto" else "none")
        result["hwaccel"] = choice
        h.send_json(result)

    @staticmethod
    def admin_metadata_clear(h, query):
        if not h.require_admin(query, write=True):
            return
        app = h.app
        if app.metadata is None:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "Online metadata is off")
            return
        removed = app.metadata.cache.clear()
        app.metadata.prune_artwork()
        app.library.request_scan(force=True)
        log.info("Metadata cache cleared from the admin page (%d records)", removed)
        h.send_json({"ok": True, "removed": removed})

    @staticmethod
    def admin_hls_clear(h, query):
        if not h.require_admin(query, write=True):
            return
        app = h.app
        hls = getattr(app, "hls", None)
        if hls is None:
            h.send_json({"ok": True, "removed_bytes": 0, "removed_sessions": 0,
                         "hls": {"bytes": 0, "max_bytes": 0, "sessions": 0, "active": 0}})
            return
        removed = hls.clear_cache()
        log.info("HLS stream cache cleared from the admin page (%d sessions, %d bytes)",
                 removed["removed_sessions"], removed["removed_bytes"])
        h.send_json({"ok": True, **removed, "hls": hls.status()})

    @staticmethod
    def admin_playback_diag(h, query):
        if not h.require_admin(query):
            return
        app = h.app
        lock = getattr(app, "playback_diag_lock", None)
        buf = getattr(app, "playback_diag", ())
        if lock is not None:
            with lock:
                events = list(reversed(buf))
        else:
            events = list(reversed(buf))
        h.send_json({"ok": True, "events": events})

    @staticmethod
    def admin_playback_diag_clear(h, query):
        if not h.require_admin(query, write=True):
            return
        app = h.app
        lock = getattr(app, "playback_diag_lock", None)
        buf = getattr(app, "playback_diag", None)
        if buf is not None:
            if lock is not None:
                with lock:
                    buf.clear()
            else:
                buf.clear()
        h.send_json({"ok": True, "events": []})

    @staticmethod
    def admin_images_clear(h, query):
        if not h.require_admin(query, write=True):
            return
        app = h.app
        images = getattr(app, "images", None)
        if images is None:
            h.send_json({"ok": True, "removed_files": 0, "removed_bytes": 0,
                         "images": {"available": False, "webp": False, "version": "",
                                    "bytes": 0, "max_bytes": 0, "files": 0}})
            return
        removed = images.clear_cache()
        log.info("Optimized image cache cleared from the admin page (%d files, %d bytes)",
                 removed["removed_files"], removed["removed_bytes"])
        h.send_json({"ok": True, **removed, "images": images.status()})

    @staticmethod
    def admin_metadata_forget(h, query):
        """Re-ask the providers about one show, rather than the whole library."""
        if not h.require_admin(query, write=True):
            return
        app = h.app
        if app.metadata is None:
            h.send_api_error(HTTPStatus.SERVICE_UNAVAILABLE, "Online metadata is off")
            return
        body = h.read_json_body()
        if body is None:
            return

        series_id = str(body.get("series_id") or "")
        video = next((v for v in app.library.videos if v.series_id == series_id), None)
        if video is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "No such show")
            return

        removed = app.metadata.forget_series(video.title, video.category == "anime")
        app.metadata.prune_artwork()
        app.library.request_scan(force=True)
        log.info("Metadata forgotten for %s (%d records)", video.title, removed)
        h.send_json({"ok": True, "removed": removed, "title": video.title})

    @staticmethod
    def admin_metadata_test(h, query):
        """Ask TMDb or OMDb whether a key works; a filled-in field proves nothing."""
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        provider = str(body.get("provider") or "")
        key = str(body.get("key") or "").strip()
        if provider not in ("tmdb", "omdb"):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown provider")
            return
        if not key or len(key) > 128 or any(ch.isspace() for ch in key):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "That does not look like an API key")
            return
        h.send_json(check_key(provider, key))

    @staticmethod
    def admin_provider_check(h, query):
        """Check reachability (and API key validity when keyed) for any provider."""
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        provider = str(body.get("provider") or "").strip().lower()
        if provider not in ALL_PROVIDERS:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Unknown provider")
            return
        key = str(body.get("key") or "").strip()
        if not key and provider in KEY_PROVIDERS:
            cfg = h.app.config
            key = str(getattr(cfg, f"{provider}_api_key", "") or "").strip()
        if key and (len(key) > 128 or any(ch.isspace() for ch in key)):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "That does not look like an API key")
            return
        h.send_json(check_provider(provider, key=key))

    @staticmethod
    def admin_library_items(h, query):
        """Return library files and folders so an admin can identify tricky items."""
        if not h.require_admin(query):
            return
        videos = sorted(h.app.library.videos,
                        key=lambda v: (v.folder.lower(), v.filename.lower()))
        items = []
        folders_map: dict[tuple[int, str], dict] = {}
        for v in videos:
            items.append({
                "id": v.id,
                "title": v.title,
                "name": v.name,
                "filename": v.filename,
                "folder": v.folder,
                "dir_index": v.dir_index,
                "category": v.category,
                "series_id": v.series_id,
                "season": v.season,
                "episode": v.episode,
                "episode_title": v.episode_title,
                "year": v.year,
            })
            if v.folder:
                fkey = (v.dir_index, v.folder)
                entry = folders_map.get(fkey)
                if entry is None:
                    folders_map[fkey] = {
                        "dir_index": v.dir_index,
                        "folder": v.folder,
                        "count": 1,
                        "category": v.category,
                        "title": v.title,
                    }
                else:
                    entry["count"] += 1
        folders = sorted(folders_map.values(),
                         key=lambda row: (row["folder"].lower(), row["dir_index"]))
        h.send_json({"ok": True, "items": items, "folders": folders})

    @staticmethod
    def admin_library_identify(h, query):
        """Write a folder or sidecar .nfo and rescan so manual matches persist."""
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        status, err, result = apply_library_identify(
            h.app, body, require_unrecognized=False)
        if result is None:
            h.send_api_error(status, err)
            return
        h.send_json(result)

    @staticmethod
    def admin_suggestions(h, query):
        """List viewer-submitted metadata fix suggestions awaiting review."""
        if not h.require_admin(query):
            return
        status_filter = str(query.get("status", ["pending"])[0] or "pending").strip().lower()
        if status_filter not in ("pending", "approved", "rejected", "all"):
            status_filter = "pending"
        items = h.app.progress.list_identify_suggestions(status=status_filter)
        pending_count = h.app.progress.count_pending_identify_suggestions()
        h.send_json({
            "ok": True,
            "suggestions": items,
            "pending_count": pending_count,
        })

    @staticmethod
    def admin_suggestions_resolve(h, query):
        """Approve (apply .nfo + rescan) or reject a pending viewer suggestion."""
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        try:
            suggestion_id = int(body.get("id"))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Valid suggestion id is required")
            return
        action = str(body.get("action") or "").strip().lower()
        if action not in ("approve", "reject"):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "Action must be 'approve' or 'reject'")
            return
        review_note = str(body.get("review_note") or "").strip()[:500]
        suggestion = h.app.progress.get_identify_suggestion(suggestion_id)
        if suggestion is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Suggestion not found")
            return
        if suggestion["status"] != "pending":
            h.send_api_error(HTTPStatus.CONFLICT, f"Suggestion already {suggestion['status']}")
            return

        if action == "reject":
            updated = h.app.progress.resolve_identify_suggestion(
                suggestion_id, "rejected", review_note=review_note,
            )
            h.send_json({
                "ok": True,
                "suggestion": updated,
                "pending_count": h.app.progress.count_pending_identify_suggestions(),
            })
            return

        identify_payload = {
            "scope": suggestion["scope"],
            "kind": suggestion["suggested_kind"],
            "title": suggestion["suggested_title"],
            "year": suggestion["suggested_year"],
            "poster_url": suggestion["poster_url"],
            "backdrop_url": suggestion["backdrop_url"],
            "video_id": suggestion["video_id"],
            "dir_index": suggestion["dir_index"],
            "folder": suggestion["folder"],
        }
        status, err, result = apply_library_identify(
            h.app, identify_payload, require_unrecognized=False,
        )
        if result is None:
            h.send_api_error(status, err)
            return
        updated = h.app.progress.resolve_identify_suggestion(
            suggestion_id, "approved", review_note=review_note,
        )
        h.send_json({
            "ok": True,
            "suggestion": updated,
            "applied": result,
            "pending_count": h.app.progress.count_pending_identify_suggestions(),
        })

    @staticmethod
    def admin_opensubtitles(h, query):
        """What is configured, never including the password."""
        if not h.require_admin(query):
            return
        h.send_json({"ok": True,
                     "opensubtitles": h.app.opensubtitles.public_status()})

    @staticmethod
    def admin_opensubtitles_save(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        current = h.app.opensubtitles.account
        # A blank password means "leave the stored one alone", so the admin
        # page never has to hold it in order to change the username.
        account = OpenSubtitlesAccount(
            api_key=str(body.get("api_key") or "").strip() or current.api_key,
            username=str(body.get("username") or "").strip() or current.username,
            password=str(body.get("password") or "") or current.password,
        )
        if body.get("forget"):
            account = OpenSubtitlesAccount()
        try:
            h.app.opensubtitles.set_account(account)
        except OSError as exc:
            h.send_json({"ok": False, "error": f"Could not save: {exc}"},
                        status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        log.info("OpenSubtitles account %s",
                 "cleared" if body.get("forget") else "updated")
        h.send_json({"ok": True, "opensubtitles": h.app.opensubtitles.public_status()})

    @staticmethod
    def admin_opensubtitles_test(h, query):
        if not h.require_admin(query, write=True):
            return
        try:
            result = h.app.opensubtitles.sign_in()
        except OpenSubtitlesError as exc:
            h.send_json({"ok": False, "error": str(exc)},
                        status=HTTPStatus.BAD_GATEWAY)
            return
        h.send_json({"ok": True, "username": result.get("username", "")})

    # Changing who exists is admin-only; picking among them is open to any viewer.
    @staticmethod
    def admin_profile_create(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        try:
            profile = h.app.progress.create_profile(body.get("name"))
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        log.info("Profile %r created", profile["name"])
        h.send_json({"ok": True, "profile": profile,
                     "profiles": h.app.progress.list_profiles()})

    @staticmethod
    def admin_profile_rename(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        profile_id = h.app.progress.resolve_profile(body.get("id"))
        if profile_id is None or body.get("id") in (None, ""):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Unknown profile")
            return
        try:
            profile = h.app.progress.rename_profile(profile_id, body.get("name"))
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        log.info("Profile %d renamed to %r", profile_id, profile["name"])
        h.send_json({"ok": True, "profile": profile,
                     "profiles": h.app.progress.list_profiles()})

    @staticmethod
    def admin_profile_delete(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        profile_id = h.app.progress.resolve_profile(body.get("id"))
        # Blank resolves to the default, which a delete must never guess at.
        if profile_id is None or body.get("id") in (None, ""):
            h.send_api_error(HTTPStatus.NOT_FOUND, "Unknown profile")
            return
        try:
            removed = h.app.progress.delete_profile(profile_id)
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.CONFLICT, str(exc))
            return
        log.info("Profile %d deleted with %d watch entries", profile_id, removed)
        h.send_json({"ok": True, "removed": removed,
                     "profiles": h.app.progress.list_profiles()})

    @staticmethod
    def admin_users_list(h, query):
        if not h.require_admin(query):
            return
        app = h.app
        dirs = []
        for entry in app.config.media_dirs:
            try:
                root_key = os.path.normcase(str(Path(entry.path).resolve()))
            except OSError:
                root_key = os.path.normcase(str(entry.path))
            dirs.append({
                "path": entry.path,
                "root_key": root_key,
                "label": entry.display_name,
                "content_type": entry.content_type,
            })
        h.send_json({
            "ok": True,
            "require_viewer_login": bool(getattr(app.config, "require_viewer_login", True)),
            "users": app.progress.list_users(),
            "sessions": app.progress.list_sessions(),
            "media_dirs": dirs,
            "categories": list(ALL_USER_CATEGORIES),
        })

    @staticmethod
    def admin_users_create(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        problems = admin_accounts.check_username(username) + admin_accounts.check_password_strength(password)
        if problems:
            h.send_api_error(HTTPStatus.BAD_REQUEST, " ".join(problems))
            return
        try:
            user = h.app.progress.create_user(
                username,
                admin_accounts.hash_password(password),
                display_name=str(body.get("display_name") or "").strip(),
                role=str(body.get("role") or "member").strip().lower(),
                allow_all_dirs=bool(body.get("allow_all_dirs", True)),
                allowed_roots=body.get("allowed_roots") or (),
                allowed_categories=body.get("allowed_categories") or ALL_USER_CATEGORIES,
                can_download_subtitles=bool(body.get("can_download_subtitles", True)),
            )
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        log.info("User %r created (role=%s)", user["username"], user["role"])
        h.send_json({
            "ok": True,
            "user": user,
            "users": h.app.progress.list_users(),
        })

    @staticmethod
    def admin_users_update(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        try:
            user_id = int(body.get("id"))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "User id is required")
            return
        password_hash = None
        if body.get("password"):
            password = str(body["password"])
            problems = admin_accounts.check_password_strength(password)
            if problems:
                h.send_api_error(HTTPStatus.BAD_REQUEST, " ".join(problems))
                return
            password_hash = admin_accounts.hash_password(password)
        try:
            user = h.app.progress.update_user(
                user_id,
                display_name=body["display_name"] if "display_name" in body else None,
                role=str(body["role"]).strip().lower() if "role" in body else None,
                password_hash=password_hash,
                allow_all_dirs=bool(body["allow_all_dirs"]) if "allow_all_dirs" in body else None,
                allowed_roots=body.get("allowed_roots") if "allowed_roots" in body else None,
                allowed_categories=body.get("allowed_categories") if "allowed_categories" in body else None,
                can_download_subtitles=bool(body["can_download_subtitles"]) if "can_download_subtitles" in body else None,
                disabled=bool(body["disabled"]) if "disabled" in body else None,
            )
        except UnknownProfile:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Unknown user")
            return
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        log.info("User %r updated", user["username"])
        h.send_json({
            "ok": True,
            "user": user,
            "users": h.app.progress.list_users(),
            "sessions": h.app.progress.list_sessions(),
        })

    @staticmethod
    def admin_users_delete(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        try:
            user_id = int(body.get("id"))
        except (TypeError, ValueError):
            h.send_api_error(HTTPStatus.BAD_REQUEST, "User id is required")
            return
        try:
            h.app.progress.delete_user(user_id)
        except UnknownProfile:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Unknown user")
            return
        except ProfileError as exc:
            h.send_api_error(HTTPStatus.CONFLICT, str(exc))
            return
        log.info("User %d deleted", user_id)
        h.send_json({
            "ok": True,
            "users": h.app.progress.list_users(),
            "sessions": h.app.progress.list_sessions(),
        })

    @staticmethod
    def admin_sessions_revoke(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        if body.get("all"):
            removed = h.app.progress.revoke_all_sessions()
        elif body.get("user_id") is not None:
            try:
                uid = int(body.get("user_id"))
            except (TypeError, ValueError):
                h.send_api_error(HTTPStatus.BAD_REQUEST, "Invalid user_id")
                return
            removed = h.app.progress.revoke_all_sessions(user_id=uid)
        else:
            removed = h.app.progress.revoke_session_prefix(body.get("sid"))
        h.send_json({
            "ok": True,
            "removed": removed,
            "sessions": h.app.progress.list_sessions(),
        })

    # --- Extensions Management ---------------------------------------
    @staticmethod
    def _parse_allowed_profiles(raw_list) -> list[int] | None:
        if raw_list is None:
            return None
        if not isinstance(raw_list, list):
            raise ValueError("allowed_profile_ids must be a list")
        out: list[int] = []
        for item in raw_list:
            try:
                out.append(int(item))
            except (TypeError, ValueError) as exc:
                raise ValueError("allowed_profile_ids must contain integer profile IDs") from exc
        return out

    @staticmethod
    def admin_extensions_get(h, query):
        if not h.require_admin(query):
            return
        state = h.app.extensions.list_admin_state()
        state["users"] = h.app.progress.list_users()
        state["profiles"] = h.app.progress.list_profiles()
        h.send_json(state)

    @staticmethod
    def admin_extensions_repo(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        action = str(body.get("action") or "add").strip().lower()
        mgr = h.app.extensions
        try:
            if action == "add":
                url = str(body.get("url") or "").strip()
                name = str(body.get("name") or "").strip()
                if not url:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Repository URL is required")
                    return
                repo = mgr.add_or_sync_repo(url, name=name)
                h.send_json({"ok": True, "repo": repo, **mgr.list_admin_state()})
                return
            if action == "sync":
                repo_id = str(body.get("id") or body.get("repo_id") or "").strip()
                if not repo_id:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "repo_id is required")
                    return
                repo = mgr.sync_repo(repo_id)
                h.send_json({"ok": True, "repo": repo, **mgr.list_admin_state()})
                return
            if action == "delete":
                repo_id = str(body.get("id") or body.get("repo_id") or "").strip()
                removed = mgr.delete_repo(repo_id)
                h.send_json({"ok": True, "removed": removed, **mgr.list_admin_state()})
                return
        except (ExtensionInstallError, ValueError) as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        h.send_api_error(HTTPStatus.BAD_REQUEST, f"Unknown repo action: {action}")

    @staticmethod
    def admin_extensions_install(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body(limit=15 * 1024 * 1024)
        if body is None:
            return
        action = str(body.get("action") or "repo").strip().lower()
        try:
            allowed_profiles = AdminRoutes._parse_allowed_profiles(body.get("allowed_profile_ids"))
        except ValueError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return

        mgr = h.app.extensions
        try:
            if action == "repo":
                repo_id = str(body.get("repo_id") or "").strip()
                ext_id = str(body.get("ext_id") or "").strip()
                allow_unverified = bool(body.get("allow_unverified", False))
                ext = mgr.install_from_repo(
                    repo_id, ext_id,
                    allowed_profile_ids=allowed_profiles,
                    allow_unverified=allow_unverified,
                )
            elif action == "zip_base64":
                b64 = str(body.get("zip_base64") or "").strip()
                if "," in b64 and b64.startswith("data:"):
                    b64 = b64.split(",", 1)[1]
                try:
                    raw_zip = base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, f"Invalid base64 zip archive: {exc}")
                    return
                ext = mgr.install_zip_bytes(raw_zip, repo_id="sideload", allowed_profile_ids=allowed_profiles)
            elif action == "local":
                raw_path = str(body.get("path") or "").strip()
                if not raw_path:
                    h.send_api_error(HTTPStatus.BAD_REQUEST, "Local extension folder path is required")
                    return
                ext = mgr.install_local_dir(raw_path, allowed_profile_ids=allowed_profiles)
            elif action == "custom_feed":
                ext = mgr.install_custom_feed(
                    ext_id=str(body.get("ext_id") or "custom_feed"),
                    name=str(body.get("name") or "Custom M3U / JSON Feed"),
                    feed_url=str(body.get("feed_url") or ""),
                    user_agent=str(body.get("user_agent") or ""),
                    allowed_profile_ids=allowed_profiles,
                )
            else:
                h.send_api_error(HTTPStatus.BAD_REQUEST, f"Unknown install action: {action}")
                return
        except (ExtensionInstallError, ValueError) as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return

        log.info("Extension %r installed (%s)", ext["id"], action)
        h.send_json({"ok": True, "extension": ext, **mgr.list_admin_state()})

    @staticmethod
    def admin_extensions_toggle(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        ext_id = str(body.get("ext_id") or body.get("id") or "").strip()
        if not ext_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "ext_id is required")
            return
        mgr = h.app.extensions
        if h.app.progress.get_installed_extension(ext_id) is None:
            h.send_api_error(HTTPStatus.NOT_FOUND, "Unknown extension")
            return

        enabled = bool(body["enabled"]) if "enabled" in body else None
        pinned = bool(body["pinned"]) if "pinned" in body else None
        settings_val = body.get("settings") if isinstance(body.get("settings"), dict) else None
        if settings_val is not None:
            clean_settings, err = mgr.validate_extension_settings(ext_id, settings_val)
            if err:
                h.send_api_error(HTTPStatus.BAD_REQUEST, err)
                return
            settings_val = clean_settings

        if enabled is not None or pinned is not None or settings_val is not None:
            h.app.progress.update_extension_flags(
                ext_id, enabled=enabled, pinned=pinned, settings=settings_val,
            )
            with mgr._lock:
                mgr._loaded.pop(ext_id, None)
                mgr._load_errors.pop(ext_id, None)
                mgr._clear_caches_for_ext(ext_id)

        if "allowed_profile_ids" in body:
            try:
                allowed = AdminRoutes._parse_allowed_profiles(body.get("allowed_profile_ids"))
            except ValueError as exc:
                h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            if allowed is not None:
                h.app.progress.set_extension_access(ext_id, allowed)

        rec = h.app.progress.get_installed_extension(ext_id)
        h.send_json({
            "ok": True,
            "extension": mgr.enrich_extension_status(rec),
            **mgr.list_admin_state(),
        })

    @staticmethod
    def admin_extensions_uninstall(h, query):
        if not h.require_admin(query, write=True):
            return
        body = h.read_json_body()
        if body is None:
            return
        ext_id = str(body.get("ext_id") or body.get("id") or "").strip()
        if not ext_id:
            h.send_api_error(HTTPStatus.BAD_REQUEST, "ext_id is required")
            return
        try:
            removed = h.app.extensions.uninstall_extension(ext_id)
        except ExtensionInstallError as exc:
            h.send_api_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        log.info("Extension %r uninstalled", ext_id)
        h.send_json({"ok": True, "removed": removed, **h.app.extensions.list_admin_state()})
