"""Configuration loading and validation."""

from __future__ import annotations

import ipaddress
import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .paths import resolve_media_dir, strip_wrapping_quotes

from .settings import CONTENT_TYPES, load_overrides

CONFIG_FILE = "config.json"
DEFAULT_PORT = 8000
DEFAULT_SERVER_NAME = "LiteJelly"


@dataclass
class MediaDir:
    path: str
    content_type: str = "mixed"
    label: str = ""

    @property
    def display_name(self) -> str:
        return self.label or Path(self.path).name or self.path

    def to_dict(self) -> dict:
        return {"path": self.path, "content_type": self.content_type, "label": self.label}


@dataclass
class TranscodeSettings:
    video_codec: str = "libx264"
    audio_codec: str = "aac"
    preset: str = "veryfast"
    crf: int = 22
    max_video_bitrate: str = "3000k"
    audio_bitrate: str = "160k"
    resolution: str = "1280x720"
    max_concurrent: int = 2
    # Off by default: the encoder list is a claim, not a promise. Several are
    # advertised on machines that cannot run them, so this is opted into with
    # the test button beside it.
    hwaccel: str = "none"

    @property
    def size(self) -> tuple[int, int]:
        try:
            w, h = self.resolution.lower().split("x")
            return int(w), int(h)
        except (ValueError, AttributeError):
            return 1280, 720


@dataclass
class Config:
    port: int = DEFAULT_PORT
    host: str = "0.0.0.0"
    server_name: str = DEFAULT_SERVER_NAME
    mdns_enabled: bool = True
    # Extra host names (or "*.suffix" patterns) the server answers to, e.g. a
    # reverse-proxy domain; IPs, single-label and LAN suffixes are always allowed.
    trusted_hosts: list[str] = field(default_factory=list)
    # Exact IPs or CIDR ranges allowed to supply X-Forwarded-Proto / proxy headers.
    trusted_proxies: list[str] = field(default_factory=list)
    # Optional stdlib TLS certificate & private key paths (PEM format).
    tls_cert: str = ""
    tls_key: str = ""
    media_dirs: list[MediaDir] = field(default_factory=list)
    scan_interval: int = 60
    auto_scan: bool = True
    thumbnail_workers: int = 2
    max_cache_mb: int = 512
    image_max_cache_mb: int = 256
    hls_enabled: bool = True
    hls_max_cache_mb: int = 1024
    allow_hevc_direct: bool = False
    auto_deinterlace: bool = False
    trickplay: bool = True
    trickplay_interval: int = 10
    online_metadata: bool = False
    allow_viewer_identify: bool = True
    require_viewer_login: bool = True
    extensions_enabled: bool = True
    extensions_allow_nsfw: bool = False
    tmdb_api_key: str = ""
    omdb_api_key: str = ""
    anilist_client_id: str = ""
    anilist_client_secret: str = ""
    mal_client_id: str = ""
    trakt_client_id: str = ""
    trakt_client_secret: str = ""
    tracker_scrobble_percent: int = 85
    stream_buffer_mb: int = 8
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    log_verbosity: str = "info"
    log_to_file: bool = True
    log_to_console: bool = False
    log_max_mb: int = 2
    log_backups: int = 3
    transcode: TranscodeSettings = field(default_factory=TranscodeSettings)
    app_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)

    @property
    def cache_dir(self) -> Path:
        return self.app_dir / ".cache"

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert and self.tls_key)

    @property
    def static_dir(self) -> Path:
        return self.app_dir / "static"

    @property
    def db_path(self) -> Path:
        return self.app_dir / "data" / "litejelly.db"

    @property
    def legacy_db_path(self) -> Path:
        """Read-only migration source retained when durable data moves out of cache."""
        return self.cache_dir / "litejelly.db"

    @property
    def stream_buffer_bytes(self) -> int:
        return max(1, self.stream_buffer_mb) * 1024 * 1024

    @property
    def media_paths(self) -> list[str]:
        return [entry.path for entry in self.media_dirs]

    def to_public_dict(self) -> dict:
        """Only fields that are safe to expose to browser clients.

        Deliberately excludes filesystem paths and binary locations: this is
        served unauthenticated to every device on the network.
        """
        return {
            "server_name": self.server_name,
            "version": __import__("litejelly").__version__,
        }

    def to_admin_dict(self) -> dict:
        """Full settings, for the authenticated admin page only."""
        return {
            "server_name": self.server_name,
            "mdns_enabled": self.mdns_enabled,
            "port": self.port,
            "host": self.host,
            "media_dirs": [
                {**entry.to_dict(), "available": Path(entry.path).is_dir()}
                for entry in self.media_dirs
            ],
            "scan_interval": self.scan_interval,
            "auto_scan": self.auto_scan,
            "thumbnail_workers": self.thumbnail_workers,
            "max_cache_mb": self.max_cache_mb,
            "image_max_cache_mb": self.image_max_cache_mb,
            "hls_enabled": self.hls_enabled,
            "hls_max_cache_mb": self.hls_max_cache_mb,
            "allow_hevc_direct": self.allow_hevc_direct,
            "auto_deinterlace": self.auto_deinterlace,
            "trickplay": self.trickplay,
            "trickplay_interval": self.trickplay_interval,
            "online_metadata": self.online_metadata,
            "allow_viewer_identify": self.allow_viewer_identify,
            "require_viewer_login": self.require_viewer_login,
            "extensions_enabled": self.extensions_enabled,
            "extensions_allow_nsfw": self.extensions_allow_nsfw,
            "tmdb_api_key": self.tmdb_api_key,
            "omdb_api_key": self.omdb_api_key,
            "anilist_client_id": self.anilist_client_id,
            "anilist_client_secret": self.anilist_client_secret,
            "mal_client_id": self.mal_client_id,
            "trakt_client_id": self.trakt_client_id,
            "trakt_client_secret": self.trakt_client_secret,
            "tracker_scrobble_percent": self.tracker_scrobble_percent,
            "stream_buffer_mb": self.stream_buffer_mb,
            "ffmpeg_path": self.ffmpeg_path,
            "ffprobe_path": self.ffprobe_path,
            "log_verbosity": self.log_verbosity,
            "log_to_file": self.log_to_file,
            "log_to_console": self.log_to_console,
            "log_max_mb": self.log_max_mb,
            "log_backups": self.log_backups,
            "transcode": asdict(self.transcode),
        }


def _coerce_int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _read_raw_config(app_dir: Path, warnings: list[str]) -> dict:
    """Read config.json and merge admin overrides from settings.json."""
    raw: dict = {}
    config_path = app_dir / CONFIG_FILE
    if config_path.exists():
        try:
            # utf-8-sig also accepts a BOM, which Notepad and PowerShell add.
            raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                warnings.append(f"{CONFIG_FILE} must contain a JSON object; ignoring it.")
                raw = {}
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"Could not read {CONFIG_FILE}: {exc}")

    # settings.json holds admin-page edits and wins over the hand-written file.
    overrides = load_overrides(app_dir)
    if overrides:
        transcode_override = overrides.pop("transcode", None)
        raw.update(overrides)
        if isinstance(transcode_override, dict):
            base = raw.get("transcode")
            merged = dict(base) if isinstance(base, dict) else {}
            merged.update(transcode_override)
            raw["transcode"] = merged
    return raw


def _build_transcode(raw: dict, warnings: list[str]) -> TranscodeSettings:
    ts = raw.get("transcode")
    if isinstance(ts, dict):
        defaults = asdict(TranscodeSettings())
        merged = {k: ts.get(k, v) for k, v in defaults.items()}
        merged["crf"] = _coerce_int(merged["crf"], 22)
        merged["max_concurrent"] = max(1, _coerce_int(merged["max_concurrent"], 2))
        return TranscodeSettings(**merged)
    if ts is not None:
        warnings.append("'transcode' in config.json must be an object; using defaults.")
    return TranscodeSettings()


def _resolve_media_dirs(raw_dirs: list, warnings: list[str]) -> list[MediaDir]:
    """Validate, resolve, and deduplicate configured media directories."""
    resolved: list[MediaDir] = []
    seen: set[str] = set()
    for entry in raw_dirs:
        if isinstance(entry, dict):
            raw_path = entry.get("path")
            content_type = str(entry.get("content_type") or "mixed").lower()
            label = str(entry.get("label") or "").strip()
        else:
            raw_path, content_type, label = entry, "mixed", ""

        cleaned = strip_wrapping_quotes(raw_path or "")
        if not cleaned.strip():
            continue
        if content_type not in CONTENT_TYPES:
            warnings.append(f"Unknown content type '{content_type}' for {cleaned}; using mixed.")
            content_type = "mixed"

        path, kind, err = resolve_media_dir(cleaned)
        if path is None:
            if kind in ("missing", "permission"):
                warnings.append(err or f"Directory not found or inaccessible: {cleaned}")
                norm = cleaned.strip()
                if norm.lower() not in seen:
                    seen.add(norm.lower())
                    resolved.append(MediaDir(path=norm, content_type=content_type, label=label))
            else:
                warnings.append(err or f"Not a directory: {cleaned}")
            continue

        as_str = str(path)
        if as_str.lower() in seen:
            continue
        seen.add(as_str.lower())
        resolved.append(MediaDir(path=as_str, content_type=content_type, label=label))
    return resolved


def is_trusted_proxy(peer_ip: str, trusted_proxies: list[str] | tuple[str, ...]) -> bool:
    """Return True only when ``peer_ip`` matches an explicit trusted proxy IP or CIDR."""
    if not peer_ip or not trusted_proxies:
        return False
    try:
        addr = ipaddress.ip_address(str(peer_ip).strip())
    except ValueError:
        return False
    for entry in trusted_proxies:
        text = str(entry or "").strip()
        if not text:
            continue
        try:
            if "/" in text:
                if addr in ipaddress.ip_network(text, strict=False):
                    return True
            elif addr == ipaddress.ip_address(text):
                return True
        except ValueError:
            continue
    return False


def load_config(app_dir: Path, args=None) -> tuple[Config, list[str]]:
    """Load config.json, merge settings.json, and apply CLI overrides."""
    warnings: list[str] = []
    raw = _read_raw_config(app_dir, warnings)
    if raw.get("admin_token"):
        warnings.append("'admin_token' is no longer used; the admin page now "
                        "has a username and password. You can remove it.")

    default_thumb_workers = 1 if (
        os.environ.get("TERMUX_VERSION") or Path("/data/data/com.termux").is_dir()
    ) else 2
    cfg = Config(
        app_dir=app_dir,
        port=_coerce_int(raw.get("port"), DEFAULT_PORT),
        host=str(raw.get("host") or "0.0.0.0"),
        server_name=str(raw.get("server_name") or DEFAULT_SERVER_NAME),
        mdns_enabled=bool(raw.get("mdns_enabled", True)),
        trusted_hosts=[str(h).strip().lower().rstrip(".") for h in (raw.get("trusted_hosts") or [])
                       if isinstance(h, str) and h.strip()],
        trusted_proxies=[str(p).strip() for p in (raw.get("trusted_proxies") or [])
                         if isinstance(p, str) and p.strip()],
        tls_cert=strip_wrapping_quotes(str(raw.get("tls_cert") or "")).strip(),
        tls_key=strip_wrapping_quotes(str(raw.get("tls_key") or "")).strip(),
        scan_interval=max(5, _coerce_int(raw.get("scan_interval"), 60)),
        auto_scan=bool(raw.get("auto_scan", True)),
        thumbnail_workers=max(1, _coerce_int(raw.get("thumbnail_workers"), default_thumb_workers)),
        max_cache_mb=max(50, _coerce_int(raw.get("max_cache_mb"), 512)),
        image_max_cache_mb=min(16384, max(32, _coerce_int(raw.get("image_max_cache_mb"), 256))),
        hls_enabled=bool(raw.get("hls_enabled", True)),
        hls_max_cache_mb=min(102400, max(128, _coerce_int(raw.get("hls_max_cache_mb"), 1024))),
        allow_hevc_direct=bool(raw.get("allow_hevc_direct", False)),
        auto_deinterlace=bool(raw.get("auto_deinterlace", False)),
        trickplay=bool(raw.get("trickplay", True)),
        trickplay_interval=max(2, _coerce_int(raw.get("trickplay_interval"), 10)),
        online_metadata=bool(raw.get("online_metadata", False)),
        allow_viewer_identify=bool(raw.get("allow_viewer_identify", True)),
        require_viewer_login=bool(raw.get("require_viewer_login", True)),
        extensions_enabled=bool(raw.get("extensions_enabled", True)),
        extensions_allow_nsfw=bool(raw.get("extensions_allow_nsfw", False)),
        tmdb_api_key=str(raw.get("tmdb_api_key") or "").strip(),
        omdb_api_key=str(raw.get("omdb_api_key") or "").strip(),
        anilist_client_id=str(raw.get("anilist_client_id") or "").strip(),
        anilist_client_secret=str(raw.get("anilist_client_secret") or "").strip(),
        mal_client_id=str(raw.get("mal_client_id") or "").strip(),
        trakt_client_id=str(raw.get("trakt_client_id") or "").strip(),
        trakt_client_secret=str(raw.get("trakt_client_secret") or "").strip(),
        tracker_scrobble_percent=min(100, max(50, _coerce_int(raw.get("tracker_scrobble_percent"), 85))),
        stream_buffer_mb=max(1, _coerce_int(raw.get("stream_buffer_mb"), 8)),
        ffmpeg_path=str(raw.get("ffmpeg_path") or ""),
        ffprobe_path=str(raw.get("ffprobe_path") or ""),
        log_verbosity=str(raw.get("log_verbosity") or "info").lower(),
        log_to_file=bool(raw.get("log_to_file", True)),
        log_to_console=bool(raw.get("log_to_console", False)),
        log_max_mb=max(1, _coerce_int(raw.get("log_max_mb"), 2)),
        log_backups=max(0, _coerce_int(raw.get("log_backups"), 3)),
        transcode=_build_transcode(raw, warnings),
    )

    raw_dirs = list(raw.get("media_dirs") or [])
    if args is not None:
        if getattr(args, "port", None):
            cfg.port = args.port
        if getattr(args, "local", False):
            cfg.host = "127.0.0.1"
        elif getattr(args, "host", None):
            cfg.host = args.host
        if getattr(args, "dir", None):
            if raw_dirs:
                warnings.append("--dir replaces the saved media folders for this run; "
                                "they are unchanged on disk.")
            raw_dirs = list(args.dir)
        if getattr(args, "tls_cert", None):
            cfg.tls_cert = strip_wrapping_quotes(str(args.tls_cert)).strip()
        if getattr(args, "tls_key", None):
            cfg.tls_key = strip_wrapping_quotes(str(args.tls_key)).strip()

    if bool(cfg.tls_cert) != bool(cfg.tls_key):
        warnings.append("Both 'tls_cert' and 'tls_key' must be set to enable HTTPS; starting over plain HTTP.")
        cfg.tls_cert = ""
        cfg.tls_key = ""

    cfg.media_dirs = _resolve_media_dirs(raw_dirs, warnings)
    return cfg, warnings
