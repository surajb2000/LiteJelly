"""User settings that layer on top of config.json.

config.json stays as the hand-written baseline; anything changed through the
admin page is written to settings.json beside it. Keeping them apart means a
user can always delete settings.json to get their file back, and it keeps
editable state out of .cache, which is disposable.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

from .ffmpeg import HWACCEL_CHOICES
from .logs import VERBOSITY

log = logging.getLogger("litejelly.settings")

SETTINGS_FILE = "settings.json"

CONTENT_TYPES = ("mixed", "movies", "shows", "anime", "music", "books", "comics")

# Changing these needs a restart, so they are saved but not applied live.
RESTART_REQUIRED = ("port", "host", "log_to_file", "log_max_mb", "log_backups")

PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow",
)

def settings_path(app_dir: Path) -> Path:
    return app_dir / SETTINGS_FILE


def load_overrides(app_dir: Path) -> dict:
    path = settings_path(app_dir)
    if not path.is_file():
        return {}
    try:
        # utf-8-sig: Notepad and PowerShell write a BOM that plain utf-8 rejects.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Ignoring unreadable %s: %s", SETTINGS_FILE, exc)
        return {}
    if not isinstance(data, dict):
        log.warning("%s must contain a JSON object; ignoring it.", SETTINGS_FILE)
        return {}
    return data


def save_overrides(app_dir: Path, data: dict) -> None:
    """Write atomically so an interrupted save cannot truncate the file."""
    path = settings_path(app_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
        os.replace(temporary, path)
    except OSError:
        Path(temporary).unlink(missing_ok=True)
        raise


def _as_int(value, minimum: int, maximum: int, field: str, errors: list[str]):
    try:
        number = int(value)
    except (TypeError, ValueError):
        errors.append(f"{field} must be a whole number")
        return None
    if not minimum <= number <= maximum:
        errors.append(f"{field} must be between {minimum} and {maximum}")
        return None
    return number


def _clean_media_dirs(value, errors: list[str]):
    if not isinstance(value, list):
        errors.append("media_dirs must be a list")
        return None

    cleaned = []
    seen = set()
    for entry in value:
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict):
            errors.append("each media directory must be a path or an object")
            continue

        raw_path = str(entry.get("path") or "").strip().strip('"').strip("'")
        if not raw_path:
            continue

        expanded = Path(os.path.expandvars(os.path.expanduser(raw_path)))
        try:
            resolved = expanded.resolve(strict=True)
        except OSError:
            errors.append(f"Not found: {raw_path}")
            continue
        if not resolved.is_dir():
            errors.append(f"Not a directory: {raw_path}")
            continue

        key = str(resolved).lower()
        if key in seen:
            continue
        seen.add(key)

        content_type = str(entry.get("content_type") or "mixed").lower()
        if content_type not in CONTENT_TYPES:
            errors.append(f"Unknown content type '{content_type}' for {raw_path}")
            content_type = "mixed"

        cleaned.append({
            "path": str(resolved),
            "content_type": content_type,
            "label": str(entry.get("label") or "").strip(),
        })
    return cleaned


_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "scan_interval": (5, 86400),
    "thumbnail_workers": (1, 16),
    "max_cache_mb": (50, 50000),
    "image_max_cache_mb": (32, 16384),
    "hls_max_cache_mb": (128, 102400),
    "stream_buffer_mb": (1, 512),
    "trickplay_interval": (2, 120),
    "port": (1, 65535),
    "log_max_mb": (1, 512),
    "log_backups": (0, 20),
    "tracker_scrobble_percent": (50, 100),
}
_BOOL_FIELDS = (
    "auto_scan", "mdns_enabled", "hls_enabled", "allow_hevc_direct", "trickplay", "online_metadata",
    "allow_viewer_identify", "require_viewer_login", "extensions_enabled",
    "extensions_allow_nsfw", "log_to_file", "log_to_console",
)
_TRANSCODE_NONEMPTY = ("video_codec", "audio_codec", "max_video_bitrate", "audio_bitrate")
_TRANSCODE_INT_BOUNDS = {"crf": (0, 51), "max_concurrent": (1, 16)}
_TRANSCODE_CHOICES = {"preset": PRESETS, "hwaccel": HWACCEL_CHOICES}


def _clean_choice(value, choices: tuple[str, ...], field: str,
                  errors: list[str], default: str | None = None) -> str | None:
    text = str((default if value is None and default is not None else value) or "").strip().lower()
    if text not in choices:
        errors.append(f"{field} must be one of: {', '.join(choices)}")
        return None
    return text


def _clean_nonempty(value, field: str, errors: list[str],
                    max_length: int | None = None) -> str | None:
    text = str(value).strip()
    if not text:
        errors.append(f"{field} cannot be empty")
        return None
    if max_length is not None and len(text) > max_length:
        errors.append(f"{field} must be {max_length} characters or fewer")
        return None
    return text


def _clean_existing_path(value, field: str, errors: list[str]) -> str | None:
    text = str(value or "").strip()
    if text:
        candidate = Path(os.path.expandvars(os.path.expanduser(text)))
        if not candidate.exists():
            errors.append(f"{field} does not exist: {text}")
            return None
    return text


def _clean_api_key(value, field: str, errors: list[str]) -> str | None:
    text = str(value or "").strip()
    if text and (len(text) > 128 or any(ch.isspace() for ch in text)):
        errors.append(f"{field} does not look like an API key")
        return None
    return text


def _clean_transcode(value, errors: list[str]) -> dict | None:
    """Validate nested transcode settings dict using declarative constraints."""
    if not isinstance(value, dict):
        errors.append("transcode must be an object")
        return None

    out: dict = {}
    for key in _TRANSCODE_NONEMPTY:
        if key in value:
            cleaned = _clean_nonempty(value[key], f"transcode.{key}", errors)
            if cleaned is not None:
                out[key] = cleaned

    for key, choices in _TRANSCODE_CHOICES.items():
        if key in value:
            default = "none" if key == "hwaccel" else None
            cleaned = _clean_choice(value[key], choices, f"transcode.{key}", errors, default=default)
            if cleaned is not None:
                out[key] = cleaned

    for key, (low, high) in _TRANSCODE_INT_BOUNDS.items():
        if key in value:
            number = _as_int(value[key], low, high, f"transcode.{key}", errors)
            if number is not None:
                out[key] = number

    if "resolution" in value:
        text = str(value["resolution"]).strip().lower()
        parts = text.split("x")
        if len(parts) != 2 or not all(p.isdigit() and int(p) > 0 for p in parts):
            errors.append("transcode.resolution must look like 1280x720")
        else:
            out["resolution"] = f"{int(parts[0])}x{int(parts[1])}"

    return out


def validate(payload: dict) -> tuple[dict, list[str]]:
    """Return (accepted settings, errors). Unknown keys are ignored."""
    if not isinstance(payload, dict):
        return {}, ["settings must be a JSON object"]

    errors: list[str] = []
    clean: dict = {}

    if "server_name" in payload:
        name = _clean_nonempty(payload["server_name"], "server_name", errors, max_length=64)
        if name is not None:
            clean["server_name"] = name

    if "host" in payload:
        host = _clean_nonempty(payload["host"], "host", errors)
        if host is not None:
            clean["host"] = host

    if "media_dirs" in payload:
        dirs = _clean_media_dirs(payload["media_dirs"], errors)
        if dirs is not None:
            # An empty list is allowed: the server starts without media and
            # points the user at this page to add some.
            clean["media_dirs"] = dirs

    for key, (low, high) in _INT_BOUNDS.items():
        if key in payload:
            number = _as_int(payload[key], low, high, key, errors)
            if number is not None:
                clean[key] = number

    for key in _BOOL_FIELDS:
        if key in payload:
            clean[key] = bool(payload[key])

    for key in (
        "tmdb_api_key", "omdb_api_key",
        "anilist_client_id", "anilist_client_secret",
        "mal_client_id", "trakt_client_id", "trakt_client_secret",
    ):
        if key in payload:
            cleaned = _clean_api_key(payload[key], key, errors)
            if cleaned is not None:
                clean[key] = cleaned

    for key in ("ffmpeg_path", "ffprobe_path"):
        if key in payload:
            cleaned = _clean_existing_path(payload[key], key, errors)
            if cleaned is not None:
                clean[key] = cleaned

    if "log_verbosity" in payload:
        verbosity = _clean_choice(payload["log_verbosity"], VERBOSITY, "log_verbosity", errors)
        if verbosity is not None:
            clean["log_verbosity"] = verbosity

    if "transcode" in payload:
        transcode = _clean_transcode(payload["transcode"], errors)
        if transcode:
            clean["transcode"] = transcode

    return clean, errors


def restart_required(previous: dict, incoming: dict) -> list[str]:
    """Saved keys that will not take effect until the server restarts."""
    return [key for key in RESTART_REQUIRED
            if key in incoming and incoming[key] != previous.get(key)]
