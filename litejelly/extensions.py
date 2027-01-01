"""Extension manager: repo sync, SHA-256 ZIP install, sideloading, and caches.

Implements the Aniyomi-style modular Python extension runtime for LiteJelly
without requiring third-party packages at baseline. External sources may
optionally declare ``beautifulsoup4`` or ``cryptography`` in their manifest;
when missing, extensions report explicit dependency warnings rather than
crashing the server.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
import hashlib
import importlib.util
import io
import json
import logging
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
import sys
import threading
import time
from typing import Any
from urllib.parse import urljoin
import urllib.request
import zipfile

from .config import Config
from .ext_crypto import ExtensionDependencyError
from .ext_sdk import (
    AnimeSource,
    BaseHosterRegistry,
    ExtSetting,
    HttpClient,
    PageResult,
    RemoteAnime,
    RemoteEpisode,
    RemoteSubtitle,
    SDK_VERSION,
    VideoSource,
    missing_dependencies_for,
    optional_dependency_status,
)
from .net import open_remote, validate_remote_url
from .paths import resolve_within
from .store import ProgressStore

log = logging.getLogger("litejelly.extensions")

EXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
MAX_EXT_BUNDLE_BYTES = 10 * 1024 * 1024
MAX_EXT_MANIFEST_BYTES = 2 * 1024 * 1024
CATALOG_TTL_SECONDS = 300.0
DETAILS_REFRESH_COOLDOWN_SECONDS = 30.0
VIDEO_CACHE_TTL_SECONDS = 900.0
MEDIA_TOKEN_TTL_SECONDS = 3600.0
# Admin-console details that viewers never need (secrets, server paths, other profiles).
_ADMIN_ONLY_EXT_FIELDS = (
    "settings", "settings_schema", "secret_set", "source_dir", "entry",
    "class_name", "user_access", "allowed_hosts", "strict_hosts", "repo_id",
)


class ExtensionInstallError(RuntimeError):
    """Raised when a repository, manifest, or extension bundle is invalid."""


class ExtensionAccessError(PermissionError):
    """Raised when a viewer lacks permission to use a requested extension."""


def validate_ext_id(ext_id: str) -> str:
    clean = str(ext_id or "").strip().lower()
    if not EXT_ID_RE.fullmatch(clean):
        raise ExtensionInstallError(
            "Extension ID must be 2-48 lowercase letters, digits, '_' or '-'."
        )
    return clean


def make_repo_id(url_or_name: str) -> str:
    digest = hashlib.sha256(str(url_or_name or "").strip().encode("utf-8")).hexdigest()[:12]
    return f"repo_{digest}"


def ext_item_key(ext_id: str, item_id: str) -> str:
    digest = hashlib.sha256(f"{ext_id}\0{item_id}".encode("utf-8")).hexdigest()[:16]
    return f"ext:{ext_id}:{digest}"


def ext_video_id(ext_id: str, episode_id: str) -> str:
    digest = hashlib.sha256(f"{ext_id}\0ep\0{episode_id}".encode("utf-8")).hexdigest()[:16]
    return f"ext:{ext_id}:{digest}"


def _inspect_and_extract_zip(raw_bytes: bytes, dest_dir: Path) -> Path:
    """Safely extract a validated ZIP bundle into ``dest_dir``.

    Rejects oversized archives, symlinks, absolute paths, and ``..`` traversal.
    Supports either top-level ``manifest.json`` or a single wrapper folder.
    """
    if len(raw_bytes) > MAX_EXT_BUNDLE_BYTES:
        raise ExtensionInstallError(
            f"Extension bundle exceeds {MAX_EXT_BUNDLE_BYTES // (1024 * 1024)} MB limit."
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ExtensionInstallError("Uploaded bundle is not a valid .zip/.ljext archive.") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ExtensionInstallError("Extension archive is empty.")
        total_uncompressed = 0
        valid_members: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for info in infos:
            norm = info.filename.replace("\\", "/")
            if "\x00" in norm or norm.startswith("/"):
                raise ExtensionInstallError(f"Unsafe path in archive: {info.filename}")
            posix = PurePosixPath(norm)
            if any(part in ("..", "") and part != "" for part in posix.parts) or ".." in posix.parts:
                raise ExtensionInstallError(f"Path traversal blocked in archive: {info.filename}")
            if posix.drive:
                raise ExtensionInstallError(f"Drive path blocked in archive: {info.filename}")
            # Block Unix symlinks (external_attr >> 16 == S_IFLNK)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise ExtensionInstallError(f"Symlinks are forbidden in extensions: {info.filename}")
            total_uncompressed += max(0, info.file_size)
            if total_uncompressed > MAX_EXT_BUNDLE_BYTES * 3:
                raise ExtensionInstallError("Uncompressed extension archive is too large.")
            if not info.is_dir():
                valid_members.append((info, posix))

        # Detect single root wrapper folder if manifest.json sits one level deep
        root_prefix: str | None = None
        top_dirs = {m.parts[0] for _, m in valid_members if len(m.parts) > 1}
        has_top_manifest = any(len(m.parts) == 1 and m.name == "manifest.json" for _, m in valid_members)
        if not has_top_manifest and len(top_dirs) == 1:
            candidate = next(iter(top_dirs))
            if any(len(m.parts) == 2 and m.parts[0] == candidate and m.name == "manifest.json" for _, m in valid_members):
                root_prefix = candidate

        dest_dir.mkdir(parents=True, exist_ok=True)
        for info, posix in valid_members:
            rel_parts = posix.parts[1:] if (root_prefix and posix.parts[0] == root_prefix) else posix.parts
            if not rel_parts or any(p in ("..", ".") for p in rel_parts):
                continue
            target = (dest_dir / Path(*rel_parts)).resolve()
            dest_real = dest_dir.resolve()
            if target != dest_real and dest_real not in target.parents:
                raise ExtensionInstallError(f"Archive path escapes extension root: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    return dest_dir


def _load_manifest(ext_dir: Path) -> dict[str, Any]:
    manifest_path = resolve_within(ext_dir, "manifest.json")
    if manifest_path is None or not manifest_path.is_file():
        raise ExtensionInstallError("Extension directory is missing manifest.json.")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExtensionInstallError(f"Invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ExtensionInstallError("manifest.json must be a JSON object.")

    ext_id = validate_ext_id(manifest.get("id", ""))
    name = str(manifest.get("name") or "").strip()
    if not name:
        raise ExtensionInstallError("manifest.json requires a non-empty 'name'.")
    entry = str(manifest.get("entry") or "source.py").strip()
    entry_path = resolve_within(ext_dir, entry)
    if entry_path is None or not entry_path.is_file():
        raise ExtensionInstallError(f"manifest.json entry file missing or unsafe: {entry}")

    allowed_hosts = manifest.get("allowed_hosts") or []
    if not isinstance(allowed_hosts, list):
        raise ExtensionInstallError("manifest.json 'allowed_hosts' must be a list of hostnames.")

    required_pkgs = manifest.get("required_packages") or []
    if not isinstance(required_pkgs, list):
        raise ExtensionInstallError("manifest.json 'required_packages' must be a list.")

    icon = str(manifest.get("icon") or "").strip()
    if icon and not icon.startswith(("http://", "https://")):
        icon_file = resolve_within(ext_dir, icon)
        if icon_file is None:
            icon = ""

    return {
        "id": ext_id,
        "name": name[:80],
        "pkg": str(manifest.get("pkg") or "").strip()[:120],
        "version": str(manifest.get("version") or "1.0.0").strip()[:32],
        "sdk_version": int(manifest.get("sdk_version") or SDK_VERSION),
        "lang": str(manifest.get("lang") or "en").strip().lower()[:16],
        "nsfw": bool(manifest.get("nsfw", False)),
        "entry": entry,
        "class_name": str(manifest.get("class_name") or "").strip(),
        "icon": icon,
        "description": str(manifest.get("description") or "").strip()[:400],
        "allowed_hosts": [str(h).strip() for h in allowed_hosts if str(h).strip()],
        "strict_hosts": bool(manifest.get("strict_hosts", False)),
        "required_packages": [str(p).strip() for p in required_pkgs if str(p).strip()],
    }


def _find_source_class(module: Any, class_name: str) -> type[AnimeSource]:
    if class_name:
        cls = getattr(module, class_name, None)
        if isinstance(cls, type) and issubclass(cls, AnimeSource):
            return cls
        raise ExtensionInstallError(f"Extension class '{class_name}' not found or does not extend AnimeSource.")
    for attr_name in dir(module):
        obj = getattr(module, attr_name)
        if isinstance(obj, type) and issubclass(obj, AnimeSource) and obj is not AnimeSource:
            return obj
    raise ExtensionInstallError("No AnimeSource subclass found in extension entry module.")


class CustomFeedSource(AnimeSource):
    """Generic M3U / JSON playlist adapter configured strictly by Admin URL.

    Ships with no hardcoded third-party sites or playlists. Returns empty lists
    until the server admin sets a self-hosted or authorized ``feed_url``.
    """

    id = "custom_feed"
    name = "Custom M3U / JSON Feed"
    lang = "multi"
    version = "1.0.0"
    supports_latest = False
    supports_search = True
    nsfw = False

    def settings_schema(self) -> list[ExtSetting]:
        return [
            ExtSetting(
                key="feed_url",
                label="Playlist URL (.m3u / .m3u8 / .json)",
                kind="url",
                help_text="HTTPS URL to a self-hosted M3U playlist or JSON catalog feed.",
            ),
            ExtSetting(
                key="user_agent",
                label="Custom User-Agent (optional)",
                kind="text",
            ),
        ]

    def _load_entries(self) -> list[dict[str, Any]]:
        feed_url = str(self.settings.get("feed_url") or "").strip()
        if not feed_url:
            return []
        headers = {}
        ua = str(self.settings.get("user_agent") or "").strip()
        if ua:
            headers["User-Agent"] = ua
        raw = self.http.get(feed_url, headers=headers)
        stripped = raw.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            parsed = json.loads(raw)
            items = parsed.get("items") if isinstance(parsed, dict) else parsed
            if not isinstance(items, list):
                return []
            out: list[dict[str, Any]] = []
            for idx, entry in enumerate(items):
                if not isinstance(entry, dict):
                    continue
                item_id = str(entry.get("id") or f"item_{idx}")
                stream_url = str(entry.get("url") or entry.get("stream_url") or "").strip()
                out.append({
                    "id": item_id,
                    "title": str(entry.get("title") or item_id),
                    "poster_url": str(entry.get("poster_url") or entry.get("poster") or ""),
                    "description": str(entry.get("description") or ""),
                    "media_type": str(entry.get("media_type") or "shows"),
                    "episodes": entry.get("episodes") if isinstance(entry.get("episodes"), list) else (
                        [{"id": f"{item_id}::1", "title": str(entry.get("title") or "Watch"), "url": stream_url}]
                        if stream_url else []
                    ),
                })
            return out

        # Parse standard #EXTM3U / #EXTINF playlist
        entries: list[dict[str, Any]] = []
        pending_title = ""
        pending_logo = ""
        pending_group = ""
        for line in raw.splitlines():
            text = line.strip()
            if not text:
                continue
            if text.startswith("#EXTINF"):
                m_logo = re.search(r'tvg-logo="([^"]*)"', text)
                m_group = re.search(r'group-title="([^"]*)"', text)
                pending_logo = m_logo.group(1) if m_logo else ""
                pending_group = m_group.group(1) if m_group else ""
                pending_title = text.split(",", 1)[1].strip() if "," in text else "Stream"
            elif not text.startswith("#"):
                abs_url = urljoin(feed_url, text)
                eid = hashlib.sha256(abs_url.encode("utf-8")).hexdigest()[:12]
                entries.append({
                    "id": eid,
                    "title": pending_title or abs_url,
                    "poster_url": pending_logo,
                    "description": pending_group,
                    "media_type": "shows",
                    "episodes": [{"id": f"{eid}::1", "title": pending_title or "Stream", "url": abs_url}],
                })
                pending_title = ""
                pending_logo = ""
                pending_group = ""
        return entries

    def popular(self, page: int = 1, filters: dict[str, Any] | None = None) -> PageResult:
        entries = self._load_entries()
        items = [
            RemoteAnime(
                id=e["id"],
                title=e["title"],
                poster_url=e.get("poster_url", ""),
                description=e.get("description", ""),
                media_type=e.get("media_type", "shows"),
            )
            for e in entries
        ]
        return PageResult(items=items, has_next=False)

    def search(self, query: str, page: int = 1, filters: dict[str, Any] | None = None) -> PageResult:
        q = query.strip().lower()
        all_items = self.popular(page=1, filters=filters).items
        matched = [item for item in all_items if not q or q in item.title.lower()]
        return PageResult(items=matched, has_next=False)

    def details(self, anime_id: str) -> RemoteAnime:
        for e in self._load_entries():
            if e["id"] == anime_id:
                return RemoteAnime(
                    id=e["id"],
                    title=e["title"],
                    poster_url=e.get("poster_url", ""),
                    description=e.get("description", ""),
                    media_type=e.get("media_type", "shows"),
                )
        raise KeyError(anime_id)

    def episodes(self, anime_id: str) -> list[RemoteEpisode]:
        for e in self._load_entries():
            if e["id"] == anime_id:
                out: list[RemoteEpisode] = []
                for idx, ep in enumerate(e.get("episodes") or (), start=1):
                    out.append(RemoteEpisode(
                        id=str(ep.get("id") or f"{anime_id}::{idx}"),
                        title=str(ep.get("title") or f"Episode {idx}"),
                        episode_number=float(ep.get("episode") or idx),
                        season_number=int(ep.get("season") or 1),
                        url=str(ep.get("url") or ""),
                    ))
                return out
        return []

    def video_links(self, episode_id: str) -> list[VideoSource]:
        for e in self._load_entries():
            for ep in e.get("episodes") or ():
                if str(ep.get("id")) == episode_id:
                    url = str(ep.get("url") or "")
                    if url:
                        return [VideoSource(url=url, quality="Auto", server="Feed")]
        return []


@dataclass
class _MediaToken:
    url: str
    headers: dict[str, str]
    allowed_hosts: tuple[str, ...]
    created_at: float
    kind: str = "stream"  # stream | hls | hls-asset | sub | art
    ext_id: str = ""


class _SerializedSourceProxy:
    """Serialize all method calls on an extension that opts into ``serialized: true``."""

    def __init__(self, target: AnimeSource) -> None:
        self._target = target
        self._lock = threading.RLock()

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if not callable(attr):
            return attr

        def _locked(*args, **kwargs):
            with self._lock:
                return attr(*args, **kwargs)

        return _locked


def _manifest_requests_serialized(ext_dir: Path) -> bool:
    manifest_path = resolve_within(ext_dir, "manifest.json")
    if manifest_path is None or not manifest_path.is_file():
        return False
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return bool(isinstance(data, dict) and data.get("serialized"))
    except (OSError, json.JSONDecodeError):
        return False


class ExtensionManager:
    """Thread-safe coordinator for installed Python extensions, repos, and caches."""

    def __init__(
        self,
        store: ProgressStore,
        config: Config,
        *,
        _remote_opener=None,
    ) -> None:
        self.store = store
        self.config = config
        self.extensions_dir = config.app_dir / "data" / "extensions"
        self.extensions_dir.mkdir(parents=True, exist_ok=True)
        self._remote_opener = _remote_opener

        self._lock = threading.RLock()
        self._loaded: dict[str, AnimeSource] = {}
        self._load_errors: dict[str, str] = {}
        self._catalog_cache: dict[tuple, tuple[float, Any]] = {}
        self._video_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._details_refreshing: set[str] = set()
        self._details_last_refresh: dict[str, float] = {}
        self._media_tokens: dict[str, _MediaToken] = {}
        self._health: dict[str, dict[str, Any]] = {}
        self._hosters = BaseHosterRegistry()

    def _record_health(self, ext_id: str, ok: bool, latency_ms: float, error: str = "") -> None:
        if not ext_id:
            return
        now = time.time()
        ms = max(0.0, float(latency_ms))
        with self._lock:
            h = self._health.get(ext_id)
            if h is None:
                h = {
                    "requests": 0,
                    "errors": 0,
                    "consecutive_errors": 0,
                    "avg_latency_ms": 0.0,
                    "last_latency_ms": 0.0,
                    "last_error": "",
                    "last_ok_at": 0.0,
                    "last_err_at": 0.0,
                }
                self._health[ext_id] = h
            h["requests"] += 1
            if ok:
                h["consecutive_errors"] = 0
                h["last_ok_at"] = now
                h["last_latency_ms"] = round(ms, 1)
                if h["avg_latency_ms"] <= 0:
                    h["avg_latency_ms"] = round(ms, 1)
                else:
                    h["avg_latency_ms"] = round(h["avg_latency_ms"] * 0.7 + ms * 0.3, 1)
            else:
                h["errors"] += 1
                h["consecutive_errors"] += 1
                h["last_err_at"] = now
                h["last_error"] = str(error or "Request failed")[:140]

    def record_playback_error(self, ext_id: str, server: str = "", reason: str = "") -> None:
        """Record a client-reported extension playback failure in health stats."""
        msg = f"{server}: {reason}" if server and reason else (reason or server or "Playback failed")
        self._record_health(str(ext_id or "").strip(), False, 0.0, msg)

    def health_snapshot(self, ext_id: str) -> dict[str, Any]:
        with self._lock:
            h = dict(self._health.get(ext_id) or {})
        reqs = int(h.get("requests") or 0)
        errs = int(h.get("errors") or 0)
        consec = int(h.get("consecutive_errors") or 0)
        if reqs == 0:
            status = "unknown"
        elif consec >= 3:
            status = "down"
        elif consec >= 1 or (errs / reqs) >= 0.25:
            status = "degraded"
        else:
            status = "ok"
        return {
            "status": status,
            "requests": reqs,
            "errors": errs,
            "consecutive_errors": consec,
            "avg_latency_ms": float(h.get("avg_latency_ms") or 0.0),
            "last_latency_ms": float(h.get("last_latency_ms") or 0.0),
            "last_error": str(h.get("last_error") or ""),
        }

    # --- Optional dependencies & remote fetch helper -----------------
    def dependency_status(self) -> dict[str, dict[str, Any]]:
        return optional_dependency_status()

    def _fetch_remote_bytes(self, url: str, allowed_hosts: tuple[str, ...] = (), max_bytes: int = MAX_EXT_BUNDLE_BYTES) -> bytes:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "LiteJelly-ExtensionManager/1.0"},
            method="GET",
        )
        if self._remote_opener is not None:
            resp = self._remote_opener(req, 20.0, allowed_hosts)
        else:
            validate_remote_url(url, allowed_hosts)
            resp = open_remote(req, timeout=20.0, allowed_hosts=allowed_hosts)
        with resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ExtensionInstallError("Remote payload exceeds allowed size limit.")
                chunks.append(chunk)
        return b"".join(chunks)

    # --- Repository Management ---------------------------------------
    def add_or_sync_repo(self, url: str, *, name: str = "", repo_id: str = "") -> dict[str, Any]:
        clean_url = str(url or "").strip()
        validate_remote_url(clean_url)
        rid = repo_id.strip() or make_repo_id(clean_url)
        existing = self.store.get_ext_repo(rid)
        repo_name = name.strip() or (existing["name"] if existing else "") or clean_url.split("/")[2]
        now = time.time()
        try:
            raw = self._fetch_remote_bytes(clean_url, max_bytes=MAX_EXT_MANIFEST_BYTES)
            parsed = json.loads(raw.decode("utf-8-sig"))
            manifest = self._normalize_repo_manifest(parsed, clean_url, repo_name)
            return self.store.upsert_ext_repo(
                rid,
                manifest["name"] or repo_name,
                clean_url,
                enabled=True,
                last_synced_at=now,
                last_error="",
                manifest=manifest,
            )
        except Exception as exc:
            log.warning("Failed to sync repo %s: %s", clean_url, exc)
            return self.store.upsert_ext_repo(
                rid,
                repo_name,
                clean_url,
                enabled=True,
                last_synced_at=now,
                last_error=str(exc),
                manifest=(existing["manifest"] if existing else {}),
            )

    def sync_repo(self, repo_id: str) -> dict[str, Any]:
        repo = self.store.get_ext_repo(repo_id)
        if repo is None:
            raise ExtensionInstallError(f"Unknown repository: {repo_id}")
        return self.add_or_sync_repo(repo["url"], name=repo["name"], repo_id=repo["id"])

    def delete_repo(self, repo_id: str) -> bool:
        return self.store.delete_ext_repo(repo_id)

    @staticmethod
    def _normalize_repo_manifest(parsed: Any, base_url: str, fallback_name: str) -> dict[str, Any]:
        if isinstance(parsed, list):
            raw_pkgs = parsed
            repo_name = fallback_name
        elif isinstance(parsed, dict):
            repo_name = str(parsed.get("name") or fallback_name).strip()
            raw_pkgs = parsed.get("packages") or parsed.get("extensions") or parsed.get("items") or []
        else:
            raise ExtensionInstallError("Repo index must be a JSON list or object.")

        if not isinstance(raw_pkgs, list):
            raise ExtensionInstallError("Repo index 'packages' must be a list.")

        packages: list[dict[str, Any]] = []
        for entry in raw_pkgs:
            if not isinstance(entry, dict):
                continue
            raw_id = entry.get("id") or ""
            try:
                ext_id = validate_ext_id(raw_id)
            except ExtensionInstallError:
                continue
            dl = str(entry.get("download_url") or entry.get("url") or entry.get("zip") or "").strip()
            if not dl:
                continue
            dl = urljoin(base_url, dl)
            icon = str(entry.get("icon_url") or entry.get("icon") or "").strip()
            if icon:
                icon = urljoin(base_url, icon)
            packages.append({
                "id": ext_id,
                "name": str(entry.get("name") or ext_id).strip(),
                "pkg": str(entry.get("pkg") or "").strip(),
                "version": str(entry.get("version") or "1.0.0").strip(),
                "lang": str(entry.get("lang") or "en").strip().lower(),
                "nsfw": bool(entry.get("nsfw", False)),
                "sha256": str(entry.get("sha256") or "").strip().lower(),
                "download_url": dl,
                "icon_url": icon,
                "description": str(entry.get("description") or "").strip(),
                "required_packages": [
                    str(p).strip() for p in (entry.get("required_packages") or []) if str(p).strip()
                ],
            })
        return {"name": repo_name, "packages": packages}

    # --- Installation & Lifecycle ------------------------------------
    def install_from_repo(
        self,
        repo_id: str,
        ext_id: str,
        *,
        allowed_profile_ids: list[int] | None = None,
        allow_unverified: bool = False,
    ) -> dict[str, Any]:
        clean_id = validate_ext_id(ext_id)
        repo = self.store.get_ext_repo(repo_id)
        if repo is None:
            raise ExtensionInstallError(f"Repository '{repo_id}' not found.")
        packages = repo.get("manifest", {}).get("packages") or []
        pkg = next((p for p in packages if p.get("id") == clean_id), None)
        if pkg is None:
            raise ExtensionInstallError(f"Package '{clean_id}' not found in repository '{repo['name']}'.")

        dl_url = pkg["download_url"]
        raw = self._fetch_remote_bytes(dl_url)
        expected_sha = str(pkg.get("sha256") or "").strip().lower()
        if expected_sha:
            actual_sha = hashlib.sha256(raw).hexdigest().lower()
            if actual_sha != expected_sha:
                raise ExtensionInstallError(
                    f"SHA-256 verification failed for '{clean_id}' (expected {expected_sha[:12]}..., got {actual_sha[:12]}...)."
                )
        elif not allow_unverified:
            raise ExtensionInstallError(
                f"Package '{clean_id}' has no SHA-256 checksum. Confirm installing without checksum verification to continue."
            )
        return self.install_zip_bytes(
            raw,
            repo_id=repo_id,
            allowed_profile_ids=allowed_profile_ids,
        )

    def install_zip_bytes(
        self,
        raw_bytes: bytes,
        *,
        repo_id: str = "",
        allowed_profile_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        staging_dir = self.extensions_dir / f"_stage_{secrets.token_hex(6)}"
        try:
            _inspect_and_extract_zip(raw_bytes, staging_dir)
            meta = _load_manifest(staging_dir)
            target_dir = self.extensions_dir / meta["id"]
            if target_dir.exists():
                shutil.rmtree(target_dir)
            shutil.move(str(staging_dir), str(target_dir))
        except Exception:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        return self._register_installed(meta, target_dir, repo_id=repo_id, allowed_profile_ids=allowed_profile_ids)

    def install_local_dir(
        self,
        source_path: str | Path,
        *,
        allowed_profile_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        src = Path(source_path).resolve()
        if not src.is_dir():
            raise ExtensionInstallError(f"Extension folder does not exist: {source_path}")
        meta = _load_manifest(src)
        target_dir = self.extensions_dir / meta["id"]
        if src != target_dir:
            if target_dir.exists():
                shutil.rmtree(target_dir)
            shutil.copytree(src, target_dir)
        return self._register_installed(meta, target_dir, repo_id="local", allowed_profile_ids=allowed_profile_ids)

    def install_custom_feed(
        self,
        *,
        ext_id: str = "custom_feed",
        name: str = "Custom M3U / JSON Feed",
        feed_url: str = "",
        user_agent: str = "",
        allowed_profile_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        clean_id = validate_ext_id(ext_id)
        settings: dict[str, Any] = {}
        if feed_url.strip():
            validate_remote_url(feed_url.strip())
            settings["feed_url"] = feed_url.strip()
        if user_agent.strip():
            settings["user_agent"] = user_agent.strip()
        record = self.store.upsert_installed_extension(
            ext_id=clean_id,
            repo_id="builtin",
            name=name.strip() or "Custom M3U / JSON Feed",
            version="1.0.0",
            sdk_version=SDK_VERSION,
            lang="multi",
            nsfw=False,
            enabled=True,
            source_dir="__builtin__:custom_feed",
            entry="custom_feed",
            class_name="CustomFeedSource",
            description="Self-hosted M3U or JSON playlist adapter configured by server admin.",
            allowed_hosts=[],
            required_packages=[],
            settings=settings,
            allowed_profile_ids=allowed_profile_ids,
        )
        with self._lock:
            self._loaded.pop(clean_id, None)
            self._load_errors.pop(clean_id, None)
            self._clear_caches_for_ext(clean_id)
        return self.enrich_extension_status(record)

    def _register_installed(
        self,
        meta: dict[str, Any],
        target_dir: Path,
        *,
        repo_id: str = "",
        allowed_profile_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        # Probe load first so syntax/missing-class issues surface clearly (while still
        # permitting optional-dependency warnings).
        record = self.store.upsert_installed_extension(
            ext_id=meta["id"],
            repo_id=repo_id,
            name=meta["name"],
            pkg=meta["pkg"],
            version=meta["version"],
            sdk_version=meta["sdk_version"],
            lang=meta["lang"],
            nsfw=meta["nsfw"],
            enabled=True,
            source_dir=str(target_dir),
            entry=meta["entry"],
            class_name=meta["class_name"],
            icon=meta["icon"],
            description=meta["description"],
            allowed_hosts=meta["allowed_hosts"],
            strict_hosts=meta["strict_hosts"],
            required_packages=meta["required_packages"],
            allowed_profile_ids=allowed_profile_ids,
        )
        with self._lock:
            self._loaded.pop(meta["id"], None)
            self._load_errors.pop(meta["id"], None)
            self._clear_caches_for_ext(meta["id"])
        # Warm load to collect class-level required_packages, validate syntax, and seed defaults.
        try:
            src = self._load_source(record)
            cls_pkgs = tuple(getattr(src, "required_packages", ()) or ())
            merged_pkgs = list(dict.fromkeys([*record["required_packages"], *cls_pkgs]))
            existing_settings = dict(record.get("settings") or {})
            seeded_settings = dict(existing_settings)
            for field in (src.settings_schema() or ()):
                if isinstance(field, ExtSetting) and field.key and not field.secret:
                    if field.key not in seeded_settings and field.default != "":
                        seeded_settings[field.key] = field.default
            if merged_pkgs != record["required_packages"] or seeded_settings != existing_settings:
                record = self.store.upsert_installed_extension(
                    ext_id=meta["id"],
                    repo_id=repo_id,
                    name=meta["name"],
                    pkg=meta["pkg"],
                    version=meta["version"],
                    sdk_version=meta["sdk_version"],
                    lang=meta["lang"],
                    nsfw=meta["nsfw"],
                    source_dir=str(target_dir),
                    entry=meta["entry"],
                    class_name=meta["class_name"],
                    icon=meta["icon"],
                    description=meta["description"],
                    allowed_hosts=meta["allowed_hosts"],
                    strict_hosts=meta["strict_hosts"],
                    required_packages=merged_pkgs,
                    settings=seeded_settings,
                    allowed_profile_ids=allowed_profile_ids,
                )
        except Exception as exc:
            with self._lock:
                self._load_errors[meta["id"]] = str(exc)
        return self.enrich_extension_status(record)

    def uninstall_extension(self, ext_id: str) -> bool:
        clean_id = validate_ext_id(ext_id)
        record = self.store.get_installed_extension(clean_id)
        with self._lock:
            self._loaded.pop(clean_id, None)
            self._load_errors.pop(clean_id, None)
            self._clear_caches_for_ext(clean_id)
        deleted = self.store.delete_installed_extension(clean_id)
        if record and record["source_dir"] and not record["source_dir"].startswith("__builtin__:"):
            ext_path = Path(record["source_dir"])
            if ext_path.exists() and self.extensions_dir.resolve() in ext_path.resolve().parents:
                shutil.rmtree(ext_path, ignore_errors=True)
        return deleted

    def _clear_caches_for_ext(self, ext_id: str) -> None:
        self._catalog_cache = {
            k: v for k, v in self._catalog_cache.items() if k[0] != ext_id
        }
        with self._lock:
            self._details_refreshing = {
                k for k in self._details_refreshing if not k.startswith(f"ext:{ext_id}:")
            }
            self._details_last_refresh = {
                k: v for k, v in self._details_last_refresh.items() if not k.startswith(f"ext:{ext_id}:")
            }
        prefix = f"ext:{ext_id}:"
        self._video_cache = {
            k: v for k, v in self._video_cache.items() if not k.startswith(prefix)
        }

    def _extension_settings_schema(self, record: dict[str, Any]) -> list[ExtSetting]:
        missing = missing_dependencies_for(record.get("required_packages") or [])
        if missing:
            return []
        try:
            src = self._get_source(record["id"])
            raw = src.settings_schema()
        except Exception:
            return []
        return [item for item in (raw or []) if isinstance(item, ExtSetting) and item.key]

    def validate_extension_settings(
        self,
        ext_id: str,
        incoming: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        """Validate and merge admin settings against the extension's declared schema."""
        rec = self.store.get_installed_extension(ext_id)
        if rec is None:
            return {}, "Unknown extension"
        existing = dict(rec.get("settings") or {})
        schema = self._extension_settings_schema(rec)
        if not schema:
            missing = missing_dependencies_for(rec.get("required_packages") or [])
            with self._lock:
                has_load_error = bool(self._load_errors.get(rec["id"]))
            if missing or has_load_error:
                return {}, "Cannot update settings while extension failed to load or is missing dependencies."
            clean = dict(existing)
            for key, val in incoming.items():
                k = str(key or "").strip()
                if not k:
                    continue
                if isinstance(val, bool):
                    clean[k] = val
                elif val is None:
                    clean[k] = ""
                else:
                    clean[k] = str(val).strip()
            return clean, ""

        merged = dict(existing)
        for field in schema:
            if field.key not in incoming:
                continue
            raw_val = incoming[field.key]
            if field.kind == "toggle":
                merged[field.key] = bool(raw_val)
                continue
            text = str(raw_val if raw_val is not None else "").strip()
            if field.secret and not text:
                # Leaving a secret field blank keeps the existing saved secret.
                continue
            if field.kind == "select":
                allowed = {
                    str(opt.get("value", "")).strip()
                    for opt in (field.options or [])
                    if isinstance(opt, dict)
                }
                if text and text not in allowed:
                    return {}, f"Invalid option for '{field.label}'."
                merged[field.key] = text or str(field.default or "")
                continue
            if field.kind == "url" and text and not text.startswith("https://"):
                return {}, f"'{field.label}' must start with https://."
            merged[field.key] = text
        return merged, ""

    def get_playback_defaults(self, ext_id: str) -> dict[str, str]:
        """Return sanitized playback defaults declared by an extension."""
        fallback = {"server_id": "", "audio_type": "", "quality": "", "direct_play": "auto"}
        rec = self.store.get_installed_extension(ext_id)
        if rec is None or missing_dependencies_for(rec.get("required_packages") or []):
            return fallback
        try:
            src = self._get_source(rec["id"])
        except Exception:
            return fallback
        audio = str(getattr(src, "default_audio_type", "") or "").strip().lower()
        if audio not in ("sub", "dub", "raw"):
            audio = ""
        direct = str(getattr(src, "default_direct_play", "auto") or "auto").strip().lower()
        if direct not in ("auto", "proxy", "direct"):
            direct = "auto"
        return {
            "server_id": str(getattr(src, "default_server", "") or "").strip()[:160],
            "audio_type": audio,
            "quality": str(getattr(src, "default_quality", "") or "").strip()[:64],
            "direct_play": direct,
        }

    def enrich_extension_status(self, record: dict[str, Any]) -> dict[str, Any]:
        missing = missing_dependencies_for(record.get("required_packages") or [])
        with self._lock:
            load_err = self._load_errors.get(record["id"], "")
        access = self.store.list_extension_access(record["id"])
        schema = self._extension_settings_schema(record) if not missing else []
        saved = dict(record.get("settings") or {})
        secret_set: dict[str, bool] = {}
        if not schema:
            # Without a schema nothing says which values are secret, so hide them all.
            secret_set = {key: bool(value) for key, value in saved.items()}
            saved = {key: "" for key in saved}
        for field in schema:
            if field.secret:
                secret_set[field.key] = bool(saved.get(field.key))
                saved[field.key] = ""
            elif field.key not in saved and field.default != "":
                saved[field.key] = field.default
        out = dict(record)
        out["settings"] = saved
        out["settings_schema"] = [f.to_dict() for f in schema]
        out["playback_defaults"] = self.get_playback_defaults(record["id"]) if not missing else {
            "server_id": "", "audio_type": "", "quality": "", "direct_play": "auto",
        }
        out["secret_set"] = secret_set
        out["missing_dependencies"] = missing
        out["dependency_ok"] = len(missing) == 0
        out["load_error"] = load_err
        out["user_access"] = {str(pid): allowed for pid, allowed in access.items()}
        return out

    def list_admin_state(self) -> dict[str, Any]:
        repos = self.store.list_ext_repos()
        installed = [self.enrich_extension_status(r) for r in self.store.list_installed_extensions()]
        installed_ids = {r["id"]: r for r in installed}
        available: list[dict[str, Any]] = []
        for repo in repos:
            for pkg in repo.get("manifest", {}).get("packages") or []:
                item = dict(pkg)
                item["repo_id"] = repo["id"]
                item["repo_name"] = repo["name"]
                inst = installed_ids.get(pkg["id"])
                item["installed"] = inst is not None
                item["installed_version"] = inst["version"] if inst else ""
                item["missing_dependencies"] = missing_dependencies_for(item.get("required_packages") or [])
                available.append(item)
        return {
            "repos": repos,
            "installed": installed,
            "available": available,
            "dependencies": self.dependency_status(),
            "extensions_enabled": bool(self.config.extensions_enabled),
            "extensions_allow_nsfw": bool(self.config.extensions_allow_nsfw),
        }

    def list_sources_for_profile(self, profile_id: int) -> list[dict[str, Any]]:
        if not self.config.extensions_enabled:
            return []
        allowed_ids = self.store.list_profile_extension_ids(profile_id)
        out: list[dict[str, Any]] = []
        for rec in self.store.list_installed_extensions():
            if not rec["enabled"]:
                continue
            if rec["nsfw"] and not self.config.extensions_allow_nsfw:
                continue
            if rec["id"] not in allowed_ids:
                continue
            enriched = self.enrich_extension_status(rec)
            for admin_only in _ADMIN_ONLY_EXT_FIELDS:
                enriched.pop(admin_only, None)
            try:
                src = self._get_source(rec["id"])
                enriched["supports_latest"] = bool(getattr(src, "supports_latest", True))
                enriched["supports_search"] = bool(getattr(src, "supports_search", True))
                enriched["filters"] = [f.to_dict() for f in src.filters()]
            except Exception as exc:
                enriched["load_error"] = str(exc)
                enriched["supports_latest"] = False
                enriched["supports_search"] = False
                enriched["filters"] = []
            enriched["health"] = self.health_snapshot(rec["id"])
            out.append(enriched)
        return out

    # --- Source Loading & Permission Checks --------------------------
    def require_profile_access(self, profile_id: int, ext_id: str) -> dict[str, Any]:
        if not self.config.extensions_enabled:
            raise ExtensionAccessError("Extensions are disabled by the server administrator.")
        rec = self.store.get_installed_extension(ext_id)
        if rec is None or not rec["enabled"]:
            raise KeyError(f"Extension '{ext_id}' is not installed or enabled.")
        if rec["nsfw"] and not self.config.extensions_allow_nsfw:
            raise ExtensionAccessError("NSFW extensions are disabled by the server administrator.")
        if not self.store.user_can_access_extension(profile_id, ext_id):
            raise ExtensionAccessError("You do not have permission to use this extension.")
        return rec

    @staticmethod
    def host_policy(record: dict[str, Any] | None, cls_hosts: tuple[str, ...] = ()) -> tuple[str, ...]:
        """Hosts an extension's outbound and media requests are restricted to.

        Empty means any public HTTPS host. Streaming CDNs rotate domains too often
        for a static list, so ``allowed_hosts`` is advisory unless the manifest
        opts into ``strict_hosts``. ``net.validate_remote_url`` always enforces
        HTTPS, port 443, public addresses and checked redirects either way.
        """
        if not record or not record.get("strict_hosts"):
            return ()
        return tuple(dict.fromkeys([*(record.get("allowed_hosts") or ()), *cls_hosts]))

    def artwork_policy(self, record: dict[str, Any] | None) -> tuple[tuple[str, ...], dict[str, str]]:
        """Host policy plus optional source ``image_headers()`` for artwork proxy tokens."""
        if not record:
            return (), {}
        headers: dict[str, str] = {}
        cls_hosts: tuple[str, ...] = ()
        try:
            src = self._get_source(record["id"])
            cls_hosts = tuple(getattr(src, "allowed_hosts", ()) or ())
            raw = src.image_headers() or {}
            if isinstance(raw, dict):
                headers = {str(k): str(v) for k, v in raw.items() if k and v is not None}
        except Exception:
            headers = {}
        return self.host_policy(record, cls_hosts), headers

    def _load_source(self, record: dict[str, Any]) -> AnimeSource:
        ext_id = record["id"]
        if record["source_dir"] == "__builtin__:custom_feed":
            http = HttpClient(
                allowed_hosts=self.host_policy(record),
                _opener=self._remote_opener,
            )
            return CustomFeedSource(http=http, settings=record.get("settings") or {}, hosters=self._hosters)

        ext_dir = Path(record["source_dir"])
        entry_path = resolve_within(ext_dir, record["entry"])
        if entry_path is None or not entry_path.is_file():
            raise ExtensionInstallError(f"Entry file missing for '{ext_id}'.")

        mod_name = f"litejelly_ext_{ext_id}_{int(record['updated_at'] * 1000)}_{secrets.token_hex(2)}"
        spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
        if spec is None or spec.loader is None:
            raise ExtensionInstallError(f"Could not create module loader for '{ext_id}'.")
        mod = importlib.util.module_from_spec(spec)
        added_sys_path = False
        ext_dir_str = str(ext_dir)
        if ext_dir_str not in sys.path:
            sys.path.insert(0, ext_dir_str)
            added_sys_path = True
        try:
            spec.loader.exec_module(mod)
        finally:
            if added_sys_path and ext_dir_str in sys.path:
                sys.path.remove(ext_dir_str)

        cls = _find_source_class(mod, record.get("class_name") or "")
        cls_hosts = tuple(getattr(cls, "allowed_hosts", ()) or ())
        http = HttpClient(allowed_hosts=self.host_policy(record, cls_hosts), _opener=self._remote_opener)
        instance = cls(http=http, settings=record.get("settings") or {}, hosters=self._hosters)
        if bool(getattr(instance, "serialized", False)) or _manifest_requests_serialized(ext_dir):
            return _SerializedSourceProxy(instance)  # type: ignore[return-value]
        return instance

    def _get_source(self, ext_id: str) -> AnimeSource:
        rec = self.store.get_installed_extension(ext_id)
        if rec is None:
            raise KeyError(f"Unknown extension: {ext_id}")
        with self._lock:
            cached = self._loaded.get(ext_id)
            if cached is not None:
                return cached
        missing = missing_dependencies_for(rec.get("required_packages") or [])
        if missing:
            first = missing[0]
            raise ExtensionDependencyError(
                first["package"],
                f"Extension '{rec['name']}' requires optional package '{first['package']}'. "
                f"Install it with: {first['install_hint']}",
            )
        src = self._load_source(rec)
        # Re-check class-level required packages after import
        cls_missing = missing_dependencies_for(tuple(getattr(src, "required_packages", ()) or ()))
        if cls_missing:
            first = cls_missing[0]
            raise ExtensionDependencyError(
                first["package"],
                f"Extension '{rec['name']}' requires optional package '{first['package']}'. "
                f"Install it with: {first['install_hint']}",
            )
        with self._lock:
            self._loaded[ext_id] = src
            self._load_errors.pop(ext_id, None)
        return src

    # --- Source Operations & Caches ----------------------------------
    def _cached_call(self, cache_key: tuple, fn) -> Any:
        now = time.time()
        with self._lock:
            entry = self._catalog_cache.get(cache_key)
            if entry and (now - entry[0]) < CATALOG_TTL_SECONDS:
                return entry[1]
        ext_id = str(cache_key[0]) if cache_key else ""
        t0 = time.monotonic()
        try:
            result = fn()
        except Exception as exc:
            self._record_health(ext_id, False, (time.monotonic() - t0) * 1000.0, str(exc))
            raise
        self._record_health(ext_id, True, (time.monotonic() - t0) * 1000.0)
        with self._lock:
            if len(self._catalog_cache) > 512:
                self._catalog_cache.clear()
            self._catalog_cache[cache_key] = (now, result)
        return result

    def browse(
        self,
        profile_id: int,
        ext_id: str,
        *,
        mode: str = "popular",
        query: str = "",
        page: int = 1,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.require_profile_access(profile_id, ext_id)
        src = self._get_source(ext_id)
        eff_mode = mode if mode in ("popular", "latest", "search") else "popular"
        if eff_mode == "search" and not query.strip():
            eff_mode = "popular"
        filter_key = tuple(sorted((filters or {}).items()))
        cache_key = (ext_id, eff_mode, query.strip(), int(page), filter_key)

        def _run() -> PageResult:
            if eff_mode == "search":
                return src.search(query.strip(), page=page, filters=filters)
            if eff_mode == "latest":
                return src.latest(page=page, filters=filters)
            return src.popular(page=page, filters=filters)

        result: PageResult = self._cached_call(cache_key, _run)
        payload = result.to_dict()
        for item in payload["items"]:
            item["ext_id"] = ext_id
            item["item_key"] = ext_item_key(ext_id, item["id"])
        return payload

    def _fetch_and_cache_details(self, ext_id: str, item_id: str, item_key: str) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        """Fetch live details & episodes from the source and persist to SQLite cache."""
        src = self._get_source(ext_id)
        t0 = time.monotonic()
        try:
            anime: RemoteAnime = src.details(item_id)
            episodes: list[RemoteEpisode] = src.episodes(item_id)
        except Exception as exc:
            self._record_health(ext_id, False, (time.monotonic() - t0) * 1000.0, str(exc))
            raise
        self._record_health(ext_id, True, (time.monotonic() - t0) * 1000.0)
        # Abort caching if the extension was uninstalled while we were fetching.
        if self.store.get_installed_extension(ext_id) is None:
            raise KeyError(f"Extension '{ext_id}' is no longer installed.")

        anime_dict = anime.to_dict()
        raw_eps: list[dict[str, Any]] = []
        for ep in episodes:
            vid = ext_video_id(ext_id, ep.id)
            self.store.upsert_ext_episode_index(
                video_id=vid,
                ext_id=ext_id,
                item_id=item_id,
                item_key=item_key,
                episode_id=ep.id,
                title=ep.title,
                series_title=anime.title,
                poster_url=ep.thumbnail_url or anime.poster_url,
                season=ep.season_number,
                episode=ep.episode_number,
                duration=ep.duration,
                media_type=anime.media_type,
            )
            ep_dict = ep.to_dict()
            ep_dict["video_id"] = vid
            raw_eps.append(ep_dict)

        # Preserve previously cached episodes if a transient fetch returns empty.
        if not raw_eps:
            existing_cache = self.store.get_ext_details_cache(item_key)
            if existing_cache and existing_cache.get("episodes"):
                return (
                    existing_cache["anime"],
                    existing_cache["episodes"],
                    existing_cache["updated_at"],
                )

        updated_at = self.store.set_ext_details_cache(
            item_key,
            ext_id=ext_id,
            item_id=item_id,
            anime=anime_dict,
            episodes=raw_eps,
        )
        now = time.time()
        with self._lock:
            self._catalog_cache[(ext_id, "details", item_id)] = (now, anime)
            self._catalog_cache[(ext_id, "episodes", item_id)] = (now, episodes)
            self._details_last_refresh[item_key] = now
        return anime_dict, raw_eps, updated_at

    def _schedule_details_refresh(self, ext_id: str, item_id: str, item_key: str) -> bool:
        """Start a deduplicated background refresh when the cooldown has elapsed."""
        now = time.time()
        with self._lock:
            if item_key in self._details_refreshing:
                return True
            last = self._details_last_refresh.get(item_key, 0.0)
            if (now - last) < DETAILS_REFRESH_COOLDOWN_SECONDS:
                return False
            self._details_refreshing.add(item_key)

        def _worker() -> None:
            try:
                self._fetch_and_cache_details(ext_id, item_id, item_key)
            except Exception as exc:
                log.debug("Background details refresh failed for %s: %s", item_key, exc)
            finally:
                with self._lock:
                    self._details_refreshing.discard(item_key)

        threading.Thread(
            target=_worker,
            name=f"ext-refresh-{ext_id}",
            daemon=True,
        ).start()
        return True

    def details(self, profile_id: int, ext_id: str, item_id: str, *, refresh: bool = False) -> dict[str, Any]:
        self.require_profile_access(profile_id, ext_id)
        item_key = ext_item_key(ext_id, item_id)
        cached_hit = False
        refreshing = False
        updated_at = 0.0

        cached = None if refresh else self.store.get_ext_details_cache(item_key)
        if cached is not None:
            anime_dict = cached["anime"]
            raw_eps = cached["episodes"]
            updated_at = cached["updated_at"]
            cached_hit = True
            refreshing = self._schedule_details_refresh(ext_id, item_id, item_key)
        else:
            anime_dict, raw_eps, updated_at = self._fetch_and_cache_details(ext_id, item_id, item_key)

        progress_map = self.store.list_ext_progress_for_item(profile_id, item_key)
        in_library = self.store.get_ext_library_item(profile_id, ext_id, item_id) is not None

        ep_rows: list[dict[str, Any]] = []
        watched_count = 0
        for ep in raw_eps:
            ep_dict = dict(ep)
            vid = ep_dict.get("video_id") or ext_video_id(ext_id, ep_dict.get("id", ""))
            ep_dict["video_id"] = vid
            prog = progress_map.get(vid)
            ep_dict["progress"] = prog
            if prog and prog.get("finished"):
                watched_count += 1
            ep_rows.append(ep_dict)

        return {
            "ext_id": ext_id,
            "item_key": item_key,
            "anime": dict(anime_dict),
            "episodes": ep_rows,
            "in_library": in_library,
            "watched_count": watched_count,
            "total_episodes": len(ep_rows),
            "cached": cached_hit,
            "cached_at": updated_at,
            "refreshing": refreshing,
        }

    def resolve_video_sources(self, profile_id: int, video_id: str) -> dict[str, Any]:
        idx = self.store.get_ext_episode_index(video_id)
        if idx is None:
            raise KeyError(f"Unknown extension episode: {video_id}")
        ext_id = idx["ext_id"]
        self.require_profile_access(profile_id, ext_id)
        now = time.time()
        with self._lock:
            cached = self._video_cache.get(video_id)
            if cached and (now - cached[0]) < VIDEO_CACHE_TTL_SECONDS:
                return cached[1]
        src = self._get_source(ext_id)
        t0 = time.monotonic()
        try:
            sources = src.video_links(idx["episode_id"])
        except Exception as exc:
            self._record_health(ext_id, False, (time.monotonic() - t0) * 1000.0, str(exc))
            raise
        self._record_health(ext_id, True, (time.monotonic() - t0) * 1000.0)
        rec = self.store.get_installed_extension(ext_id)
        eff_hosts = self.host_policy(rec, tuple(getattr(src, "allowed_hosts", ()) or ()))

        resolved = {
            "episode": idx,
            "ext_id": ext_id,
            "allowed_hosts": eff_hosts,
            "sources": [s.to_dict() for s in sources],
        }
        with self._lock:
            if len(self._video_cache) > 512:
                self._video_cache.clear()
            self._video_cache[video_id] = (now, resolved)
        return resolved

    def global_search(
        self,
        profile_id: int,
        query: str,
        *,
        limit_per_source: int = 8,
        timeout: float = 8.0,
    ) -> list[dict[str, Any]]:
        q = str(query or "").strip()
        if not q or not self.config.extensions_enabled:
            return []
        permitted = [
            s for s in self.list_sources_for_profile(profile_id)
            if s.get("supports_search", True) and not s.get("load_error")
        ]
        if not permitted:
            return []

        results: list[dict[str, Any]] = []

        def _query_one(source_info: dict[str, Any]) -> dict[str, Any]:
            ext_id = source_info["id"]
            try:
                page = self.browse(profile_id, ext_id, mode="search", query=q, page=1)
                return {
                    "ext_id": ext_id,
                    "ext_name": source_info["name"],
                    "items": page["items"][:limit_per_source],
                    "error": "",
                }
            except Exception as exc:
                return {
                    "ext_id": ext_id,
                    "ext_name": source_info["name"],
                    "items": [],
                    "error": str(exc),
                }

        workers = min(4, len(permitted))
        pool = ThreadPoolExecutor(max_workers=workers)
        futures = [(pool.submit(_query_one, info), info) for info in permitted]
        try:
            wait([fut for fut, _info in futures], timeout=timeout)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        for fut, info in futures:
            if not fut.done() or fut.cancelled():
                results.append({
                    "ext_id": info["id"],
                    "ext_name": info["name"],
                    "items": [],
                    "error": "Timed out",
                })
                continue
            exc = fut.exception()
            if exc is not None:
                results.append({
                    "ext_id": info["id"],
                    "ext_name": info["name"],
                    "items": [],
                    "error": str(exc),
                })
            else:
                results.append(fut.result())
        return results

    # --- Short-lived Opaque Proxy Tokens -----------------------------
    def issue_media_token(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        allowed_hosts: tuple[str, ...] = (),
        kind: str = "stream",
        ext_id: str = "",
    ) -> str:
        tok = secrets.token_urlsafe(18)
        now = time.time()
        entry = _MediaToken(
            url=url,
            headers=dict(headers or {}),
            allowed_hosts=tuple(allowed_hosts),
            created_at=now,
            kind=kind,
            ext_id=str(ext_id or "").strip(),
        )
        with self._lock:
            if len(self._media_tokens) > 4096:
                cutoff = now - MEDIA_TOKEN_TTL_SECONDS
                self._media_tokens = {
                    k: v for k, v in self._media_tokens.items() if v.created_at >= cutoff
                }
            self._media_tokens[tok] = entry
        return tok

    def get_media_token(self, tok: str) -> _MediaToken | None:
        now = time.time()
        with self._lock:
            entry = self._media_tokens.get(tok)
            if entry is None:
                return None
            if (now - entry.created_at) > MEDIA_TOKEN_TTL_SECONDS:
                self._media_tokens.pop(tok, None)
                return None
            return entry
